"""The model behind the own agent: one protocol, one factory, one scripted implementation.

The model names queries by id only. `model_from_config` picks the first model not spent of
`LEDGER_LAB_AGENT_MODEL`'s chain; the glossary and cell text it reads are not vouched for."""

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Protocol

MODEL_VARIABLE = "LEDGER_LAB_AGENT_MODEL"
SCRIPTED = "scripted"
CLAUDE_PREFIX = "claude-"
READ_ONLY_TOOL = "run_metric_query"


@dataclass(frozen=True)
class VerifiedQuery:
    id: str
    question: str
    metric: str
    version: int
    sql: str


@dataclass(frozen=True)
class GlossaryTerm:
    id: str
    term: str
    definition: str


@dataclass(frozen=True)
class ColumnDescription:
    table: str
    column: str
    description: str


@dataclass(frozen=True)
class Citation:
    """The verified query's result as the asking persona; `freshness` is None when unknown."""

    query: str
    metric: str
    version: int
    sql: str
    columns: tuple[str, ...]
    rows: tuple[tuple[Any, ...], ...]
    freshness: datetime | None


@dataclass(frozen=True)
class Refusal:
    """`code` is the reason as the audit record keeps it."""

    query: str
    reason: str
    tool: str = READ_ONLY_TOOL
    code: str = field(default="failed", compare=False)


@dataclass(frozen=True)
class ToolCall:
    """`query` is a verified query's id for the default tool."""

    query: str
    tool: str = READ_ONLY_TOOL


@dataclass(frozen=True)
class Reply:
    """The answer in words, ending the turn. Figures are `{query:row:column}` references;
    a stray digit withholds it."""

    text: str


@dataclass(frozen=True)
class Exchange:
    turn: int
    question: str
    answer: str


@dataclass(frozen=True)
class Turn:
    """What the model sees at one step; it holds no persona id and no connection."""

    question: str
    queries: tuple[VerifiedQuery, ...]
    results: tuple[Citation | Refusal, ...]
    glossary: tuple[GlossaryTerm, ...] = ()
    columns: tuple[ColumnDescription, ...] = ()
    history: tuple[Exchange, ...] = ()
    withheld: str = ""
    reasons: tuple[str, ...] = ()


class Model(Protocol):
    def plan(self, turn: Turn) -> tuple[ToolCall, ...]:
        """Planned on the question and verified queries alone, before any result is seen."""
        ...

    def step(self, turn: Turn) -> ToolCall | Reply: ...


class ModelNotConfigured(ValueError):
    """A model name this module does not build."""


class ScriptedModel:
    """Replays a fixed question-to-query script."""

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
    if isinstance(result, Citation):
        rows = "; ".join(
            ", ".join(
                f"{column} = {{{result.query}:{number}:{column}}}" for column in result.columns
            )
            for number in range(1, len(result.rows) + 1)
        )
        return f"{result.metric}, by the verified query {result.query}: {rows or 'no rows'}"
    return f"The verified query {result.query} gave no answer: {result.reason}"


def chain(environ: Mapping[str, str]) -> tuple[str, ...]:
    """The models `LEDGER_LAB_AGENT_MODEL` names, in fallback order."""
    names = tuple(n.strip() for n in (environ.get(MODEL_VARIABLE, "") or SCRIPTED).split(","))
    if any(not n for n in names) or len(set(names)) < len(names):
        raise ModelNotConfigured(f"{MODEL_VARIABLE} names a model twice or an empty one")
    if SCRIPTED in names and len(names) > 1:
        raise ModelNotConfigured(f"{MODEL_VARIABLE}: {SCRIPTED!r} takes no fallback")
    from agent.claude import PRICES
    from agent.hosted import is_free

    for at, name in enumerate(names):
        # The paid model: a priced Claude one, alone or last after free ones only.
        if name.startswith(CLAUDE_PREFIX) and (
            name not in PRICES or at < len(names) - 1 or not all(map(is_free, names[:at]))
        ):
            raise ModelNotConfigured(
                f"{MODEL_VARIABLE}: {name!r} may only come alone or last after free models,"
                f" as one of {sorted(PRICES)}"
            )
    return names


# Marked by the run loop.
SPENT: set[str] = set()


def current(environ: Mapping[str, str]) -> str | None:
    """The chain's first model not spent."""
    return next((n for n in chain(environ) if n not in SPENT), None)


def describe(environ: Mapping[str, str], name: str) -> dict[str, Any]:
    """What a run records of one model: provider, settings, price, listing."""
    if name == SCRIPTED:
        return {"id": name, "provider": None}
    if name.startswith(CLAUDE_PREFIX):
        from agent import claude

        return {"id": name} | claude.describe(name, claude.client_from_config(environ))
    from agent import hosted

    return {"id": name} | hosted.describe(name, environ.get(hosted.KEY_VARIABLE) or None)


def model_from_config(environ: Mapping[str, str], queries: Mapping[str, VerifiedQuery]) -> Model:
    """The chain's current model: scripted, hosted (`:free`) or Claude (`claude-`)."""
    name = current(environ)
    if name is None:
        raise ModelNotConfigured(f"every model {MODEL_VARIABLE} names is spent")
    if name != SCRIPTED:
        from agent.hosted import hosted_from_config, is_free

        if name.startswith(CLAUDE_PREFIX):
            from agent.claude import claude_from_config

            return claude_from_config(environ, name)
        if not is_free(name):
            raise ModelNotConfigured(
                f"{MODEL_VARIABLE}={name!r}: the models built are {SCRIPTED!r}, hosted ones "
                f"whose id ends ':free' and Claude ones whose id starts {CLAUDE_PREFIX!r}"
            )
        return hosted_from_config(environ, name)
    script: dict[str, str] = {}
    for query in queries.values():
        if query.question in script:
            raise ValueError(f"{query.id} and {script[query.question]} share a question")
        script[query.question] = query.id
    return ScriptedModel(script)
