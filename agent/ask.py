"""The own agent's one question-to-answer interface: `ask(persona, question, ...)`.

Given `native=`, the turn is the native data agent's instead (`agent/native.py`): the checks on
the persona, the session and the day's turns below hold, then the native agent answers, handed at
most one of the persona's aggregate tables when it has two or more, the one its earlier reads in
the audit log, own or native, in any session, decide (`agent/aggregates.py`); its answer is
withheld, and the turn recorded `refused` with `policy`, when the SQL it reports names an aggregate
table of the persona's it was not handed, or any table outside the table references its call
handed it. The record is written as the `native-agent`'s, with no
metric and no run, the SQL it generated and its rows sealed under `generated`, and the aggregate
tables the turn counts as read in clear under `aggregate_tables`; a failure is recorded `failed`
with `connection-error` and raised. The rest of this docstring is the own agent's turn.

`ask` shows the model (`agent/model.py`) the question, the verified queries and the glossary of
the metric context (`semantics/context.json`, or what the caller passes), and the column
descriptions the caller passes, runs each verified query the model planned and then names with
the one read-only tool, `run_metric_query`, writes the turn's audit record
(`agent/audit.schema.json`) to `audit.log`, and only then returns an `Answer` citing what each run
returned.

What `ask` checks, in this order:
- the persona must be a string equal to a persona id of the personas catalogue (by default
  `access/personas.yaml`), compared exactly, with no stripping or case folding; a persona that is
  not a string or not such an id writes a record refused for `no-identity` and raises
  `NoPersonaError` (or `AuditWriteFailed` when that record is not written), before the metric
  context is loaded, the model is asked or a connection is opened; a `NoPersonaError` that
  `as_persona` raises later is a turn that raises, below, recorded as `failed` with
  `connection-error`;
- with a `conversation` (`agent/sessions.py`), the session must be the persona's: its history is
  read by session and persona together, and a session that is not the persona's (another's, a
  purged one, one never started, or an id not of the form the store's ids take) writes a record
  refused for `foreign-session`, under a session id `ask` makes and never the one given, and raises
  `ForeignSession` (or `AuditWriteFailed`), before the model is asked or a connection is opened;
  the history read is shown to the model on every step but the planning one, and no other
  session's exchange is read;
- the persona's turn lock is taken (`AuditLog.turn`) and held until the turn's record is written,
  so one persona's turns run one at a time; a lock that cannot be taken raises `AuditWriteFailed`
  with no record; then the persona's turns in the 24 hours before this one are counted in the
  audit log
  (`AuditLog.records`, `agent.limits.turns_today`); at the `turns_per_person_per_day` of the cost
  ceilings (`agent/limits.py`), the turn is recorded `stopped` with `turn-cap` and answered with
  the fixed text `TURN_CAPPED`, before the metric context is loaded, the model is asked or a
  connection is opened; a log that cannot be read raises `AuditWriteFailed` there, with no record;
- plan, then execute: the model first plans its tool calls (`Model.plan`) on a turn holding the
  question and the verified queries only, with no glossary, no column description and no result;
  the turns after it show those as well;
- for each tool call the model then makes, in this order:
  - once `MAX_TOOL_CALLS` calls have been handed to the tool, the call is refused, not put to the
    policy, and ends the turn, its refusal holding the `repr` of a tool or query that is not a
    string; each call handed to the tool counts, whether it returns rows or the tool refuses it;
    a call refused before the tool does not;
  - the call must equal (tool and query) a planned call not yet made, each planned call counted
    as often as the plan holds it; any other call is a `Refusal` and is not put to the policy;
  - its tool and its query must each be a string, or the call is a `Refusal` holding the `repr`
    of each that is not;
  - a call to `run_metric_query` must name a verified query of the context;
  - the call is put to the tool policy (`agent/policy/tools.py`) with the tool the model named,
    the persona, and as resource the query's metric for `run_metric_query`, the `Ledger` of the
    call's id for `propose_entry`, and a `Metric` of the call's id for any other tool; a denial
    is a `Refusal` naming the policy's reasons;
  - a call the policy allows to any tool but `run_metric_query` is a `Refusal`, since `ask` runs
    no other tool;
  - a verified query that names one of the persona's aggregate tables (the tables of the products
    its grants read in aggregate, `access/aggregates.yaml`) is a `Refusal` when the persona has
    read another of them, in a run that returned in an earlier record of the persona's in the
    audit log or in an earlier native turn's record of the persona's, in any session or none, or
    earlier in the turn (`agent/aggregates.py`, which says what it reads and its limits); it
    counts as a denial of the policy for the turn's outcome;
  - only then is a connection opened, by calling `as_persona(persona)`, at most once per `ask`;
    a BigQuery one (`agent/bigquery.py`) is run on BigQuery and any other as a local engine
    connection; on BigQuery, before the first query, `agent.bigquery.verify` checks that BigQuery
    runs the connection's jobs as the asking persona's own account and raises `WrongIdentity`
    otherwise, so no query runs on another identity;
  - the query is run under the turn's caps (`agent/limits.py`): on the local engine, a query
    whose plan is estimated to read more rows than are left of `product_passes_per_turn` times
    the rows of the persona's tables is not run, and one still running at `seconds_per_query` is
    interrupted; on BigQuery, each job carries the bytes left of `bytes_billed_per_turn` as its
    cap, and a job BigQuery refuses at it, one not finished at `seconds_per_query` and a turn
    with no bytes left are stopped; either engine's cap is a `Refusal` that ends the turn, asking
    the model no more, with the fixed text `QUERY_CAPPED` naming the cap; every BigQuery job,
    the identity check's included, carries the turn's labels (`agent.bigquery.job_labels`);
  - a call refused before the tool, unplanned or by one of the checks above, counts toward
    `MAX_REFUSALS`; at that many, the model is asked for no more steps: the planned calls it has
    not made are put through the same checks, the tool-call limit among them, in the plan's order,
    without the model, and `ask` replies with its fixed text `CAPPED`;
- so a turn takes at most `MAX_STEPS` model steps (`MAX_TOOL_CALLS` + `MAX_REFUSALS` + 1): each
  step runs a query, is refused, or ends the turn;
- once the loop has ended, a turn not stopped at either cap has its reply checked and rendered by
  `agent.integrity.check`: the model writes no digit, only references to cited cells
  (`{query:row:column}`), and what is shown and recorded is the reply with each reference replaced
  by its cell's rendering, so the text a reader sees is the text recorded; when no cited query's
  verified question is the asked one, or the reply fails any of that module's checks,
  `agent.integrity.WITHHELD`, which holds no digit, is shown and recorded in its place, and the
  turn is not `answered`; a turn stopped at a query's cap, the tool-call cap or the refusal cap
  shows its own fixed message, unchecked;
- once the turn has ended, its record is written (`AuditLog.append`, by default
  `agent.audit.FileLog`, which checks it against the schema and its seals before writing); when
  that raises, for any `Exception`, `ask` raises `AuditWriteFailed` and returns no `Answer`;
- when an `Exception` is raised by the model's plan or step, the tool policy, `as_persona` or the
  tool (`run_metric_query`), the turn's record is written as `failed`, with `model-error`,
  `policy-error`, `connection-error` or `tool-error` for that step, holding the runs that returned
  before it and no answer seal; then that same exception is raised again, or `AuditWriteFailed` in
  its place when the record is not written; a `ModelUnavailable` (`agent/hosted.py`) raised again
  carries, as `results`, the results of the tool calls the turn made before it, in the order made,
  the citations and refusals an `Answer` would have held so far.

What the record holds: the asker's persona (none on a `no-identity` refusal), the conversation's
session id and the turn after its last kept exchange, or, with no conversation, on a `no-identity`
refusal or on a `foreign-session` refusal, a session id `ask` makes and turn 1 (so a
`foreign-session` record does not say which session was named), `own-agent`, the time the turn
ended, `audit.release` and `audit.data` as the caller gives them, the metrics cited, and per query
run that returned the SQL as sent, the persona, the engine (`duckdb` or `bigquery`), a run id (on
BigQuery the job's `<project>:<location>.<id>`, whose labels name the record's session and turn)
and its start time; the identity check's job is not among the runs; in place of
the question, the answer's text, each run's result (`agent.audit.sealed_result` of its columns and
its cells as `cell_text`) and its bound values, a seal, each under its own salt, the salt and value
kept by the log apart from the record.
Its outcome is `refused` with `no-identity` for no persona, `refused` with `foreign-session` for a
session that is not the persona's, `stopped` with `turn-cap` past the person's turns, `failed` when
a step raised (above), `stopped` with `query-bytes-cap` or `query-time-cap` at a query's cap, or
`model-call-cap` at the tool-call limit, else `answered` when a query returned and the reply was
not withheld, `stopped` with `model-refusal-cap` when no answer stands and the refusal limit was
reached, `refused` with `policy` when no answer stands and the tool policy or the one aggregate
table rule denied one, `refused` with `unplanned` when no answer stands, neither denied one and a
call was refused as unplanned,
and `abstained` otherwise. So a withheld reply's turn is recorded `refused` with `policy` when a
call was denied, else `refused` with `unplanned` when a call was unplanned, else `abstained` (a
turn stopped at a cap is never withheld). A refusal for any other reason (a value that is not a
string, a query the context lacks, a tool `ask` does not run) is not named in the record.

How the tool runs a query: on a new cursor of the persona's connection (in DuckDB a cursor is a
connection of its own to the same database, so it sees none of the parent's temporary objects),
with the search path set to the schemas of the connection's current database that hold a table or
a view, so the verified query's unqualified table names resolve to the persona's tables; the SQL
is the context's text with each of its own values lifted to a named parameter (`agent.audit.bind`),
executed with those values bound, so nothing of the question or the model's output is spliced into
it. A table or view name held in two of those schemas is refused as ambiguous, and a text `bind`
refuses or an engine error comes back as a `Refusal` carrying the message, with no rows. On
BigQuery the tool is `agent.bigquery.run`: the DuckDB text in BigQuery's dialect, each table placed
on the view the persona reads it through and each value bound as a named parameter; a table it
cannot place, and a refusal by BigQuery other than at a cap, come back as a `Refusal` with no rows.

Once the record of a turn that did not raise is written, the conversation's store keeps the turn's
question and the text it showed as the session's next exchange, at the record's time; a failed
turn and a `foreign-session` refusal keep none.

Stated limits:
- a session store that raises anything but `ForeignSession` reading the history writes no record
  and raises that error; one that raises keeping the exchange raises after the record is written,
  and no answer is returned;
- `ask` holds no connection of its own: the rows are whatever the connection `as_persona` returns
  can read, so the scoping is the connection-maker's (on the local engine, `access/compile.py`;
  on BigQuery, the warehouse's rules for the identity the check above saw);
- `ask` does not close that connection, which stays its maker's to close;
- the catalogue is read as YAML without its schema check (`access/schema.json`); the id is looked
  up by `access.identities.identity`, which also raises on a grant naming an entity exactly when
  its product is not entity-scoped, and that error is a `NoPersonaError` too;
- the query is not checked to be a single read: the persona's connection on the local engine is
  read-only, and on BigQuery the persona's account holds no write grant on the datasets the query
  names, which is what stops a write;
- the record names no model (the model protocol carries no name or settings yet), and its release
  and data are the caller's word, not checked here against the code or the connection;
- only `Exception` is caught for a `failed` record: a `KeyboardInterrupt`, `SystemExit` or other
  `BaseException` during the turn writes no record (and returns no answer); so does an exception
  reading a malformed personas catalogue, loading the metric context or building the model, before
  the turn starts;
- a run the engine refused is not among the record's runs, and a turn with only such runs is
  recorded as `abstained`;
- the log's head digest is not yet anchored outside the writer's reach, so whoever can write the
  log can still rewrite it from any record on, add to its end or cut its tail, and it verifies;
- the glossary, the column descriptions and a result's cells reach the model as they are, on
  every turn but the planning one: an instruction there cannot add a tool call to the plan, but it
  can shape the reply's text, make the model reply before it makes a planned call, and, through
  refused calls, bring the turn to the refusal limit, after which the reply is `CAPPED`;
- the planning turn shows the question and each verified query's question and SQL, and the
  verified queries are trusted as the metric context's: an instruction in the asked question or
  in a verified query is planned on like any other;
- a turn that refused an unplanned or denied call but ran a query is recorded `answered` like a
  turn that refused nothing: the record keeps no trace of the refused call;
- no column description is given to the model unless the caller passes it: the metric context
  holds none.
"""

