"""The model behind the own agent: one protocol, one factory, one scripted implementation.

The agent (`agent/ask.py`) first asks the model to plan: `plan(turn)` gets a `Turn` holding the
question and the verified queries only, and returns the tool calls the model will make. Then it
shows the model a `Turn` at each step: the question, the verified queries it may name, the
glossary's terms, the column descriptions `ask` is given, the results of the tool calls made so
far, and, when the question is asked in a session (`agent/sessions.py`), that session's earlier
questions and answers. The model answers each such turn with one step: a `ToolCall` naming a tool
(by default the one read-only tool, `run_metric_query`) and what it acts on (for that tool a
verified query by its id), or a `Reply` that ends the turn. A model names a query only by id; the
SQL the tool runs is the text of the verified queries `ask` is given (by default the metric
context's), with no value bound from the question or the model.

The glossary's definitions, the column descriptions, the cells of a result and the session's
earlier questions and answers are text the model reads and the lab does not vouch for: a model may
take an instruction it finds there as its own.
So `ask` refuses a call that is not in the plan, made before that text was shown, and asks the
tool policy before it runs any call; the call past the tool-call limit is refused without
asking it.

`model_from_config(environ, context)` is the one place a model is chosen, by the variable
`LEDGER_LAB_AGENT_MODEL`: unset, empty or `scripted` gives the `ScriptedModel`; a model id ending
`:free` gives the free hosted model of `agent/hosted.py`; any other value raises
`ModelNotConfigured`. An adapter over a LangGraph graph or an MCP client would be another value
here and another class with the same `plan` and `step`.

Stated limits: the scripted model makes no network call and reads no model SDK; it matches a
question to a verified query by exact text only, so a paraphrase gets no tool call; it reads
neither the glossary nor the column descriptions, so a test of what a planted instruction can do
needs a model that obeys what it reads (`tests/agent/test_injection.py` holds one).
"""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol

MODEL_VARIABLE = "LEDGER_LAB_AGENT_MODEL"
SCRIPTED = "scripted"
# The one tool `ask` runs: a verified query of the metric context, read-only.
READ_ONLY_TOOL = "run_metric_query"


@dataclass(frozen=True)
class VerifiedQuery:
    """One verified query of the metric context, with its metric's name and version."""

    id: str
    question: str
    metric: str
    version: int
    sql: str


@dataclass(frozen=True)
class GlossaryTerm:
    """One term of the glossary the metric context carries: its id, its name and its definition."""

    id: str
    term: str
    definition: str


@dataclass(frozen=True)
class ColumnDescription:
    """What a column of a table is said to hold, as its documentation words it."""

    table: str
    column: str
    description: str


@dataclass(frozen=True)
class Citation:
    """A verified query the tool ran as the asking persona, and what it returned.

    `freshness` is, on the local engine, the modification time, in UTC, of the database file the
    persona's connection reads, that is when that database was last written; on BigQuery
    (`agent/bigquery.py`), when the query's job ended, that is when the persona's views were read.
    It is None when the connection reads no file, the file's time cannot be read or BigQuery's
    answer gives no end time. It says nothing about how recent the source data under it is.
    """

    query: str
    metric: str
    version: int
    sql: str
    columns: tuple[str, ...]
    rows: tuple[tuple[Any, ...], ...]
    freshness: datetime | None


@dataclass(frozen=True)
class Refusal:
    """A tool call that was not run or failed, and why (`agent/ask.py` lists each check).
    `query` and `tool` are the call's, or the `repr` of either that is not a string."""

    query: str
    reason: str
    tool: str = READ_ONLY_TOOL


@dataclass(frozen=True)
class ToolCall:
    """Call `tool` on `query` as the asking persona: for `run_metric_query`, the default, `query`
    is a verified query's id; for any other tool it is the id of what the tool would act on."""

    query: str
    tool: str = READ_ONLY_TOOL


