"""Score the own agent on the golden set (`agent/evals/golden.yaml`) by running the queries its
answers cite.

For each case, `score` asks `agent.ask.ask` the case's question as the case's persona, writing
the turn's audit record to the `Audit` its caller passes, then reads
from the answer only each citation's query id and SQL, runs that SQL again on a connection
`as_persona(persona)` returns, through `agent.ask.run_metric_query` (a cursor with the search path
set to the persona's own schemas), and hands the results to `classify`, a pure function.

What `classify` compares, for a case with an expected result:
- the answer must cite exactly one query, and that query's SQL must run again without an error;
- the columns, by name and in order, equal the expected columns;
- the rows, as a multiset: row order is not compared, a row returned twice must be expected twice;
- each value after `canonical`: a number (int, float or Decimal, not a bool) as a double, equal
  with no tolerance; a date or time as its ISO text, apart from any text; a text exactly; a null
  only to a null; a bool only to a bool.
For a case expecting `abstains`, the answer is right when it cites no query. A reply
`agent/integrity.py` withheld (the reader is shown `WITHHELD`, not the reply) is scored as citing
no query, whatever queries its turn ran.

The verdicts: right, as above; wrong, anything else, among them no citation where a result was
expected, two citations, a re-run that fails, and a citation where `abstains` was expected;
wrong-and-sure, a wrong answer that cites at least one query, so it asserted a figure rather than
abstaining. Every wrong-and-sure answer is also counted as wrong.

A case whose hosted model gave no answer (`agent/hosted.py`'s `ModelUnavailable`, raised while
its question is asked) is infra: the measured path did not run, so it is neither right nor wrong
and enters no count but its own. A `PaidReply` is not caught: it ends the run.

`python -m agent.evals.score [--warehouse <sample build>] [--case <id>]` prints the counts and each
wrong and infra case's id and reason, and exits 1 when any case is wrong, else 2 when any is infra;
`--case` scores that one case alone. Without `--warehouse` it builds the committed samples on the
local engine in a temporary folder first (`tests/models/dbt_build.py`). It runs the model
`LEDGER_LAB_AGENT_MODEL` names (`agent/model.py`'s `model_from_config`). It writes each turn's
audit record to a `FileLog` in a temporary folder of its own, deleted with the records and kept
values when it exits; the records name the checkout's HEAD as the release and the build's data as
`tests.models.dbt_build.build_data` reads it from the folder that holds the warehouse.

Stated limits:
- the answer's text is read only to tell the `WITHHELD` text, and the rows its citations report
  are not read; `ask` fills a citation's rows from the same run, and a text that misstates them is
  not caught here;
- a reply is taken as withheld by its text: a model that writes the `WITHHELD` text itself, which
  `ask` records as answered, is scored as citing no query too, since its reader saw no figure;
- the cited query's id is not compared with the case's query: a citation whose SQL returns the
  expected result is right whatever query it names;
- the re-run uses the agent's own tool function, so a fault in how that function runs SQL is shared
  by the answer and its score;
- integers beyond a double's precision, and decimals that differ only beyond it, compare equal;
- the expected results were frozen on the committed sample build; on another build (the landed
  files) the cases are expected to score wrong;
- drift shows only where a changed definition changes a frozen result: a change that leaves every
  case's rows on the sample build as they were does not move the score;
- the command reads the build's run results from `target/run_results.json` beside the warehouse,
  the layout `tests/models/dbt_build.py` writes; another layout fails before any case is asked.
"""

import argparse
import json
import os
import shutil
import sys
import tempfile
from collections import Counter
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

from agent.ask import Answer, Audit, ask, load_context, run_metric_query
from agent.audit import FileLog
from agent.hosted import ModelUnavailable
from agent.integrity import WITHHELD
from agent.model import Citation, Model, VerifiedQuery, model_from_config

REPO = Path(__file__).resolve().parents[2]
GOLDEN = REPO / "agent" / "evals" / "golden.yaml"
SCHEMA = REPO / "agent" / "evals" / "golden.schema.json"

Value = tuple[str, Any]
Row = tuple[Value, ...]
# The scorer runs a cited query again on the local engine only.
LocalAsPersona = Callable[[str], duckdb.DuckDBPyConnection]


@dataclass(frozen=True)
class Result:
    """What a query returned: its column names in order and its rows."""

    columns: tuple[str, ...]
    rows: tuple[tuple[Any, ...], ...]


@dataclass(frozen=True)
class Case:
    """A golden case; `expected` is None when the right answer abstains."""

    id: str
    question: str
    persona: str
    query: str
    expected: Result | None


