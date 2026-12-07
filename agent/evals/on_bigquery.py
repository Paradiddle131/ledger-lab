"""The golden set played on the lab's BigQuery as each case's persona, through the own agent's
BigQuery mode (`agent/bigquery.py`) or the native data agent (`agent/native.py`).

`make evals ON=bigquery [AGENT=native]` (`agent/evals/runs.py`) plays every golden case this way
and keeps the run folder it keeps on the sample; this module holds what differs:

- the yardstick: the golden set's frozen rows are the committed sample's, not the warehouse's, so
  each case's expected result is its verified query run as the case's persona on BigQuery in the
  same case-repeat (`Seams.yardstick`), before the agent is asked; a case expecting `abstains`
  still expects an abstention, and runs no yardstick;
- both agents are scored by one rule (`classify`), laid out as the golden set's: the own agent's
  answer by each SQL it cites, run again as the persona on BigQuery (`Seams.rerun`), the native
  agent's by its last result, when `ask` answered with it; a result is right when every column of
  the yardstick has a distinct column of it holding the same figures, its rows as a multiset
  (`figures_found`), each number to 9 significant digits (`figure`). Column names are not
  compared, since the native agent names its columns itself and may show its working beside the
  figure asked for; the own agent's re-run is the yardstick's own SQL when it chose the right
  query, so for it the rule is the golden set's in effect;
- each verdict line carries the labels of the turn's BigQuery jobs (`bigquery.job_labels`, read
  from the turn's audit record): every job of an own-agent turn carries them, while a native turn
  puts them only on its identity check and its dry runs, since its chat call carries no labels,
  so the native agent's own jobs are not found by them; the yardstick's and the re-runs' jobs
  carry the agent label `eval-scorer`, apart from both agents'.

`seams(project, client, agent)` builds the BigQuery seams; tests hand stand-ins.

Stated limits:
- the audit records' `data` names the local sample build the runner made, not the warehouse build
  the turn read: nothing yet describes a BigQuery build in an audit record's terms;
- the yardstick runs the verified query the case names, so a definition wrong on the warehouse
  scores both agents against the same wrong rows;
- a yardstick of no rows is never matched by a native answer, which `ask` answers only with rows.
"""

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

BIGQUERY = "bigquery"
SAMPLE = "sample"
AGENTS = {"own": AGENT, "native": NATIVE_AGENT}
SCORER = "eval-scorer"

# A verified query, or SQL an answer cites, run as a persona: its result, None when it failed.
Runs = Callable[[str, VerifiedQuery], Result | None]
# The native mode `agent.ask.ask` takes: persona, question, job labels, aggregate tables handed.
NativeMode = Callable[[str, str, Mapping[str, str], frozenset[str]], NativeAnswer]


@dataclass(frozen=True)
class Seams:
    """What a BigQuery run asks through: the own agent's connection-maker, the native mode (None
    for the own agent), and the scorer's runs of a verified query and of cited SQL as a persona."""

    agent: str
    as_persona: Callable[[str], Any]
    native: NativeMode | None
    yardstick: Runs
    rerun: Runs


def seams(project: str, client: httpx.Client, agent: str, **minting: Any) -> Seams:
    """The seams on the lab's BigQuery: each connection a token minted anew for the persona
    (`minting` goes to `bigquery.connector`, and to the native mode, as `env` and `run`)."""
    connect = bigquery.connector(project, client, **minting)
    limits = load_limits()
    counter = iter(range(1, 1 << 62))

    def ran(persona: str, query: VerifiedQuery) -> Result | None:
        # The scorer's jobs are labelled apart from both agents', one turn number per job.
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
    """A cell as the figures are compared: a number, or text that reads as one (the native agent's
    rows come back as JSON), rounded to 9 significant digits, so a total summed in another order
    still matches; an infinity as itself; a NaN as a key equal to nothing, itself included; a bool,
    a null or other text as itself."""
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
    return ("number", float(f"{number:.9g}"))


def same_figure(got: Any, want: Any) -> bool:
    return figure(got) == figure(want)


def same_figures(got: Sequence[Sequence[Any]], want: Sequence[Sequence[Any]]) -> bool:
    """Equal shapes and, cell by cell in order, the same `figure`."""
    if [len(r) for r in got] != [len(r) for r in want]:
        return False
    return all(
        same_figure(g, w)
        for g, w in zip((c for r in got for c in r), (c for r in want for c in r), strict=True)
    )


def _rows(rows: Sequence[Sequence[Any]], columns: Sequence[int]) -> Counter[tuple[Hashable, ...]]:
    """The rows cut to `columns`, as a multiset of their figures: compared in one pass, in any
    row order."""
    return Counter(tuple(figure(row[i]) for i in columns) for row in rows)


def found_columns(got: Sequence[Sequence[Any]], want: Sequence[Sequence[Any]]) -> list[int] | None:
    """For each column of `want`, the index of a distinct column of `got`, such that the rows of
    `got` cut to those columns are the rows of `want` as a multiset of figures; None when the row
    counts differ, a row's width differs or no such columns exist. The agent may name its columns
    itself and show its working beside the figure asked for (the counts beside a rate), so a
    column is matched by its figures, never by its name."""
    if not want or len(got) != len(want) or any(len(r) != len(got[0]) for r in got):
        return None
    width, needed = len(got[0]), len(want[0])
    target = _rows(want, range(needed))
    alone = [_rows(want, [j]) for j in range(needed)]
    # Only a column holding the same figures as an expected column, as a multiset, can stand for it.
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
    """The expected figures, each in a column of the result, its rows in any order."""
    return found_columns(got, want) is not None


def shown(answer: Answer) -> Result | None:
    """The figures a native turn showed its reader: its last result, when `ask` answered with it
    (the last query settled with rows and a final text, and nothing withheld it); else None."""
    native = answer.native
    if native is None or not (native.settled and native.rows and native.text):
        return None
    return Result(tuple(native.columns), tuple(tuple(r) for r in native.rows))


def classify(
    expected: Result | None, results: Sequence[Result | None], *, may_decline: bool = False
) -> Verdict:
    """The verdict on a turn on BigQuery, either agent's: `expected` is the yardstick (None:
    abstains), `results` what the turn showed, one per figure it gave (the own agent's citations
    run again, None for one that failed; the native agent's last result, or none); with
    `may_decline`, showing no figure is right too. Laid out as the golden set's `score.classify`,
    the results compared by `figures_found`."""
    sure = len(results) > 0
    if expected is None:
        if sure:
            return Verdict(False, True, "showed a figure where the right answer abstains")
        return Verdict(True, False, "abstained")
    if not sure:
        if may_decline:
            return Verdict(True, False, "declined, which this case allows")
        return Verdict(False, False, "showed no figure")
    if len(results) > 1:
        return Verdict(False, True, f"showed {len(results)} results where one answers")
    (result,) = results
    if result is None:
        return Verdict(False, True, "the cited query failed when run again")
    if figures_found(result.rows, expected.rows):
        return Verdict(True, True, "the result holds the expected figures")
    return Verdict(False, True, "the result does not hold the expected figures")


def jobs(log: bytes) -> dict[str, str] | None:
    """The labels the jobs of the log's last turn carry: its agent, session and turn."""
    records = read_log(log)
    if not records:
        return None
    last = records[-1]
    return bigquery.job_labels(last["agent"], last["asker"]["session"], last["asker"]["turn"])
