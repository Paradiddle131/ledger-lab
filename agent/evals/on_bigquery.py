"""The golden set played on the lab's BigQuery as each case's persona, through the own agent's
BigQuery mode (`agent/bigquery.py`) or the native data agent (`agent/native.py`).

`make evals ON=bigquery [AGENT=native]` (`agent/evals/runs.py`) plays every golden case this way
and keeps the run folder it keeps on the sample; this module holds what differs:

- the yardstick: the golden set's frozen rows are the committed sample's, not the warehouse's, so
  each case's expected result is its verified query run as the case's persona on BigQuery in the
  same case-repeat (`Seams.yardstick`), before the agent is asked; a case expecting `abstains`
  still expects an abstention, and runs no yardstick;
- the own agent is scored as on the sample (`score.classify`): each SQL its answer cites is run
  again as the persona on BigQuery (`Seams.rerun`), its columns by name and its rows as a
  multiset compared with the yardstick's;
- the native agent names its columns itself and may show its working beside the figure asked
  for, so its answer is scored by `classify_native`: right when every column of the yardstick
  has a distinct column of the agent's last result holding the same figures (`figures_found`);
  a turn that showed no figure (abstained, refused or withheld by `ask`) cites nothing;
- each verdict line names the turn's BigQuery jobs by their labels (`bigquery.job_labels`, read
  from the turn's audit record), so the bytes each agent billed can be read from the jobs view
  afterwards; the yardstick's and the re-runs' jobs carry the agent label `eval-scorer`, apart
  from both agents'.

`seams(project, client, agent)` builds the BigQuery seams; tests hand stand-ins.

Stated limits:
- the audit records' `data` names the local sample build the runner made, not the warehouse build
  the turn read: nothing yet describes a BigQuery build in an audit record's terms;
- the yardstick runs the verified query the case names, so a definition wrong on the warehouse
  scores both agents against the same wrong rows.
"""

import math
from collections.abc import Callable, Mapping, Sequence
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


def same_figure(got: Any, want: Any) -> bool:
    """Equal finite numbers to a relative 1e-9 (and 1e-9 near zero), the same infinity, or equal
    other values; a NaN equals nothing. The native agent's rows come back as JSON, so a number may
    arrive as text."""
    try:
        g, w = float(got), float(want)
    except (TypeError, ValueError, OverflowError):
        return bool(got == want)
    if not (math.isfinite(g) and math.isfinite(w)):
        return g == w
    return math.isclose(g, w, rel_tol=1e-9, abs_tol=1e-9)


def same_figures(got: Sequence[Sequence[Any]], want: Sequence[Sequence[Any]]) -> bool:
    """Equal shapes and, cell by cell in order, `same_figure`."""
    if [len(r) for r in got] != [len(r) for r in want]:
        return False
    return all(
        same_figure(g, w)
        for g, w in zip((c for r in got for c in r), (c for r in want for c in r), strict=True)
    )


def _paired(got: Sequence[Sequence[Any]], want: Sequence[Sequence[Any]]) -> bool:
    """Whether the rows of `got` pair one to one with the rows of `want` by `same_figures`, in
    any order."""
    if len(got) != len(want):
        return False

    def pair(i: int, used: frozenset[int]) -> bool:
        if i == len(want):
            return True
        return any(
            j not in used and same_figures([got[j]], [want[i]]) and pair(i + 1, used | {j})
            for j in range(len(got))
        )

    return pair(0, frozenset())


def found_columns(got: Sequence[Sequence[Any]], want: Sequence[Sequence[Any]]) -> list[int] | None:
    """For each column of `want`, the index of a distinct column of `got`, such that the rows of
    `got` cut to those columns pair one to one with the rows of `want`, in any order; None when
    the row counts differ, a row's width differs or no such columns exist. The native agent may
    show its working beside the figure asked for (the counts beside a rate), and names its
    columns itself, so a column is matched by its figures, never by its name."""
    if not want or len(got) != len(want) or any(len(r) != len(got[0]) for r in got):
        return None
    width, needed = len(got[0]), len(want[0])

    def search(taken: list[int]) -> list[int] | None:
        j = len(taken)
        if j == needed:
            return taken if _paired([[r[i] for i in taken] for r in got], want) else None
        for i in range(width):
            if i in taken or not _paired([[r[i]] for r in got], [[r[j]] for r in want]):
                continue
            if (found := search([*taken, i])) is not None:
                return found
        return None

    return search([])


def figures_found(got: Sequence[Sequence[Any]], want: Sequence[Sequence[Any]]) -> bool:
    """The expected figures, each in a column of the native answer, its rows in any order."""
    return found_columns(got, want) is not None


def shown(answer: Answer) -> Result | None:
    """The figures a native turn showed its reader: its last result, when `ask` answered with it
    (the last query settled with rows and a final text, and nothing withheld it); else None."""
    native = answer.native
    if native is None or not (native.settled and native.rows and native.text):
        return None
    return Result(tuple(native.columns), tuple(tuple(r) for r in native.rows))


def classify_native(expected: Result | None, answered: Result | None) -> Verdict:
    """The verdict on a native answer: `expected` is the yardstick (None: abstains), `answered`
    what the turn showed (None: no figure). Sure is whether it showed a figure."""
    if expected is None:
        if answered is not None:
            return Verdict(False, True, "showed a figure where the right answer abstains")
        return Verdict(True, False, "abstained")
    if answered is None:
        return Verdict(False, False, "showed no figure")
    if figures_found(answered.rows, expected.rows):
        return Verdict(True, True, "its last result holds the expected figures")
    return Verdict(False, True, "its last result does not hold the expected figures")


def jobs(log: bytes) -> dict[str, str] | None:
    """The labels the jobs of the log's last turn carry: its agent, session and turn."""
    records = read_log(log)
    if not records:
        return None
    last = records[-1]
    return bigquery.job_labels(last["agent"], last["asker"]["session"], last["asker"]["turn"])