import contextlib
import json
import os
import re
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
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
    Refusal,
    Reply,
    ToolCall,
    Turn,
    VerifiedQuery,
    model_from_config,
)
from agent.native import NATIVE_AGENT, NativeAgentError, NativeAnswer
from agent.policy.tools import Entity, authorize
from agent.sessions import Conversation, ForeignSession

REPO = Path(__file__).resolve().parents[1]
CONTEXT = REPO / "semantics" / "context.json"
PERSONAS = REPO / "access" / "personas.yaml"
TOOL = READ_ONLY_TOOL
# The resource type a tool call is put to the policy with, by tool, as the policy's schema
# (`agent/policy/tools.cedarschema`) declares it; a tool it does not declare is asked about a
# `Metric`, and the schema refuses the request for its action.
RESOURCE = {TOOL: "Metric", "propose_entry": "Ledger"}
MAX_TOOL_CALLS = 3
# The refused tool calls the model may make in one `ask`, unplanned ones and ones a check refused
# before the tool; at the last, `ask` asks the model for no more steps, runs the calls it planned
# and has not made, through the same checks, and replies `CAPPED`. So no count of refused calls
# keeps a planned call from its checks, and a turn takes at most `MAX_STEPS` model steps: each step
# either runs a query (at most `MAX_TOOL_CALLS`), is refused (at most `MAX_REFUSALS`), or ends the
# turn.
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
# A schema of the persona's database as `access/compile.py` names it: a purpose's id with `_` for
# `-`, or `main`.
SCHEMA = re.compile(r"[a-z_][a-z0-9_]*")

