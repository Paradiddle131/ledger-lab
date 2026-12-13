"""Loading eval runs into `audit_log` (`agent/audit_load.py`), on a scripted run."""

import json
import shutil
from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import Any

import pytest

from agent import audit_load
from agent.audit import ChainBroken, read_log
from agent.evals import runs
from ingest.load import LoadError
from tests.agent.test_eval_runs import GOLDEN_CASE

ENV = {"LEDGER_LAB_GCP_PROJECT": "example-lab", "LEDGER_LAB_BQ_LOCATION": "us-central1"}


class Tables:
    """`audit_log` in memory, keyed as BigQuery's tables are."""

    def __init__(self) -> None:
        self.rows: dict[str, list[dict[str, Any]]] = {}

    def held(self, table: str, run_ids: Sequence[str]) -> set[tuple[Any, ...]]:
        keys = audit_load.KEYS[table]
        found = self.rows.get(table, [])
        return {tuple(r[k] for k in keys) for r in found if r["run"] in run_ids}

    def append(self, table: str, rows: Sequence[dict[str, Any]]) -> None:
        self.rows.setdefault(table, []).extend(rows)


@pytest.fixture(scope="module")
def made(warehouse: Path, tmp_path_factory: pytest.TempPathFactory) -> Path:
    root = tmp_path_factory.mktemp("runs")
    found, _, _ = runs.run_evals(root, warehouse, {}, GOLDEN_CASE, repeats=2)
    return found.path


@pytest.fixture
def run(made: Path, tmp_path: Path) -> Path:
    return Path(shutil.copytree(made, tmp_path / made.name))


def leaves(value: Any) -> Iterator[str]:
    """Every string and number inside a value, JSON text decoded."""
    if isinstance(value, str):
        try:
            decoded = json.loads(value)
        except ValueError:
            yield value
            return
        if isinstance(decoded, dict | list):
            yield from leaves(decoded)
        else:
            yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from leaves(item)
    elif isinstance(value, list):
        for item in value:
            yield from leaves(item)
    elif value is not None:
        yield str(value)


def leaked(folder: Path, rows: Any) -> list[str]:
    """Kept (sealed) values that are a row cell or a leaf of one; three characters or fewer
    occur anywhere, so they are left out."""
    kept = {
        leaf
        for path in folder.rglob("kept/*.json")
        for _, value in json.loads(path.read_text()).values()
        # A result's column names are its metric's, which the record names in clear.
        for leaf in leaves(value["rows"] if isinstance(value, dict) and "rows" in value else value)
        if len(leaf) > 3
    }
    assert kept
    return sorted(kept & set(leaves(rows)))


def test_a_run_loads_one_row_per_record_and_verdict_and_no_kept_value(run: Path) -> None:
    tables = Tables()
    added = audit_load.load([run], tables)
    assert added[audit_load.RECORDS] == runs.verified_logs(run / "audit") == 2
    verdicts = (run / "verdicts.jsonl").read_text().splitlines()
    assert added[audit_load.SCORES] == len(verdicts) == 2
    assert leaked(run, tables.rows) == []


def test_a_kept_result_planted_in_a_row_is_found(run: Path) -> None:
    tables = Tables()
    audit_load.load([run], tables)
    kept = json.loads(next(run.rglob("kept/0.json")).read_text())
    _, result = kept["runs/0/result"]
    tables.rows[audit_load.RECORDS][0]["reason"] = json.dumps(result)
    assert leaked(run, tables.rows) != []


def test_loading_a_run_twice_adds_no_row(run: Path) -> None:
    tables = Tables()
    audit_load.load([run], tables)
    assert audit_load.load([run, run], tables) == {audit_load.RECORDS: 0, audit_load.SCORES: 0}


def test_a_reload_after_a_resume_adds_only_the_new_records(run: Path) -> None:
    tables = Tables()
    audit_load.load([run], tables)
    cut = run / "audit/golden/repeat-1"
    cut.rename(cut.with_name("repeat-1-stopped-1"))
    (run / "audit/golden/repeat-2").rename(cut)
    assert audit_load.load([run], tables)[audit_load.RECORDS] == 0
    digests = {r["digest"] for r in tables.rows[audit_load.RECORDS]}
    folder = {r["digest"] for log in run.rglob("log.jsonl") for r in read_log(log.read_bytes())}
    assert digests == folder


def test_a_broken_chain_loads_nothing(run: Path) -> None:
    log = next((run / "audit").rglob("log.jsonl"))
    log.write_text(log.read_text().replace('"seq":0', '"seq":5', 1))
    tables = Tables()
    with pytest.raises(ChainBroken):
        audit_load.load([run], tables)
    assert tables.rows == {}


def test_a_folder_that_is_no_run_is_refused(tmp_path: Path) -> None:
    with pytest.raises(LoadError, match="not a run folder"):
        audit_load.load([tmp_path / "20261213T000000Z-000000"], Tables())


class Bq:
    """`bq` answering as BigQuery does: tables listed, INT64 values as text."""

    def __init__(self) -> None:
        self.stored: dict[str, list[dict[str, Any]]] = {}
        self.sent: list[list[str]] = []

    def __call__(self, command: Sequence[str]) -> str:
        self.sent.append(list(command))
        if "ls" in command:
            return json.dumps([{"tableReference": {"tableId": t}} for t in self.stored])
        if "--dry_run" in command:
            return json.dumps({"statistics": {"totalBytesProcessed": "0"}})
        if "query" in command:
            table = next(t for t in self.stored if f".{t}`" in command[-1])
            keys = audit_load.KEYS[table]
            return json.dumps([{k: str(r[k]) for k in keys} for r in self.stored[table]])
        if "load" in command:
            table = command[-3].rsplit(".", 1)[-1]
            lines = Path(command[-2]).read_text().splitlines()
            self.stored.setdefault(table, []).extend(json.loads(line) for line in lines)
        return ""


def test_bigquery_loads_by_batch_job_once_and_never_by_streaming_insert(run: Path) -> None:
    bq = Bq()
    first = audit_load.load([run], audit_load.BigQuery(ENV, bq))
    loads = [c for c in bq.sent if "load" in c]
    assert {c[-3].rsplit(".", 1)[-1] for c in loads} == set(first)
    assert all("--source_format=NEWLINE_DELIMITED_JSON" in c for c in loads)
    assert not [c for c in bq.sent if "insert" in c]
    bq.sent.clear()
    assert audit_load.load([run], audit_load.BigQuery(ENV, bq)) == dict.fromkeys(first, 0)
    assert not [c for c in bq.sent if "load" in c]
