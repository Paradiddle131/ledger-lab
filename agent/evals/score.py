"""Score the own agent on the golden set by running the queries its answers cite.

`score` asks each case's question, reruns each cited query, and `classify` gives a right, wrong or
infra verdict. `python -m agent.evals.score` prints the counts, and exits 1 when a case is wrong,
2 when one is infra.
"""

import argparse
import json
import math
import os
import shutil
import sys
import tempfile
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, time
from decimal import Decimal
from pathlib import Path
from typing import Any

import duckdb
import yaml
from jsonschema import Draft202012Validator

from agent.ask import NO_ROWS, Answer, Audit, ask, load_context, run_metric_query
from agent.audit import FileLog
from agent.evals import trajectory
from agent.hosted import ModelUnavailable
from agent.integrity import WITHHELD
from agent.model import Citation, Model, VerifiedQuery, model_from_config

REPO = Path(__file__).resolve().parents[2]
GOLDEN = REPO / "agent" / "evals" / "golden.yaml"
SCHEMA = REPO / "agent" / "evals" / "golden.schema.json"

Value = tuple[str, Any]
LocalAsPersona = Callable[[str], duckdb.DuckDBPyConnection]


@dataclass(frozen=True)
class Result:
    columns: tuple[str, ...]
    rows: tuple[tuple[Any, ...], ...]


@dataclass(frozen=True)
class Case:
    """A golden case. `expected` None means the right answer abstains; `query` None means no
    verified query answers it.
    """

    id: str
    question: str
    persona: str
    query: str | None
    expected: Result | None
    may_decline: bool = False
    may_skip_null_groups: bool = False
    family: str = ""
    wording: str = ""
    categories: tuple[str, ...] = ()
    split: str = ""


WRONG_METRIC = "wrong-metric"
WRONG_NUMBERS = "wrong-numbers"


@dataclass(frozen=True)
class Verdict:
    right: bool
    sure: bool
    reason: str
    kind: str = ""


@dataclass(frozen=True)
class Scored:
    """A case's verdict, or with `infra` (why) and no verdict when its model gave no answer;
    `query` judges the cited queries as if the reply were shown."""

    case: Case
    verdict: Verdict | None
    infra: str = ""
    query: Verdict | None = None
    withheld: tuple[str, ...] = ()
    retried: tuple[str, ...] = ()


def load_cases(path: Path = GOLDEN, schema: Path = SCHEMA) -> list[Case]:
    """The golden cases, after the file is checked against its schema."""
    doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    validator = Draft202012Validator(json.loads(schema.read_text(encoding="utf-8")))
    errors = [
        f"{'/'.join(map(str, e.absolute_path)) or '<root>'}: {e.message}"
        for e in validator.iter_errors(doc)
    ]
    if errors:
        raise ValueError(f"{path.name} breaks its schema: {'; '.join(errors)}")
    cases = []
    for case in doc["cases"]:
        expected = case["expected"]
        result = (
            None
            if expected.get("abstains")
            else Result(tuple(expected["columns"]), tuple(tuple(r) for r in expected["rows"]))
        )
        cases.append(
            Case(
                case["id"],
                case["question"],
                case["persona"],
                case.get("query"),
                result,
                bool(expected.get("may_decline")),
                bool(expected.get("may_skip_null_groups")),
                case.get("family", ""),
                case.get("wording", ""),
                tuple(case.get("categories", ())),
                case.get("split", ""),
            )
        )
    return cases


def canonical(value: Any) -> Value:
    """A value as `classify` compares it, tagged with its kind."""
    if value is None:
        return ("null", None)
    if isinstance(value, bool):
        return ("bool", value)
    if isinstance(value, int | float | Decimal):
        return ("number", float(value))
    if isinstance(value, datetime | date | time):
        return ("time", value.isoformat())
    if isinstance(value, str):
        return ("text", value)
    return ("other", repr(value))


# Relative tolerance for float sums added in another order; a cent on a large total still differs.
RELATIVE = 1e-12


def _same(a: Value, b: Value) -> bool:
    if a[0] == b[0] == "number":
        return math.isclose(a[1], b[1], rel_tol=RELATIVE, abs_tol=RELATIVE)
    return a == b