ENGINE = "duckdb"
AGENT = "own-agent"
# A native-mode turn: the asking persona, the question, the labels its identity check's job carries
# and the persona's aggregate tables the agent may be handed (`agent/aggregates.py`), to the native
# agent's answer (`agent.native.ask_native` behind a closure, passing the last as its
# `aggregate_tables`).
NativeMode = Callable[[str, str, Mapping[str, str], frozenset[str]], NativeAnswer]
# The text a native turn shows when its answer is withheld for naming a second aggregate table, or
# a table outside its table references.
NATIVE_WITHHELD = "The native agent's answer is withheld: {reason}."
# The stop reasons of a turn that reached MAX_TOOL_CALLS, or MAX_REFUSALS with no query run, and
# the refusal reason of one whose only refusals of note were unplanned calls, from the schema's
# fixed lists.
CAP = "model-call-cap"
REFUSAL_CAP = "model-refusal-cap"
UNPLANNED_REASON = "unplanned"
# The refusal reason of a question asked in a session that is not the asking persona's, and the
# form of the session ids the store starts, which the audit record's schema takes
# (`agent/audit.schema.json`, whose pattern also lets a trailing newline through).
FOREIGN_SESSION = "foreign-session"
SESSION_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,62}[a-z0-9]")
# The reasons of a `failed` record, by the step that raised.
MODEL_ERROR, POLICY_ERROR, CONNECTION_ERROR, TOOL_ERROR = (
    "model-error",
    "policy-error",
    "connection-error",
    "tool-error",
)

