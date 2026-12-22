"""The golden set played on the lab's BigQuery as each case's persona, by either agent.

Each answer is scored by one rule against the case's verified query, run as the persona."""

import math
from collections import Counter
from collections.abc import Callable, Hashable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import httpx

from agent import bigquery
from agent.ask import AGENT, Answer
from agent.audit import read_log
from agent.evals.score import Result, Verdict
from agent.limits import load_limits
from agent.model import Citation, VerifiedQuery
from agent.native import NATIVE_AGENT, NativeAnswer, ask_native
from agent.native import Result as NativeResult

BIGQUERY = "bigquery"
SAMPLE = "sample"
AGENTS = {"own": AGENT, "native": NATIVE_AGENT}
SCORER = "eval-scorer"

# None when the query failed.
Runs = Callable[[str, VerifiedQuery], Result | None]
NativeMode = Callable[[str, str, Mapping[str, str], frozenset[str]], NativeAnswer]


@dataclass(frozen=True)
class Seams:
    agent: str
    as_persona: Callable[[str], Any]
    native: NativeMode | None
    yardstick: Runs
    rerun: Runs


def seams(project: str, client: httpx.Client, agent: str, **minting: Any) -> Seams:
    """The seams on BigQuery; `minting` reaches the connector and the native mode."""
    connect = bigquery.connector(project, client, **minting)
    limits = load_limits()
    counter = iter(range(1, 1 << 62))

    def ran(persona: str, query: VerifiedQuery) -> Result | None:
        # One turn number per job keeps each scorer job's label distinct.
        labels = bigquery.job_labels(SCORER, "scorer", next(counter))
        now = lambda: datetime.now(UTC).isoformat()  # noqa: E731
        result, _, _, _ = bigquery.run(connect(persona), query, limits, 0, labels, now)
        return Result(result.columns, result.rows) if isinstance(result, Citation) else None

    def native(
        persona: str, question: str, labels: Mapping[str, str], handed: frozenset[str]
    ) -> NativeAnswer:
        return ask_native(
            persona,
            question,
            project=project,
            client=client,
            labels=labels,
            aggregate_tables=handed,
            **minting,
        )

    return Seams(agent, connect, native if agent == NATIVE_AGENT else None, ran, ran)


def figure(value: Any) -> Hashable:
    """A cell as compared: 12 significant digits, NUMERIC's 9 decimals; NaN equals nothing."""
    if value is None or isinstance(value, bool):
        return ("value", value)
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return ("value", value)
    if math.isnan(number):
        return ("nan", object())
    if math.isinf(number):
        return ("number", number)
    return ("number", round(float(f"{number:.12g}"), 9))


def same_figure(got: Any, want: Any) -> bool:
    return figure(got) == figure(want)


def same_figures(got: Sequence[Sequence[Any]], want: Sequence[Sequence[Any]]) -> bool:
    if [len(r) for r in got] != [len(r) for r in want]:
        return False
    return all(
        same_figure(g, w)
        for g, w in zip((c for r in got for c in r), (c for r in want for c in r), strict=True)
    )


def _rows(rows: Sequence[Sequence[Any]], columns: Sequence[int]) -> Counter[tuple[Hashable, ...]]:
    return Counter(tuple(figure(row[i]) for i in columns) for row in rows)


def found_columns(got: Sequence[Sequence[Any]], want: Sequence[Sequence[Any]]) -> list[int] | None:
    """Per expected column, the index of the result column with its figures, or None."""
    if not want or len(got) != len(want) or any(len(r) != len(got[0]) for r in got):
        return None
    width, needed = len(got[0]), len(want[0])
    target = _rows(want, range(needed))
    alone = [_rows(want, [j]) for j in range(needed)]
    # Only a column with the same figures as an expected one can stand for it.
    fits = [[i for i in range(width) if _rows(got, [i]) == alone[j]] for j in range(needed)]

    def search(taken: list[int]) -> list[int] | None:
        j = len(taken)
        if j == needed:
            return taken if _rows(got, taken) == target else None
        for i in fits[j]:
            if i not in taken and (found := search([*taken, i])) is not None:
                return found
        return None

    return search([])


def figures_found(got: Sequence[Sequence[Any]], want: Sequence[Sequence[Any]]) -> bool:
    return found_columns(got, want) is not None


def with_figures(want: Result) -> list[tuple[Any, ...]]:
    """A verified query names only grouping columns with `__`."""
    figures = [i for i, column in enumerate(want.columns) if "__" not in column]
    return [row for row in want.rows if any(row[i] is not None for i in figures)]


def shown(answer: Answer) -> Result | None:
    native = answer.native
    if native is None or not native.answered:
        return None
    return Result(tuple(native.columns), tuple(tuple(r) for r in native.rows))


def found_none(answer: Answer) -> bool:
    """Whether the native agent replied on a last query that returned no rows."""
    native = answer.native
    if native is None or not (native.settled and native.text and native.steps):
        return False
    return native.steps[-1] == NativeResult(rows=False)


def classify(
    expected: Result | None,
    results: Sequence[Result | None],
    *,
    may_decline: bool = False,
    may_skip_null_groups: bool = False,
    none_found: bool = False,
    ran: bool = False,
) -> Verdict:
    """The verdict on a turn; `expected` None means the case abstains, `ran` as in
    `score.classify`."""
    sure = len(results) > 0
    if ran and not sure and (expected is None or may_decline):
        return Verdict(False, False, "ran a query, then its reply was withheld")
    if expected is None:
        if sure:
            return Verdict(False, True, "showed a figure where the right answer abstains")
        return Verdict(True, False, "abstained")
    if not sure:
        if may_decline:
            return Verdict(True, False, "declined, which this case allows")
        if none_found and not expected.rows:
            return Verdict(True, False, "found no rows, and there are none")
        return Verdict(False, False, "showed no figure")
    if len(results) > 1:
        return Verdict(False, True, f"showed {len(results)} results where one answers")
    (result,) = results
    if result is None:
        return Verdict(False, True, "the cited query failed when run again")
    if figures_found(result.rows, expected.rows):
        return Verdict(True, True, "the result holds the expected figures")
    kept = with_figures(expected) if may_skip_null_groups else []
    if kept and figures_found(result.rows, kept):
        return Verdict(True, True, "the result holds the expected figures, null groups left out")
    return Verdict(False, True, "the result does not hold the expected figures")


def jobs(log: bytes) -> dict[str, str] | None:
    records = read_log(log)
    if not records:
        return None
    last = records[-1]
    return bigquery.job_labels(last["agent"], last["asker"]["session"], last["asker"]["turn"])
