"""Answer a persona's question with the own agent, or the native agent when `native=` is given.

`ask` runs verified metric queries read-only as the persona and writes one audit record per turn.
A reply is shown only when `agent.integrity` passes it.

`python -m agent.ask <persona> "<question>"` asks the local build and logs
in `logs/ask/`.
"""

import argparse
import contextlib
import os
import re
import sys
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import duckdb
import yaml

from access.identities import UnknownPersonaError, identity
from agent import aggregates as minimum_group
from agent import bigquery, integrity
from agent.audit import (
    AuditLog,
    AuditWriteFailed,
    FileLog,
    UnboundValue,
    bind,
    cell_text,
    new_salt,
    seal,
    sealed_result,
)
from agent.hosted import ModelUnavailable
from agent.integrity import WITHHELD
from agent.limits import (
    BYTES_CAP,
    TURN_CAP,
    CapReached,
    Limits,
    estimated_rows,
    load_limits,
    rows_held,
    run_capped,
    turns_today,
)
from agent.model import (
    READ_ONLY_TOOL,
    Citation,
    ColumnDescription,
    Exchange,
    GlossaryTerm,
    Model,
    ModelNotConfigured,
    Refusal,
    Reply,
    ScriptedModel,
    ToolCall,
    Turn,
    VerifiedQuery,
    model_from_config,
)
from agent.native import NATIVE_AGENT, NativeAgentError, NativeAnswer, Step
from agent.policy.tools import Entity, authorize
from agent.sessions import Conversation, ForeignSession
from semantics import bundle

REPO = Path(__file__).resolve().parents[1]
CONTEXT = REPO / "semantics" / "context.json"
MODEL = REPO / bundle.OSSIE
PERSONAS = REPO / "access" / "personas.yaml"
TOOL = READ_ONLY_TOOL
# The policy resource type of each tool; an undeclared tool is asked about a `Metric`.
RESOURCE = {TOOL: "Metric", "propose_entry": "Ledger"}
MAX_TOOL_CALLS = 3
# At this many refused calls, the planned calls not yet made still run, through the checks.
MAX_REFUSALS = 5
MAX_STEPS = MAX_TOOL_CALLS + MAX_REFUSALS + 1
CAPPED = (
    f"The model's further tool calls were refused after {MAX_REFUSALS} refused calls; the calls it"
    " planned were run without it."
)
QUERY_CAPPED = "A query reached a spending cap, so the turn was stopped: {reason}."
TURN_CAPPED = (
    "This persona has asked as many questions as a person may in 24 hours; no query was run."
)
UNPLANNED = (
    "the call is not one the model planned before it was shown anything but the question and"
    " the verified queries, or it was planned fewer times"
)
# Schema names allowed on the search path (`access/compile.py`).
SCHEMA = re.compile(r"[a-z_][a-z0-9_]*")

ENGINE = "duckdb"
AGENT = "own-agent"
NativeMode = Callable[[str, str, Mapping[str, str], frozenset[str]], NativeAnswer]
NATIVE_WITHHELD = "The native agent's answer is withheld: {reason}."
NO_ROWS = "The data you may read holds no rows for this, so there is no figure to give."
CANNOT_RUN = (
    "The query planned for this could not be run on the data you may read, so there is no figure"
    " to give."
)
CAP = "model-call-cap"
REFUSAL_CAP = "model-refusal-cap"
UNPLANNED_REASON = "unplanned"
# Fullmatch, not match: the audit schema's pattern lets a trailing newline through.
FOREIGN_SESSION = "foreign-session"
SESSION_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,62}[a-z0-9]")
MODEL_ERROR, POLICY_ERROR, CONNECTION_ERROR, TOOL_ERROR = (
    "model-error",
    "policy-error",
    "connection-error",
    "tool-error",
)

# A local DuckDB or BigQuery connection; the tool runs on either.
Connection = duckdb.DuckDBPyConnection | bigquery.BigQueryConnection
AsPersona = Callable[[str], Connection]


class NoPersonaError(ValueError):
    """A question asked without a catalogue persona: no answer, no model step, no connection."""