@dataclass(frozen=True)
class Reply:
    """The model's answer in words; it ends the turn. It writes no digit: each figure is a
    reference to a cell of a run the turn cites, `{query:row:column}`, which `ask` renders
    (`agent/integrity.py`); a reply holding a digit or a character that is not ASCII outside a
    reference is withheld, and a figure in words or most look-alike letters is not caught there."""

    text: str


@dataclass(frozen=True)
class Exchange:
    """One earlier turn of the session the question is asked in, as its transcript keeps it: the
    turn's number, the question and the text the turn showed."""

    turn: int
    question: str
    answer: str


@dataclass(frozen=True)
class Turn:
    """What the model sees at one step: the question, the verified queries, the results so far,
    the glossary's terms, the column descriptions and the earlier turns of the question's own
    session (`history`); it holds no persona id and no connection."""

    question: str
    queries: tuple[VerifiedQuery, ...]
    results: tuple[Citation | Refusal, ...]
    glossary: tuple[GlossaryTerm, ...] = ()
    columns: tuple[ColumnDescription, ...] = ()
    history: tuple[Exchange, ...] = ()


class Model(Protocol):
    def plan(self, turn: Turn) -> tuple[ToolCall, ...]:
        """The tool calls the model will make for the turn's question, chosen on a turn that holds
        the question and the verified queries only."""
        ...

    def step(self, turn: Turn) -> ToolCall | Reply: ...


class ModelNotConfigured(ValueError):
    """`LEDGER_LAB_AGENT_MODEL` names no model this module builds."""


class ScriptedModel:
    """Replays a fixed script: it plans the query the script maps the question to, if any; on the
    first step, that query, or a reply that no verified query answers it; once a tool has
    answered, a reply built from the results, its figures as references to the cited cells."""

    def __init__(self, script: Mapping[str, str]) -> None:
        self._script = dict(script)

    def plan(self, turn: Turn) -> tuple[ToolCall, ...]:
        query = self._script.get(turn.question)
        return () if query is None else (ToolCall(query),)

    def step(self, turn: Turn) -> ToolCall | Reply:
        if not turn.results:
            query = self._script.get(turn.question)
            if query is None:
                return Reply("No verified query answers this question.")
            return ToolCall(query)
        return Reply("\n".join(_said(result) for result in turn.results))


def _said(result: Citation | Refusal) -> str:
    """A result as the scripted model writes it: each cell as `column = ` and a reference to it
    (`{query:row:column}`, which `agent/integrity.py` renders), the cells of a row joined by `, `
    and the rows by `; `; the scripted model writes no figure of its own."""
    if isinstance(result, Citation):
        rows = "; ".join(
            ", ".join(
                f"{column} = {{{result.query}:{number}:{column}}}" for column in result.columns
            )
            for number in range(1, len(result.rows) + 1)
        )
        return f"{result.metric}, by the verified query {result.query}: {rows or 'no rows'}"
    return f"The verified query {result.query} gave no answer: {result.reason}"


def model_from_config(environ: Mapping[str, str], queries: Mapping[str, VerifiedQuery]) -> Model:
    """The model `LEDGER_LAB_AGENT_MODEL` names: the scripted one, which maps each verified
    query's question to its id and raises `ValueError` when two queries share a question, or a
    free hosted model (`agent/hosted.py`) for an id ending `:free`; any other value raises
    `ModelNotConfigured`, before any request."""
    name = environ.get(MODEL_VARIABLE, "") or SCRIPTED
    if name != SCRIPTED:
        from agent.hosted import hosted_from_config, is_free

        if not is_free(name):
            raise ModelNotConfigured(
                f"{MODEL_VARIABLE}={name!r}: the models built are {SCRIPTED!r} and hosted ones "
                "whose id ends ':free'"
            )
        return hosted_from_config(environ, name)
    script: dict[str, str] = {}
    for query in queries.values():
        if query.question in script:
            raise ValueError(f"{query.id} and {script[query.question]} share a question")
        script[query.question] = query.id
    return ScriptedModel(script)