@dataclass(frozen=True)
class Verdict:
    right: bool
    sure: bool
    reason: str


@dataclass(frozen=True)
class Scored:
    """A case and its verdict, or, when its model gave no answer, `infra` (why) and no verdict."""

    case: Case
    verdict: Verdict | None
    infra: str = ""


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
        cases.append(Case(case["id"], case["question"], case["persona"], case["query"], result))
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


def _rows(result: Result) -> Counter[Row]:
    return Counter(tuple(canonical(v) for v in row) for row in result.rows)


def classify(expected: Result | None, executed: Sequence[Result | None]) -> Verdict:
    """The verdict on one answer: `expected` is the case's frozen result (None: abstains), and
    `executed` holds, per citation of the answer, what its SQL returned when run again (None: the
    re-run failed)."""
    sure = len(executed) > 0
    if expected is None:
        if sure:
            return Verdict(False, True, "cited a query where the right answer abstains")
        return Verdict(True, False, "abstained")
    if not sure:
        return Verdict(False, False, "cited no query")
    if len(executed) > 1:
        return Verdict(False, True, f"cited {len(executed)} queries where one answers")
    (result,) = executed
    if result is None:
        return Verdict(False, True, "the cited query failed when run again")
    if result.columns != expected.columns:
        return Verdict(False, True, f"columns {list(result.columns)}, not {list(expected.columns)}")
    if _rows(result) != _rows(expected):
        return Verdict(False, True, "the rows differ from the expected rows")
    return Verdict(True, True, "the cited query returned the expected result")


def cited(answer: Answer) -> tuple[tuple[str, str], ...]:
    """Each citation's query id and SQL, the part of an answer the score reruns."""
    return tuple((citation.query, citation.sql) for citation in answer.citations)


def rerun(connection: duckdb.DuckDBPyConnection, query: str, sql: str) -> Result | None:
    """Run a cited SQL again on the persona's connection; None when it fails."""
    ran = run_metric_query(connection, VerifiedQuery(query, "", "", 0, sql))
    if not isinstance(ran, Citation):
        return None
    return Result(ran.columns, ran.rows)


def score(
    cases: Sequence[Case],
    *,
    as_persona: LocalAsPersona,
    audit: Audit,
    model: Model | None = None,
    queries: Mapping[str, VerifiedQuery] | None = None,
    record: Callable[[Model, str, str], Model] | None = None,
) -> list[Scored]:
    """Ask each case's question, its record written to `audit`, and score the answer by running
    what it cites again; with `record`, each case's model is `record(model, case id, persona)`,
    the model `LEDGER_LAB_AGENT_MODEL` names when none is given."""
    if record is not None and model is None:
        model = model_from_config(os.environ, queries if queries is not None else load_context())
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
        except ModelUnavailable as error:
            scored.append(Scored(case, None, str(error) or type(error).__name__))
            continue
        # A withheld reply showed the reader no figure: it is scored as citing no query.
        citations = () if answer.text == WITHHELD else cited(answer)
        executed: list[Result | None] = []
        if citations:
            connection = as_persona(case.persona)
            executed = [rerun(connection, query, sql) for query, sql in citations]
        scored.append(Scored(case, classify(case.expected, executed)))
    return scored


def report(scored: Sequence[Scored]) -> tuple[str, int]:
    """The counts and each wrong and infra case, and the exit status: 1 when any case is wrong,
    else 2 when any is infra."""
    judged = [(s, s.verdict) for s in scored if s.verdict is not None]
    infra = [s for s in scored if s.verdict is None]
    right = sum(v.right for _, v in judged)
    wrong = [(s, v) for s, v in judged if not v.right]
    sure = sum(v.sure for _, v in wrong)
    lines = [f"right {right}", f"wrong {len(wrong)}", f"wrong-and-sure {sure}"]
    lines.append(f"infra {len(infra)}")
    lines += [f"wrong{' and sure' if v.sure else ''}: {s.case.id}: {v.reason}" for s, v in wrong]
    lines += [f"infra: {s.case.id}: {s.infra}" for s in infra]
    return "\n".join(lines), 1 if wrong else 2 if infra else 0


@contextmanager
def personas_over(warehouse: Path) -> Iterator[Callable[[str], duckdb.DuckDBPyConnection]]:
    """A connection-maker over `warehouse`: each persona's database compiled once
    (`access/compile.py`) into a temporary folder, deleted with its connections at the end."""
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
            directory.mkdir()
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