@dataclass(frozen=True)
class Answer:
    """The reply, its citations and its refused calls, in the order made, and the id of the data
    build it read, as its audit record names it."""

    persona: str
    question: str
    text: str
    citations: tuple[Citation, ...]
    refusals: tuple[Refusal, ...]
    native: NativeAnswer | None = None
    build: str = ""
    # A native turn's SQL steps, kept when its answer is withheld, so what it read is known.
    native_steps: tuple[Step, ...] = ()
    # The figure check's rules that withheld the shown reply, and the first reply when retried.
    withheld: tuple[str, ...] = ()
    retried: tuple[str, ...] = ()
    # False when the own agent's reply was withheld, a decline or a fixed no-figure line.
    figure: bool = True


@dataclass(frozen=True)
class Audit:
    """Where each turn's record is written, and the `release` and `data` it names."""

    log: AuditLog
    release: str
    data: Mapping[str, Any]


@dataclass(frozen=True)
class Run:
    """A query run that returned, as its record holds it."""

    text: str
    parameters: Mapping[str, Any]
    persona: str
    job: str
    at: str
    columns: tuple[str, ...]
    rows: tuple[tuple[Any, ...], ...]
    engine: str = ENGINE


# What a query gave, its log entry, what it read and the cap it reached.
Attempt = tuple[Citation | Refusal, Run | None, int, CapReached | None]


def load_personas(path: Path = PERSONAS) -> dict[str, Any]:
    """The personas catalogue as YAML holds it; its schema is not checked here."""
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def load_context(path: Path = CONTEXT, model: Path = MODEL) -> dict[str, VerifiedQuery]:
    """The verified queries of the metric context, by id."""
    context = bundle.context(path, model)
    return {
        query["id"]: VerifiedQuery(
            query["id"], query["question"], name, metric["version"], query["sql"]
        )
        for name, metric in context["metrics"].items()
        for query in metric.get("verified_queries", [])
    }


def load_glossary(path: Path = CONTEXT) -> tuple[GlossaryTerm, ...]:
    """The glossary of the metric context, its terms in the file's order."""
    context = bundle.context(path, MODEL)
    return tuple(
        GlossaryTerm(term_id, term["term"], term["definition"])
        for term_id, term in context["glossary"].items()
    )