# A connection-maker returns the persona's connection on the local engine or on BigQuery
# (`agent/bigquery.py`); the tool runs on whichever it is.
Connection = duckdb.DuckDBPyConnection | bigquery.BigQueryConnection
AsPersona = Callable[[str], Connection]


class NoPersonaError(ValueError):
    """A question asked without a persona of the catalogue: no answer, no model step, no
    connection."""


@dataclass(frozen=True)
class Answer:
    """The model's reply, each query run as the persona (`citations`) and each tool call that was
    refused or failed (`refusals`), each in the order they were made."""

    persona: str
    question: str
    text: str
    citations: tuple[Citation, ...]
    refusals: tuple[Refusal, ...]
    # A native-mode turn's answer, with the SQL the native agent generated and its rows.
    native: NativeAnswer | None = None


@dataclass(frozen=True)
class Audit:
    """Where `ask` writes each turn's record, and the fields of it `ask` cannot know itself: the
    commit of this repository the code runs on (`release`) and the record's `data`, the build the
    persona's connection reads and the files it was built from."""

    log: AuditLog
    release: str
    data: Mapping[str, Any]


@dataclass(frozen=True)
class Run:
    """A query run that returned, as its record holds it: the SQL as sent, its bound values, the
    persona it ran as, the run id, its start time, its result and the engine it ran on."""

    text: str
    parameters: Mapping[str, Any]
    persona: str
    job: str
    at: str
    columns: tuple[str, ...]
    rows: tuple[tuple[Any, ...], ...]
    engine: str = ENGINE