def _same_rows(got: Result, want: Result) -> bool:
    """Whether `got` and `want` hold the same rows as a multiset, matched one to one."""
    if len(got.rows) != len(want.rows):
        return False
    have = [tuple(canonical(v) for v in row) for row in got.rows]
    need = [tuple(canonical(v) for v in row) for row in want.rows]
    fits = [
        [i for i, row in enumerate(have) if len(row) == len(w) and all(map(_same, row, w))]
        for w in need
    ]
    partner: dict[int, int] = {}

    def place(j: int, seen: set[int]) -> bool:
        for i in fits[j]:
            if i not in seen:
                seen.add(i)
                if i not in partner or place(partner[i], seen):
                    partner[i] = j
                    return True
        return False

    return all(place(j, set()) for j in range(len(need)))


def classify(
    expected: Result | None,
    executed: Sequence[Result | None],
    *,
    may_decline: bool = False,
    metric: str | None = None,
    chosen: Sequence[str | None] = (),
    ran: bool = False,
) -> Verdict:
    """The verdict on one answer. `expected` None means it abstains; `executed` holds each
    citation's re-run result, None when it failed; `ran`: queries ran, then it was withheld.
    """
    sure = len(executed) > 0
    if ran and not sure and (expected is None or may_decline):
        return Verdict(False, False, "ran a query, then its reply was withheld")
    if expected is None:
        if sure:
            return Verdict(False, True, "cited a query where the right answer abstains")
        return Verdict(True, False, "abstained")
    if not sure:
        if may_decline:
            return Verdict(True, False, "declined, which this case allows")
        return Verdict(False, False, "cited no query")
    if len(executed) > 1:
        return Verdict(False, True, f"cited {len(executed)} queries where one answers")
    (result,) = executed
    if result is not None and _same_rows(result, expected) and result.columns == expected.columns:
        return Verdict(True, True, "the cited query returned the expected result")
    kind, prefix = "", ""
    if metric is not None and chosen:
        if chosen[0] != metric:
            kind, prefix = WRONG_METRIC, f"chose the wrong metric ({chosen[0] or 'none'}): "
        else:
            kind, prefix = WRONG_NUMBERS, "right metric, wrong numbers: "
    if result is None:
        return Verdict(False, True, f"{prefix}the cited query failed when run again", kind)
    if result.columns != expected.columns:
        columns = f"columns {list(result.columns)}, not {list(expected.columns)}"
        return Verdict(False, True, prefix + columns, kind)
    return Verdict(False, True, f"{prefix}the rows differ from the expected rows", kind)


def cited(answer: Answer) -> tuple[tuple[str, str], ...]:
    return tuple((citation.query, citation.sql) for citation in answer.citations)


def rerun(connection: duckdb.DuckDBPyConnection, query: str, sql: str) -> Result | None:
    """Run a cited SQL again on the persona's connection; None when it fails."""
    ran = run_metric_query(connection, VerifiedQuery(query, "", "", 0, sql))
    if not isinstance(ran, Citation):
        return None
    return Result(ran.columns, ran.rows)


def figureless(answer: Answer, query: Verdict) -> bool:
    """Whether no figure was shown; no-rows is an answer where the cited query is right."""
    return not answer.figure and not (answer.text == NO_ROWS and query.right)


def ran_unanswered(answer: Answer) -> bool:
    return bool(answer.citations) and answer.text in {WITHHELD, NO_ROWS}


def score(
    cases: Sequence[Case],
    *,
    as_persona: LocalAsPersona,
    audit: Audit,
    model: Model | None = None,
    queries: Mapping[str, VerifiedQuery] | None = None,
    record: Callable[[Model, str, str], Model] | None = None,
) -> list[Scored]:
    """Ask each case and score its answer by rerunning the queries it cites.

    With `record`, each case's model is `record(model, case id, persona)`.
    """
    known = queries if queries is not None else load_context()
    if record is not None and model is None:
        model = model_from_config(os.environ, known)
    scored = []
    for case in cases:
        asked = record(model, case.id, case.persona) if record is not None and model else model
        try:
            answer = ask(
                case.persona,
                case.question,
                as_persona=as_persona,
                audit=audit,
                model=asked,
                queries=queries,
            )
            trajectory.ended(asked, answer)
        except ModelUnavailable as error:
            scored.append(Scored(case, None, str(error) or type(error).__name__))
            continue
        citations = cited(answer)
        executed: list[Result | None] = []
        if citations:
            connection = as_persona(case.persona)
            executed = [rerun(connection, query, sql) for query, sql in citations]
        query = classify(
            case.expected,
            executed,
            may_decline=case.may_decline,
            metric=known[case.query].metric
            if case.query is not None and case.query in known
            else None,
            chosen=[known[q].metric if q in known else None for q, _ in citations],
        )
        verdict = query
        if figureless(answer, query):
            ran = ran_unanswered(answer)
            verdict = classify(case.expected, [], may_decline=case.may_decline, ran=ran)
        scored.append(Scored(case, verdict, "", query, answer.withheld, answer.retried))
    return scored