def ask(
    persona: Any,
    question: str,
    *,
    as_persona: AsPersona,
    audit: Audit,
    model: Model | None = None,
    queries: Mapping[str, VerifiedQuery] | None = None,
    catalogue: Mapping[str, Any] | None = None,
    glossary: Sequence[GlossaryTerm] | None = None,
    columns: Sequence[ColumnDescription] = (),
    conversation: Conversation | None = None,
    limits: Limits | None = None,
    native: NativeMode | None = None,
    aggregates: Mapping[str, Any] | None = None,
    notes: Mapping[str, Sequence[str]] | None = None,
) -> Answer:
    """Answer `question` for `persona`, running tools only on `as_persona(persona)`'s connection.

    The defaults are the committed metric context, the personas catalogue and the cost ceilings.
    `notes` holds each table's open data alarms (`agent/feeds.py`); the native agent's go unused.
    """
    session = uuid.uuid4().hex
    # A native turn counts no aggregate table as read until the agent is asked.
    taking = AGENT if native is None else NATIVE_AGENT
    unread: tuple[str, ...] | None = None if native is None else ()
    history: tuple[Exchange, ...] = ()
    refusal: NoPersonaError | None = None
    personas: Mapping[str, Any] = {}
    if not isinstance(persona, str):
        refusal = NoPersonaError(f"a question needs the asking persona, not {persona!r}")
    else:
        try:
            personas = load_personas() if catalogue is None else catalogue
            identity(personas, persona)
        except (UnknownPersonaError, ValueError) as error:
            refusal = NoPersonaError(f"{persona!r} is not a persona of the catalogue")
            refusal.__cause__ = error
    if refusal is not None:
        outcome = ("refused", "no-identity")
        record(
            audit,
            None,
            session,
            question,
            outcome,
            [],
            [],
            str(refusal),
            agent=taking,
            aggregate_tables=unread,
        )
        raise refusal
    if conversation is not None:
        foreign: ForeignSession | None = None
        if not isinstance(conversation.session, str) or not SESSION_ID.fullmatch(
            conversation.session
        ):
            foreign = ForeignSession("no session of that id belongs to the asking persona")
        else:
            try:
                history = conversation.store.history(conversation.session, persona)
            except ForeignSession as error:
                foreign = error
        if foreign is not None:
            # Recorded under `ask`'s own session id: the given one may hold personal text.
            # Outside the `except`: an `AuditWriteFailed` must carry no context.
            outcome = ("refused", FOREIGN_SESSION)
            record(
                audit,
                persona,
                session,
                question,
                outcome,
                [],
                [],
                str(foreign),
                agent=taking,
                aggregate_tables=unread,
            )
            raise foreign
        session = conversation.session
    turn = history[-1].turn + 1 if history else 1
    held = _turn_held(audit, persona)
    with held:
        limits = load_limits() if limits is None else limits
        asked = datetime.now(UTC)
        records = _records(audit)
        if turns_today(records, persona, asked) >= limits.turns_per_person_per_day:
            outcome = ("stopped", TURN_CAP)
            written = record(
                audit,
                persona,
                session,
                question,
                outcome,
                [],
                [],
                TURN_CAPPED,
                turn,
                agent=taking,
                aggregate_tables=unread,
            )
            _keep(conversation, session, persona, Exchange(turn, question, TURN_CAPPED), written)
            return Answer(persona, question, TURN_CAPPED, (), (), build=built(audit))
        # Aggregate tables this persona has read, in any session, as the audit log holds them.
        aggregates = minimum_group.load_aggregates() if aggregates is None else aggregates
        mine = minimum_group.aggregate_tables(personas, aggregates, persona)
        persona_read = minimum_group.persona_reads(records, persona, mine)
        if native is not None:
            bundle.context(CONTEXT, MODEL)  # the native agent reads the context itself
            ordered = minimum_group.in_catalogue_order(aggregates, mine)
            handed = minimum_group.native_handed(ordered, persona_read)
            asking = (persona, session, question, turn)
            terms = load_glossary() if glossary is None else glossary
            screen = (load_context() if queries is None else queries, [t.definition for t in terms])
            return _ask_native(native, audit, asking, conversation, (mine, handed), screen)
        queries = load_context() if queries is None else queries
        shown = (tuple(load_glossary() if glossary is None else glossary), tuple(columns))
        model = model_from_config(os.environ, queries) if model is None else model
        connection: Connection | None = None
        results: list[Citation | Refusal] = []
        runs: list[Run] = []
        denied = unplanned = capped = blocked = False
        stopped: str | None = None
        calls = refused = 0
        # Spent of the cap: estimated rows locally, billed bytes on BigQuery.
        spent = 0
        labels = bigquery.job_labels(AGENT, session, turn)
        stage = MODEL_ERROR
        raised: Exception | None = None
        text = ""
        # The texts the model was shown that the lab does not vouch for.
        untrusted = (
            *(term.definition for term in shown[0]),
            *(column.description for column in shown[1]),
            *(exchange.answer for exchange in history),
        )
        retry: tuple[str, tuple[str, ...]] = ("", ())
        retried: tuple[str, ...] = ()
        steps = 0
        checked: integrity.Rendered | None = None

        def execute(call: ToolCall) -> bool:
            """Run one planned call through the checks; whether it was refused before the tool."""
            nonlocal connection, denied, calls, stage, spent, stopped, text, persona_read
            if not (isinstance(call.query, str) and isinstance(call.tool, str)):
                reason = "the tool or the query is not a string"
                results.append(Refusal(_text(call.query), reason, _text(call.tool), "not-a-call"))
                return True
            query = queries.get(call.query) if call.tool == TOOL else None
            if call.tool == TOOL and query is None:
                results.append(
                    Refusal(
                        call.query,
                        "the metric context holds no such verified query",
                        code="no-such-query",
                    )
                )
                return True
            stage = POLICY_ERROR
            resource = Entity(
                RESOURCE.get(call.tool, "Metric"), query.metric if query else call.query
            )
            decision = authorize(
                Entity("Persona", persona), call.tool, resource, {"session": session}
            )
            if not decision:
                reasons = "; ".join(decision.reasons)
                results.append(
                    Refusal(
                        call.query, f"the tool policy denied it: {reasons}", call.tool, "policy"
                    )
                )
                denied = True
                return True
            if query is None:
                results.append(
                    Refusal(
                        call.query, f"ask runs no tool named {call.tool}", call.tool, "no-such-tool"
                    )
                )
                return True
            read = minimum_group.reads(query.sql, mine)
            if (why := minimum_group.refusal(persona_read, read)) is not None:
                results.append(Refusal(call.query, why, call.tool, "small-group"))
                denied = True
                return True
            if connection is None:
                stage = CONNECTION_ERROR
                opened = as_persona(persona)
                if isinstance(opened, bigquery.BigQueryConnection):
                    # No query runs before the identity check: its jobs must run as the persona.
                    spent += bigquery.verify(opened, persona, personas, labels, limits, spent)
                connection = opened
            stage = TOOL_ERROR
            calls += 1
            result, run, used, cap = run_as(connection, query, persona, limits, spent, labels)
            spent += used
            if cap is not None and isinstance(result, Refusal):
                result = replace(result, code="spending-cap")
            results.append(result)
            if run is not None:
                runs.append(run)
                persona_read |= read
            if cap is not None and stopped is None:
                stopped = cap.reason
                text = QUERY_CAPPED.format(reason=cap)
            return False

        def past_the_cap(call: ToolCall) -> str:
            reason = f"the model made no reply within {MAX_TOOL_CALLS} tool calls"
            results.append(Refusal(_text(call.query), reason, _text(call.tool), "call-cap"))
            return reason

        try:
            stage = MODEL_ERROR
            planned = list(model.plan(Turn(question, tuple(queries.values()), ())))
            while True:
                stage = MODEL_ERROR
                turn_now = Turn(question, tuple(queries.values()), tuple(results), *shown, history)
                if retry[1]:
                    # The one step to write a withheld reply again; a call or a model error
                    # keeps the first reply.
                    try:
                        again = model.step(replace(turn_now, withheld=retry[0], reasons=retry[1]))
                    except ModelUnavailable:
                        again = None
                    text = again.text if isinstance(again, Reply) else retry[0]
                    break
                step = model.step(turn_now)
                steps += 1
                if isinstance(step, Reply):
                    text = step.text
                    citations = [r for r in results if isinstance(r, Citation)]
                    first = integrity.check(question, text, citations, queries, untrusted)
                    # A withheld reply is asked for once more, unless no run gave it a row to cite.
                    if first.text is None and steps < MAX_STEPS and any(c.rows for c in citations):
                        retry = (text, tuple(map(_failed, first.failures)))
                        retried = _rules(first.failures)
                        continue
                    checked = first
                    break
                if calls == MAX_TOOL_CALLS:
                    text, stopped = past_the_cap(step), CAP
                    break
                if step in planned:
                    planned.remove(step)
                    refused += execute(step)
                    if stopped is not None:
                        break
                    ran = any(isinstance(r, Citation) for r in results)
                    if not planned and not ran and _refused_one(results, queries):
                        blocked = True
                        break
                else:
                    results.append(
                        Refusal(_text(step.query), UNPLANNED, _text(step.tool), "unplanned")
                    )
                    unplanned = True
                    refused += 1
                if refused == MAX_REFUSALS:
                    # The model gets no more steps; its unmade planned calls run without it.
                    capped, text = True, CAPPED
                    for call in planned:
                        if calls == MAX_TOOL_CALLS:
                            past_the_cap(call)
                            stopped = CAP
                            break
                        execute(call)
                        if stopped is not None:
                            break
                    break
        except Exception as error:
            raised = error
        citations = [r for r in results if isinstance(r, Citation)]
        metrics = list(dict.fromkeys((c.metric, c.version) for c in citations))
        if raised is not None:
            if isinstance(raised, ModelUnavailable):
                # Lets a runner read the calls made before the model stopped.
                raised.results = tuple(results)
            # Outside the `except`: an `AuditWriteFailed` must carry no context.
            record(
                audit,
                persona,
                session,
                question,
                ("failed", stage),
                metrics,
                runs,
                None,
                turn,
                refused=refusals(results, queries),
            )
            raise raised
        # The reply is shown only as `agent/integrity.py` renders it.
        withheld = False
        rules: tuple[str, ...] = ()
        if stopped is None and not capped:
            result = checked or integrity.check(question, text, citations, queries, untrusted)
            declines = result.text is not None and integrity.declined(result.text, queries)
            empty = bool(citations) and (
                not any(c.rows for c in citations)
                if result.text is None
                else holds_no_figure(result.references, citations)
            )
            # "No query answers" and "no rows" are false when a query that might was refused.
            if blocked or ((declines or empty) and _refused_one(results, queries)):
                text, withheld = CANNOT_RUN, True
            elif declines and not denied:
                text, withheld = str(result.text), True
            elif empty and not declines:
                text, withheld = NO_ROWS, True
            elif result.text is None or declines:
                text, withheld = WITHHELD, True
                rules = _rules(result.failures) if citations else ()
            else:
                text, withheld = result.text, False
        if stopped is not None:
            outcome: tuple[str, str | None] = ("stopped", stopped)
        elif citations and not withheld:
            outcome = ("answered", None)
        elif capped:
            outcome = ("stopped", REFUSAL_CAP)
        elif denied:
            outcome = ("refused", "policy")
        elif unplanned:
            outcome = ("refused", UNPLANNED_REASON)
        else:
            outcome = ("abstained", None)
        noted = text
        if outcome[0] == "answered" and notes:
            tables = [minimum_group.tables_named(queries[c.query].sql) or () for c in citations]
            found = [n for named in tables for t in sorted(named) for n in notes.get(t, ())]
            noted = "\n\n".join((text, *dict.fromkeys(found)))
        written = record(
            audit,
            persona,
            session,
            question,
            outcome,
            metrics,
            runs,
            noted,
            turn,
            writer=written_by(model),
            refused=refusals(results, queries),
        )
        # Without the notes: the model would repeat them in the next turn.
        _keep(conversation, session, persona, Exchange(turn, question, text), written)
        return Answer(
            persona,
            question,
            noted,
            tuple(r for r in results if isinstance(r, Citation)),
            tuple(r for r in results if isinstance(r, Refusal)),
            build=built(audit),
            withheld=rules,
            retried=retried,
            figure=not withheld,
        )