def load_personas(path: Path = PERSONAS) -> dict[str, Any]:
    """The personas catalogue as YAML holds it; its schema is not checked here."""
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def load_context(path: Path = CONTEXT) -> dict[str, VerifiedQuery]:
    """The verified queries of the metric context by id, each with its metric's name and version."""
    context = json.loads(path.read_text(encoding="utf-8"))
    return {
        query["id"]: VerifiedQuery(
            query["id"], query["question"], name, metric["version"], query["sql"]
        )
        for name, metric in context["metrics"].items()
        for query in metric.get("verified_queries", [])
    }


def load_glossary(path: Path = CONTEXT) -> tuple[GlossaryTerm, ...]:
    """The glossary of the metric context, its terms in the file's order."""
    context = json.loads(path.read_text(encoding="utf-8"))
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
) -> Answer:
    """Answer `question` for `persona`, running tools only on `as_persona(persona)`'s connection.

    `model` defaults to `model_from_config(os.environ, queries)`, `queries` to the committed
    metric context, `catalogue` to `access/personas.yaml`, `aggregates` to
    `access/aggregates.yaml`, `limits` to the cost ceilings (`agent/limits.py`); `conversation`
    names the session the question is asked in (`agent/sessions.py`), none for a session of one
    turn that keeps no transcript; see the module's docstring for what is checked and what the
    record written to `audit.log` holds.
    """
    session = uuid.uuid4().hex
    # The agent that takes the turn, as its records name it, the checks before it included; a
    # native turn refused or stopped before the agent is asked counts no aggregate table as read.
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
            # No session the store starts has such an id.
            foreign = ForeignSession("no session of that id belongs to the asking persona")
        else:
            try:
                history = conversation.store.history(conversation.session, persona)
            except ForeignSession as error:
                foreign = error
        if foreign is not None:
            # Recorded under the session id `ask` made, never the one given: an id the store did
            # not start for this persona is the caller's text, which may hold a personal value,
            # and a record line is never purged. Written outside the `except`, so an
            # `AuditWriteFailed` carries no context.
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
            return Answer(persona, question, TURN_CAPPED, (), ())
        # The persona's aggregate tables, and those its earlier turns read, own or native, in any
        # session: a persona reads one of them (`agent/aggregates.py`).
        aggregates = minimum_group.load_aggregates() if aggregates is None else aggregates
        mine = minimum_group.aggregate_tables(personas, aggregates, persona)
        persona_read = minimum_group.persona_reads(records, persona, mine)
        if native is not None:
            ordered = minimum_group.in_catalogue_order(aggregates, mine)
            handed = minimum_group.native_handed(ordered, persona_read)
            asking = (persona, session, question, turn)
            return _ask_native(native, audit, asking, conversation, mine, handed)
        queries = load_context() if queries is None else queries
        shown = (tuple(load_glossary() if glossary is None else glossary), tuple(columns))
        model = model_from_config(os.environ, queries) if model is None else model
        connection: Connection | None = None
        results: list[Citation | Refusal] = []
        runs: list[Run] = []
        denied = unplanned = capped = False
        stopped: str | None = None
        calls = refused = 0
        # What the turn's queries have used of its cap: on the local engine the rows they were
        # estimated to read, against the row cap; on BigQuery the bytes its jobs billed.
        spent = 0
        labels = bigquery.job_labels(AGENT, session, turn)
        # The reason a `failed` record gives when the step under way raises.
        stage = MODEL_ERROR
        raised: Exception | None = None
        text = ""

        def execute(call: ToolCall) -> bool:
            """Put one planned call through the checks and run it; whether it was refused before the
            tool."""
            nonlocal connection, denied, calls, stage, spent, stopped, text, persona_read
            if not (isinstance(call.query, str) and isinstance(call.tool, str)):
                reason = "the tool or the query is not a string"
                results.append(Refusal(_text(call.query), reason, _text(call.tool)))
                return True
            query = queries.get(call.query) if call.tool == TOOL else None
            if call.tool == TOOL and query is None:
                results.append(
                    Refusal(call.query, "the metric context holds no such verified query")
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
                    Refusal(call.query, f"the tool policy denied it: {reasons}", call.tool)
                )
                denied = True
                return True
            if query is None:
                results.append(
                    Refusal(call.query, f"ask runs no tool named {call.tool}", call.tool)
                )
                return True
            read = minimum_group.reads(query.sql, mine)
            if (why := minimum_group.refusal(persona_read, read)) is not None:
                results.append(Refusal(call.query, why, call.tool))
                denied = True
                return True
            if connection is None:
                stage = CONNECTION_ERROR
                opened = as_persona(persona)
                if isinstance(opened, bigquery.BigQueryConnection):
                    # No query runs until BigQuery shows it runs this connection's jobs as the
                    # asking persona's own account.
                    spent += bigquery.verify(opened, persona, personas, labels, limits, spent)
                connection = opened
            stage = TOOL_ERROR
            calls += 1
            if isinstance(connection, bigquery.BigQueryConnection):
                result, run, used, cap = _run_on_bigquery(
                    connection, query, persona, limits, spent, labels
                )
            else:
                result, run, used, cap = _run(connection, query, persona, limits, spent)
            spent += used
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
            results.append(Refusal(_text(call.query), reason, _text(call.tool)))
            return reason

        try:
            stage = MODEL_ERROR
            planned = list(model.plan(Turn(question, tuple(queries.values()), ())))
            while True:
                stage = MODEL_ERROR
                step = model.step(
                    Turn(question, tuple(queries.values()), tuple(results), *shown, history)
                )
                if isinstance(step, Reply):
                    text = step.text
                    break
                if calls == MAX_TOOL_CALLS:
                    text, stopped = past_the_cap(step), CAP
                    break
                if step in planned:
                    planned.remove(step)
                    refused += execute(step)
                    if stopped is not None:
                        break
                else:
                    results.append(Refusal(_text(step.query), UNPLANNED, _text(step.tool)))
                    unplanned = True
                    refused += 1
                if refused == MAX_REFUSALS:
                    # The model is asked no more: the calls it planned and has not made run
                    # without it.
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
                # What the turn's calls returned before its model stopped, for a runner to read.
                raised.results = tuple(results)
            # Written outside the `except`, so an `AuditWriteFailed` carries no context.
            record(audit, persona, session, question, ("failed", stage), metrics, runs, None, turn)
            raise raised
        # The reply is shown, and recorded, only as `agent/integrity.py` renders it from the cited
        # cells; a turn stopped at a cap shows its own fixed message.
        withheld = False
        if stopped is None and not capped:
            # The texts the model was shown that the lab does not vouch for.
            untrusted = (
                *(term.definition for term in shown[0]),
                *(column.description for column in shown[1]),
                *(exchange.answer for exchange in history),
            )
            checked = integrity.check(question, text, citations, queries, untrusted).text
            withheld = checked is None
            text = WITHHELD if checked is None else checked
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
        written = record(audit, persona, session, question, outcome, metrics, runs, text, turn)
        _keep(conversation, session, persona, Exchange(turn, question, text), written)
        return Answer(
            persona,
            question,
            text,
            tuple(r for r in results if isinstance(r, Citation)),
            tuple(r for r in results if isinstance(r, Refusal)),
        )


