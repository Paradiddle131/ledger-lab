"""`python -m ingest.quality <source> [--lasting]`: check a landed file by its source's GX suite.

`--lasting` leaves out the rules pinned to one day's counts. Results carry counts, never values.
"""

import json
import os
import sys
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import duckdb
import great_expectations as gx
import pandas as pd
from great_expectations.core import ExpectationSuiteValidationResult
from great_expectations.data_context.types.base import (
    DataContextConfig,
    InMemoryStoreBackendDefaults,
    ProgressBarsConfig,
)

HERE = Path(__file__).resolve().parent
# Counts only, never values.
RESULT_FORMAT = {"result_format": "BASIC", "partial_unexpected_count": 0}


class QualityError(Exception):
    """Raised when a suite cannot run."""


@dataclass(frozen=True)
class Suite:
    source: str
    expectations: list[dict[str, Any]]
    meta: dict[str, Any]
    query: str

    @property
    def names(self) -> frozenset[str]:
        return frozenset(self.meta["names"])

    @property
    def pinned(self) -> dict[str, Any]:
        return self.meta["pinned"]

    def lasting(self) -> "Suite":
        """The rules any day's file must meet."""
        kept = [e for e in self.expectations if "$PARAMETER" not in json.dumps(e["kwargs"])]
        return replace(self, expectations=kept)


def sources() -> list[str]:
    return sorted(p.stem for p in HERE.glob("*.json"))


def suite(source: str) -> Suite:
    if source not in sources():
        raise QualityError(f"{source}: no suite")
    doc = json.loads((HERE / f"{source}.json").read_text())
    if doc["name"] != source:
        raise QualityError(f"{source}: the suite is named {doc['name']}")
    return Suite(source, doc["expectations"], doc["meta"], (HERE / f"{source}.sql").read_text())


def local_landing() -> Path:
    """The local landing; a bucket or other URL is refused."""
    value = os.environ.get("LEDGER_LAB_LANDING") or "landing"
    if "://" in value:
        raise QualityError("LEDGER_LAB_LANDING is not a local folder; the checks read one")
    return Path(value)


def batch(the: Suite, path: Path) -> pd.DataFrame:
    """The suite's query over the landed file, held in memory."""
    con = duckdb.connect(
        config={"autoinstall_known_extensions": False, "autoload_known_extensions": False}
    )
    con.read_parquet(str(path)).create_view("landed")
    con.execute(
        "create table landed_metadata as select decode(key) as key, decode(value) as value"
        " from parquet_kv_metadata(?)",
        [str(path)],
    )
    return con.execute(the.query).df()


def validate(
    the: Suite, frame: pd.DataFrame, parameters: dict[str, Any] | None = None
) -> ExpectationSuiteValidationResult:
    """GX's validation of the frame against the suite."""
    context = gx.get_context(
        mode="ephemeral",
        project_config=DataContextConfig(
            store_backend_defaults=InMemoryStoreBackendDefaults(init_temp_docs_sites=False),
            analytics_enabled=False,
            progress_bars=ProgressBarsConfig(globally=False),
        ),
    )
    expectations = gx.ExpectationSuite(name=the.source, expectations=the.expectations)
    if len(expectations.expectations) != len(the.expectations):
        # A rule must not vanish silently.
        raise QualityError(f"{the.source}: the suite holds an expectation GX cannot build")
    asset = context.data_sources.add_pandas("landed").add_dataframe_asset(the.source)
    definition = context.validation_definitions.add(
        gx.ValidationDefinition(
            name=the.source,
            data=asset.add_batch_definition_whole_dataframe("whole file"),
            suite=context.suites.add(expectations),
        )
    )
    checkpoint = context.checkpoints.add(
        gx.Checkpoint(
            name=the.source, validation_definitions=[definition], result_format=RESULT_FORMAT
        )
    )
    result = checkpoint.run(
        batch_parameters={"dataframe": frame},
        expectation_parameters=the.pinned if parameters is None else parameters,
    )
    (validation,) = result.run_results.values()
    return validation


def check(
    source: str, path: Path, parameters: dict[str, Any] | None = None, lasting: bool = False
) -> list[str]:
    """One line per rule; each line starts `ok` or `FAIL`."""
    the = suite(source).lasting() if lasting else suite(source)
    try:
        frame = batch(the, path)
    except duckdb.Error as error:
        # DuckDB's message can quote a value.
        return [f"FAIL schema: the suite's query cannot read the file ({type(error).__name__})"]
    return report(the, validate(the, frame, parameters))


def raised(info: dict[str, Any]) -> bool:
    """Whether GX caught an exception evaluating the rule."""
    return bool(info.get("raised_exception")) or any(
        isinstance(v, dict) and v.get("raised_exception") for v in info.values()
    )


def report(the: Suite, result: ExpectationSuiteValidationResult) -> list[str]:
    lines = []
    for outcome in result.results:
        config = outcome.expectation_config
        if config is None:
            continue
        kind, column = config.type, config.kwargs.get("column")
        what = f"{kind} on {column}" if column else kind
        found, observed = outcome.result or {}, (outcome.result or {}).get("observed_value")
        evaluated = not raised(outcome.exception_info or {}) and bool(found)
        if not evaluated:
            # GX's message can quote data.
            detail = "could not be evaluated"
        elif observed is not None:
            detail = f"observed {observed}"
        elif "element_count" in found:
            detail = f"{found['unexpected_count']} of {found['element_count']} rows break it"
        else:
            detail = (
                f"{found.get('unexpected_count', 0)} values not in the set,"
                f" {found.get('missing_count', 0)} of the set missing"
            )
        lines.append(f"{'ok' if outcome.success and evaluated else 'FAIL'} {what}: {detail}")
    return sorted(lines, key=lambda line: (not line.startswith("FAIL"), line))


def landed_names(name: str) -> list[str]:
    """The landed files a name checks; a set's name prefixes its members."""
    known = sources()
    if name in known:
        return [name]
    members = [s for s in known if s.startswith(f"{name}-")]
    if not members:
        raise QualityError(f"{name}: no suite")
    return members


def main(argv: list[str]) -> int:
    lasting = "--lasting" in argv
    argv = [a for a in argv if a != "--lasting"]
    if len(argv) != 1:
        print("usage: python -m ingest.quality <source or set> [--lasting]", file=sys.stderr)
        return 2
    try:
        names, landing = landed_names(argv[0]), local_landing()
        missing = [n for n in names if not (landing / n).is_file()]
        if missing:
            raise QualityError(f"{', '.join(missing)} not landed in the local landing")
    except QualityError as error:
        print(f"quality: {error}", file=sys.stderr)
        return 1
    failed = 0
    for name in names:
        lines = check(name, landing / name, lasting=lasting)
        broken = sum(line.startswith("FAIL") for line in lines)
        failed += broken
        for line in lines:
            print(f"{name}: {line}")
        print(
            f"{name}: {'passed' if not broken else 'FAILED'}, {len(lines)} rules, {broken} broken"
        )
    return 1 if failed else 0