def refusals(
    results: Sequence[Citation | Refusal], queries: Mapping[str, VerifiedQuery]
) -> list[dict[str, str]]:
    """The refused calls as the record keeps them, without any name the model made up."""
    kept = []
    for r in results:
        if isinstance(r, Refusal):
            named = {"tool": r.tool} if r.tool in RESOURCE else {}
            named |= {"query": r.query} if r.query in queries else {}
            kept.append(named | {"reason": r.code})
    return kept


def _refused_one(
    results: Sequence[Citation | Refusal], queries: Mapping[str, VerifiedQuery]
) -> bool:
    """Whether a planned verified query was refused."""
    return any(
        isinstance(r, Refusal) and (r.query in queries and r.tool == TOOL and r.reason != UNPLANNED)
        for r in results
    )


def _failed(failure: integrity.Failure) -> str:
    return failure.reason + (f", at {failure.number!r}" if failure.number else "")


def _rules(failures: Sequence[integrity.Failure]) -> tuple[str, ...]:
    return tuple(sorted({integrity.rule(f) for f in failures}))


def _ask_native(
    native: NativeMode,
    audit: Audit,
    asking: tuple[str, str, str, int],
    conversation: Conversation | None,
    tables: tuple[frozenset[str], frozenset[str]],
    screen: tuple[Mapping[str, VerifiedQuery], Sequence[str]],
) -> Answer:
    """The native-mode turn after `ask`'s checks; a table-rule breach, or a word only the
    glossary its instruction holds brought in, is withheld."""
    persona, session, question, turn = asking
    mine, handed = tables
    raised: Exception | None = None
    answered: NativeAnswer | None = None
    labels = bigquery.job_labels(NATIVE_AGENT, session, turn)
    try:
        answered = native(persona, question, labels, handed)
    except Exception as error:
        raised = error
    if raised is not None or answered is None:
        # A failed agent may still have read the tables it was handed; those count as read.
        outcome: tuple[str, str | None] = ("failed", CONNECTION_ERROR)
        read = sorted(handed)
        record(
            audit,
            persona,
            session,
            question,
            outcome,
            [],
            [],
            None,
            turn,
            agent=NATIVE_AGENT,
            aggregate_tables=read,
        )
        raise raised or NativeAgentError("the native agent answered nothing")
    generated = {
        "sql": list(answered.sql),
        "columns": list(answered.columns),
        "rows": [[cell_text(v) for v in row] for row in answered.rows],
    }
    outcome = ("answered", None) if answered.answered else ("abstained", None)
    named = minimum_group.native_named(answered.steps, mine)
    outside = minimum_group.native_outside(answered.steps, answered.references)
    text = answered.text
    shown: NativeAnswer | None = answered
    brought = integrity.introduced(text, question, (), *screen) if isinstance(text, str) else []
    why = minimum_group.native_withheld(handed, named, outside) or (
        brought[0].reason if brought else None
    )
    if why is not None:
        # Its queries ran, so the turn counts every table they name.
        outcome, text, shown = ("refused", "policy"), NATIVE_WITHHELD.format(reason=why), None
    written = record(
        audit,
        persona,
        session,
        question,
        outcome,
        [],
        [],
        text,
        turn,
        agent=NATIVE_AGENT,
        generated=generated,
        aggregate_tables=sorted(handed | named),
    )
    _keep(conversation, session, persona, Exchange(turn, question, text), written)
    return Answer(
        persona,
        question,
        text,
        (),
        (),
        native=shown,
        build=built(audit),
        native_steps=answered.steps,
    )