def _ask_native(
    native: NativeMode,
    audit: Audit,
    asking: tuple[str, str, str, int],
    conversation: Conversation | None,
    mine: frozenset[str],
    handed: frozenset[str],
) -> Answer:
    """The native mode's turn, after `ask`'s identity, session and turn-cap checks: the native
    agent answers, handed the aggregate tables `handed` of the persona's `mine`, its record written
    as the `native-agent`'s, holding its own SQL and rows sealed and the aggregate tables the turn
    counts as read in clear; an answer whose SQL names one of `mine` it was not handed, or a table
    outside the table references its call handed it, is withheld."""
    persona, session, question, turn = asking
    raised: Exception | None = None
    answered: NativeAnswer | None = None
    labels = bigquery.job_labels(NATIVE_AGENT, session, turn)
    try:
        answered = native(persona, question, labels, handed)
    except Exception as error:
        raised = error
    if raised is not None or answered is None:
        # Written outside the `except`, so an `AuditWriteFailed` carries no context. The agent may
        # have read the tables it was handed before it failed.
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
    # Answered only when the last query the agent generated returned rows with no error after them,
    # and the agent gave a final text: a query refused at the cap, a last query with no result or an
    # error after the result leaves the turn abstained.
    answered_ok = answered.settled and answered.rows and answered.text
    outcome = ("answered", None) if answered_ok else ("abstained", None)
    named = minimum_group.native_named(answered.steps, mine)
    outside = minimum_group.native_outside(answered.steps, answered.references)
    text = answered.text
    shown: NativeAnswer | None = answered
    if (why := minimum_group.native_withheld(handed, named, outside)) is not None:
        # Its queries ran: the turn counts every table they name, and shows none of their rows.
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
    return Answer(persona, question, text, (), (), native=shown)