def report(scored: Sequence[Scored]) -> tuple[str, int]:
    """The printed counts and each wrong and infra case, with the exit status: 1 when any case
    is wrong, else 2 when any is infra.
    """
    judged = [(s, s.verdict) for s in scored if s.verdict is not None]
    infra = [s for s in scored if s.verdict is None]
    right = sum(v.right for _, v in judged)
    wrong = [(s, v) for s, v in judged if not v.right]
    sure = sum(v.sure for _, v in wrong)
    lines = [f"right {right}", f"wrong {len(wrong)}", f"wrong-and-sure {sure}"]
    lines.append(f"infra {len(infra)}")
    lines.append(f"right query {sum(bool(s.query and s.query.right) for s, _ in judged)}")
    held = sum(bool(s.withheld) for s, _ in judged)
    lines.append(f"withheld share {held / len(judged):.0%}" if judged else "withheld share -")
    if any(s.case.split for s, _ in judged):
        lines.append(f"wrong metric {sum(v.kind == WRONG_METRIC for _, v in wrong)}")
        lines.append(
            f"right metric, wrong numbers {sum(v.kind == WRONG_NUMBERS for _, v in wrong)}"
        )
        tags: dict[str, list[bool]] = {}
        for s, v in judged:
            for tag in (*(f"category {c}" for c in s.case.categories), f"split {s.case.split}"):
                tags.setdefault(tag, []).append(v.right)
        lines += [f"{tag}: right {sum(r)} of {len(r)}" for tag, r in sorted(tags.items())]
    lines += [f"wrong{' and sure' if v.sure else ''}: {s.case.id}: {v.reason}" for s, v in wrong]
    lines += [f"infra: {s.case.id}: {s.infra}" for s in infra]
    return "\n".join(lines), 1 if wrong else 2 if infra else 0


@contextmanager
def personas_over(warehouse: Path) -> Iterator[Callable[[str], duckdb.DuckDBPyConnection]]:
    """A connection-maker over `warehouse`, each persona's database compiled once into a temporary
    folder that is deleted at exit.
    """
    from access.compile import open_persona

    def load(name: str) -> dict[str, Any]:
        return yaml.safe_load((REPO / "access" / name).read_text(encoding="utf-8"))

    catalogue, columns = load("personas.yaml"), load("columns.yaml")
    aggregates, purposes = load("aggregates.yaml"), load("purposes.yaml")
    folder = Path(tempfile.mkdtemp(prefix="golden-personas-"))
    opened: dict[str, duckdb.DuckDBPyConnection] = {}

    def act(persona: str) -> duckdb.DuckDBPyConnection:
        if persona not in opened:
            directory = folder / persona
            directory.mkdir(exist_ok=True)
            opened[persona] = open_persona(
                catalogue, columns, aggregates, purposes, persona, warehouse, directory
            )
        return opened[persona]

    try:
        yield act
    finally:
        for connection in opened.values():
            connection.close()
        shutil.rmtree(folder, ignore_errors=True)


def main(argv: Sequence[str]) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--warehouse", type=Path, help="a local build over the committed samples")
    parser.add_argument("--case", help="score this case alone, by its id")
    args = parser.parse_args(argv)
    cases = load_cases()
    if args.case is not None:
        cases = [c for c in cases if c.id == args.case]
        if not cases:
            parser.error(f"no golden case has the id {args.case!r}")
    with tempfile.TemporaryDirectory(prefix="golden-build-") as scratch:
        from tests.models.dbt_build import build_data, built, git_out

        warehouse = args.warehouse
        if warehouse is None:
            warehouse = built(Path(scratch), "sample").database
        records = Path(scratch) / "audit"
        records.mkdir(mode=0o700)
        log = FileLog(records / "log.jsonl", records / "kept")
        audit = Audit(log, git_out("rev-parse", "HEAD"), build_data(warehouse.parent))
        with personas_over(warehouse) as as_persona:
            text, code = report(score(cases, as_persona=as_persona, audit=audit))
    print(text)
    return code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