def built(audit: Audit) -> str:
    return audit.data["build"]["id"]


def holds_no_figure(
    references: Sequence[integrity.Reference], citations: Sequence[Citation]
) -> bool:
    """The persona's rows hold no figure behind the reply: every cell it cites is null, or it
    cites none and every run returned no rows. Called only after `integrity.check` passed."""
    if not references:
        return not any(c.rows for c in citations)
    runs = {c.query: c for c in citations}
    return all(
        all(cell is None for row in runs[r.query].rows for cell in row)
        if not r.row
        else runs[r.query].rows[r.row - 1][runs[r.query].columns.index(r.column)] is None
        for r in references
    )


def _turn_held(audit: Audit, persona: str) -> contextlib.ExitStack:
    """The persona's turn lock, held by the returned stack; a failure raises `AuditWriteFailed`."""
    stack = contextlib.ExitStack()
    failed = ""
    try:
        stack.enter_context(audit.log.turn(persona))
        return stack
    except Exception as error:
        failed = type(error).__name__
    raise AuditWriteFailed(
        f"the persona's turn could not be held ({failed}), so the turn is not taken and no answer"
        " is given"
    )


def _keep(
    conversation: Conversation | None,
    session: str,
    persona: str,
    exchange: Exchange,
    written: Mapping[str, Any],
) -> None:
    if conversation is not None:
        ended = datetime.strptime(written["at"], "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=UTC)
        conversation.store.add(session, persona, exchange, ended)


def _records(audit: Audit) -> list[dict[str, Any]]:
    """The log's records, to count the persona's turns; a failed read raises `AuditWriteFailed`."""
    failed = ""
    try:
        return audit.log.records()
    except Exception as error:
        failed = type(error).__name__
    raise AuditWriteFailed(
        f"the audit log could not be read ({failed}), so the turn is not taken and no answer is"
        " given"
    )


def _text(value: object) -> str:
    return value if isinstance(value, str) else repr(value)


def now() -> str:
    """The current instant as an RFC 3339 UTC time, to the microsecond."""
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def written_by(model: Any) -> dict[str, Any] | None:
    """An audit record's `model`: the id and call settings of the model a wrapper holds, or None
    for one that names neither (the scripted stand-in)."""
    while model is not None:
        name, settings = getattr(model, "model_id", None), getattr(model, "settings", None)
        if isinstance(name, str) and isinstance(settings, Mapping):
            return {"name": name, "settings": dict(settings)}
        model = getattr(model, "model", None)
    return None


def record(
    audit: Audit,
    persona: str | None,
    session: str,
    question: Any,
    outcome: tuple[str, str | None],
    metrics: list[tuple[str, int]],
    runs: list[Run],
    text: str | None,
    turn: int = 1,
    *,
    agent: str = AGENT,
    generated: Mapping[str, Any] | None = None,
    aggregate_tables: Sequence[str] | None = None,
    writer: Mapping[str, Any] | None = None,
    refused: Sequence[Mapping[str, str]] = (),
    lists: Sequence[tuple[str, str, list[dict[str, Any]]]] = (),
) -> dict[str, Any]:
    """Write one turn's record to `audit.log`; any failure raises `AuditWriteFailed`."""
    failed = ""
    try:
        kept: dict[str, tuple[str, Any]] = {}

        def sealed(path: str, value: Any) -> str:
            salt = new_salt()
            kept[path] = (salt, value)
            return seal(salt, value)

        asker: dict[str, Any] = {"session": session, "turn": turn}
        if persona is not None:
            asker["persona"] = persona
        entries = []
        for index, run in enumerate(runs):
            entry: dict[str, Any] = {"query": {"text": run.text}}
            if run.parameters:
                entry["query"]["parameters"] = sealed(
                    f"runs/{index}/query/parameters", dict(run.parameters)
                )
            entry |= {"as": run.persona, "engine": run.engine, "job": run.job, "at": run.at}
            result = sealed_result(run.columns, ([cell_text(v) for v in r] for r in run.rows))
            entry["result"] = sealed(f"runs/{index}/result", result)
            entries.append(entry)
        status, reason = outcome
        body: dict[str, Any] = {
            "kind": "answer",
            "at": now(),
            "asker": asker,
            "agent": agent,
            "question": sealed("question", question),
            "release": {"commit": audit.release},
            **({"model": dict(writer)} if writer is not None else {}),
            "outcome": status,
            "data": dict(audit.data),
            "metrics": [{"name": name, "version": version} for name, version in metrics],
            "runs": entries,
        }
        if refused:
            body["refused"] = [dict(call) for call in refused]
        if lists:
            body["lists"] = [
                {"name": name, "at": at, "rows": sealed(f"lists/{index}/rows", rows)}
                for index, (name, at, rows) in enumerate(lists)
            ]
        if text is not None:
            body["answer"] = sealed("answer", text)
        if generated is not None:
            body["generated"] = sealed("generated", dict(generated))
        if aggregate_tables is not None:
            body[minimum_group.NATIVE_READS] = list(aggregate_tables)
        if reason is not None:
            body["reason"] = reason
        written = audit.log.append(body, kept)
    except Exception as error:
        failed = type(error).__name__
    else:
        return written
    raise AuditWriteFailed(
        f"the turn's audit record could not be written ({failed}), so no answer is given"
    )


def run_metric_query(
    connection: duckdb.DuckDBPyConnection, query: VerifiedQuery, limits: Limits | None = None
) -> Citation | Refusal:
    """Run a verified query on a cursor of `connection`; a refusal is returned, not raised."""
    return _run(connection, query, "", load_limits() if limits is None else limits, 0)[0]


def run_as(
    connection: Connection,
    query: VerifiedQuery,
    persona: str,
    limits: Limits,
    spent: int,
    labels: Mapping[str, str],
) -> Attempt:
    """Run one query on `persona`'s connection, whichever engine it is, under the turn's caps."""
    if isinstance(connection, bigquery.BigQueryConnection):
        return _run_on_bigquery(connection, query, persona, limits, spent, labels)
    return _run(connection, query, persona, limits, spent)


def _run_on_bigquery(
    connection: bigquery.BigQueryConnection,
    query: VerifiedQuery,
    persona: str,
    limits: Limits,
    spent: int,
    labels: Mapping[str, str],
) -> Attempt:
    """Run one verified query on BigQuery; it read the bytes billed."""
    result, ran, billed, cap = bigquery.run(connection, query, limits, spent, labels, now)
    if ran is None:
        return result, None, billed, cap
    run = Run(
        ran.text, ran.parameters, persona, ran.job, ran.at, ran.columns, ran.rows, bigquery.ENGINE
    )
    return result, run, billed, cap


def _run(
    connection: duckdb.DuckDBPyConnection,
    query: VerifiedQuery,
    persona: str,
    limits: Limits,
    spent: int,
) -> Attempt:
    """Run one verified query on DuckDB; it read its plan's estimated rows."""
    try:
        text, parameters = bind(query.sql, ENGINE)
    except UnboundValue as error:
        return Refusal(query.id, f"the query's values could not be bound: {error}"), None, 0, None
    read = 0
    cursor = connection.cursor()
    try:
        held = cursor.execute(
            "select table_schema, table_name from information_schema.tables"
            " where table_catalog = system.main.current_database()"
        ).fetchall()
        schemas = sorted({schema for schema, _ in held})
        names = [table for _, table in held]
        if twice := sorted({t for t in names if names.count(t) > 1}):
            refusal = Refusal(query.id, f"tables held in two schemas: {', '.join(twice)}")
            return refusal, None, 0, None
        if not all(SCHEMA.fullmatch(schema) for schema in schemas):
            refusal = Refusal(query.id, f"a schema name the tool does not quote: {schemas}")
            return refusal, None, 0, None
        cursor.execute(f"set search_path = '{','.join(schemas)}'")
        cap = limits.product_passes_per_turn * rows_held(cursor)
        read = estimated_rows(cursor, text, parameters)
        if spent + read > cap:
            reached = CapReached(
                BYTES_CAP,
                f"its plan is estimated to read {read} rows, past the {cap - spent} rows left of"
                f" the turn's {cap}",
            )
            return Refusal(query.id, str(reached)), None, 0, reached
        started = now()
        try:
            columns, rows = run_capped(cursor, text, parameters, limits.seconds_per_query)
        except CapReached as reached:
            return Refusal(query.id, str(reached)), None, read, reached
        (path,) = cursor.execute(
            "select path from duckdb_databases()"
            " where database_name = system.main.current_database()"
        ).fetchone() or (None,)
    except duckdb.Error as error:
        refusal = Refusal(query.id, f"the query failed on the persona's database: {error}")
        return refusal, None, read, None
    finally:
        cursor.close()
    written = None
    if path:
        try:
            written = datetime.fromtimestamp(Path(path).stat().st_mtime, UTC)
        except OSError:
            written = None
    citation = Citation(query.id, query.metric, query.version, query.sql, columns, rows, written)
    job = f"{ENGINE}-{uuid.uuid4().hex}"
    return citation, Run(text, parameters, persona, job, started, columns, rows), read, None


def main(argv: Sequence[str] | None = None) -> int:
    from agent.evals.score import personas_over
    from tests.models.dbt_build import data_beside, git_out

    parser = argparse.ArgumentParser(prog="python -m agent.ask")
    parser.add_argument("persona", choices=[p["id"] for p in load_personas()["personas"]])
    parser.add_argument("question")
    given = parser.parse_args(argv)
    warehouse = Path(os.environ.get("LEDGER_LAB_DUCKDB_PATH", "models/target/ledger_lab.duckdb"))
    queries = load_context()
    known = sorted(query.question for query in queries.values())
    folder = REPO / "logs" / "ask"
    try:
        model = model_from_config(os.environ, queries)
        if isinstance(model, ScriptedModel) and given.question not in known:
            said = "The scripted model knows only these questions, some refused to some personas:"
            raise SystemExit("\n- ".join((said, *known)))
        folder.mkdir(parents=True, exist_ok=True)
        log = FileLog(folder / "audit.log", folder / "kept")
        audit = Audit(log, git_out("rev-parse", "HEAD"), data_beside(warehouse))
        with personas_over(warehouse) as as_persona:
            answer = ask(
                given.persona, given.question, as_persona=as_persona, audit=audit, model=model
            )
    except (ModelNotConfigured, ModelUnavailable, AuditWriteFailed, duckdb.IOException) as why:
        raise SystemExit(str(why)) from None
    print(answer.text)
    for ran in answer.citations:
        print(f"Source: verified query {ran.query}, metric {ran.metric} version {ran.version}")
    for refused in answer.refusals:
        print(f"Refused: {refused.query}: {refused.reason}")
    return 0 if answer.citations and not answer.withheld else 1


if __name__ == "__main__":
    sys.exit(main())