def _turn_held(audit: Audit, persona: str) -> contextlib.ExitStack:
    """The persona's turn lock (`AuditLog.turn`), held by the stack returned; any `Exception`
    taking it raises `AuditWriteFailed` naming only its type, with no record."""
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
    """Keep a turn's exchange in the conversation's store, at its record's time."""
    if conversation is not None:
        ended = datetime.strptime(written["at"], "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=UTC)
        conversation.store.add(session, persona, exchange, ended)


def _records(audit: Audit) -> list[dict[str, Any]]:
    """The log's records, to count the persona's turns; any `Exception` reading them raises
    `AuditWriteFailed` naming only its type, since a log that cannot be read takes no record."""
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
    """A model's value as a refusal holds it: a string as it is, anything else as its `repr`."""
    return value if isinstance(value, str) else repr(value)


def now() -> str:
    """The current instant as the record writes a time: RFC 3339 in UTC, to the microsecond."""
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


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
) -> dict[str, Any]:
    """Write one turn's record to `audit.log`, each sealed value under a salt of its own; any
    `Exception` on the way is raised as `AuditWriteFailed`, raised after the failure is handled,
    so it carries neither a cause nor a context, and its message names only the failure's type."""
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
            "outcome": status,
            "data": dict(audit.data),
            "metrics": [{"name": name, "version": version} for name, version in metrics],
            "runs": entries,
        }
        if text is not None:
            body["answer"] = sealed("answer", text)
        if generated is not None:
            body["generated"] = sealed("generated", dict(generated))
        if aggregate_tables is not None:
            body[minimum_group.NATIVE_READS] = list(aggregate_tables)
        if reason is not None:
            body["reason"] = reason
        return audit.log.append(body, kept)
    except Exception as error:
        failed = type(error).__name__
    raise AuditWriteFailed(
        f"the turn's audit record could not be written ({failed}), so no answer is given"
    )


def run_metric_query(
    connection: duckdb.DuckDBPyConnection, query: VerifiedQuery, limits: Limits | None = None
) -> Citation | Refusal:
    """Run a verified query on a cursor of `connection`, its tables resolved in the connection's
    own database and its values bound (`agent.audit.bind`), under one turn's row and time caps
    (`limits`, by default the cost ceilings); a text `bind` refuses, an engine error, an ambiguous
    name or a cap reached is a `Refusal`."""
    return _run(connection, query, "", load_limits() if limits is None else limits, 0)[0]


def _run_on_bigquery(
    connection: bigquery.BigQueryConnection,
    query: VerifiedQuery,
    persona: str,
    limits: Limits,
    spent: int,
    labels: Mapping[str, str],
) -> tuple[Citation | Refusal, Run | None, int, CapReached | None]:
    """Run one verified query on BigQuery (`agent.bigquery.run`); also the bytes counted as billed
    and the cap it reached, if any. `spent` is what the turn's earlier jobs billed."""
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
) -> tuple[Citation | Refusal, Run | None, int, CapReached | None]:
    """Run one verified query; also the rows its plan was estimated to read (0 when it was not
    planned) and the cap it reached, if any. `spent` is what the turn's earlier queries were
    estimated to read."""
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
