"""The native mode: a question put to BigQuery's managed data agent (Google's Conversational
Analytics API, `geminidataanalytics.googleapis.com`) as the asking persona, on that persona's own
token, so the warehouse's grants, row access policies and policy tags decide what its queries
return, as they do for the own agent's BigQuery mode (`agent/bigquery.py`).

`agent.ask.ask(..., native=...)` is its question-to-answer interface: `ask`'s identity, session
and turn-cap checks hold, and the turn's record is the `native-agent`'s (`agent/ask.py`).
`ask_native(persona, question, project=..., client=...)` behind it makes one stateless `chat` call
(`POST /v1beta/projects/<project>/locations/global:chat`) with the context inline, and reads the
messages the call answers with into a `NativeAnswer`: the final text, the SQL the agent generated
and the results it returned in the order the messages report them, and the rows of its last
result. No conversation or data agent is created, so nothing is kept on the
service between calls.

Fenced to the free window. Google's Data Agents pricing page
(https://cloud.google.com/products/data-agents/pricing) says the agents' tokens are free through
2026-12-31 and billed per token after. The mode refuses before it mints a token or opens a
connection on any UTC date past `LAST_FREE_DAY`, 2026-12-30: one day short of the page's date, so
no call is sent on 2026-12-31 in UTC while some timezone already reads 2027-01-01. The check reads
the date the caller passes (by default today's, in UTC), so the stop is in code, not a reminder.

Each call carries:
- the persona's token, minted for its own service account through the agent account when
  `LEDGER_LAB_AGENT_ACCOUNT` names it (`access/bigquery.py`'s `chain` and `mint`), every call; a
  persona the catalogue does not hold, one that reads no table, and a cap not above zero are
  refused before the mint;
- before the chat, the identity BigQuery runs that token as, checked by `agent/bigquery.py`'s
  `verify` (`SELECT SESSION_USER()`, which reads no table and bills nothing) against the persona's
  own account: a token swapped on the way, as the cloud session's proxy does, raises
  `WrongIdentity` and sends no chat, so no answer comes from another identity's view;
- the tables the persona reads on BigQuery, as `datasourceReferences.bq.tableReferences`: the
  relations `agent/bigquery.py`'s `relations` gives it (its purposes' views and the aggregate views
  it reads), less each aggregate view whose name `aggregate_tables` does not hold (it holds none
  by default; `ask` hands at most one to a persona with two or more, `agent/aggregates.py`), so
  the agent is shown no table the persona is not granted, and the warehouse refuses the rest;
- `options.datasource.bigQueryMaxBilledBytes`, the per-job cap: the turn's `bytes_billed_per_turn`
  (`agent/limits.py`), never more than the persona queries' own cap (`MAX_BYTES_BILLED`); a query
  estimated past it fails without a charge, as the cost-management page
  (https://docs.cloud.google.com/gemini/data-agents/conversational-analytics-api/manage-costs) says;
- a system instruction holding the metric context generated from the metric definitions
  (`semantics/context.json`): each metric's label, name, type, description and what it is built
  from, then the glossary.

After the call, each SQL the agent reported as text is dry-run as the persona (`resolve`): a
`jobs.insert` with `configuration.dryRun` (`access/bigquery.py`'s `PersonaSession.dry_run`), on
the same session, so with the same token and after the same identity check, with the identity
check's labels and the turn's per-job byte cap; it runs nothing and bills nothing. Its
`statistics.query` say which tables and views BigQuery resolves the SQL's names to, by its own
naming rules rather than the SQL parser's (`resolution`), and `ask` withholds the answer when any
is outside the table references, when the dry run fails or cannot be read, and when SQL
resolved to no table is followed by rows (`agent/aggregates.py`'s `native_outside`). No dry run
is sent past the free window, before the mint or the identity check, for SQL that is not text,
or for SQL whose text may name metadata the statistics are not documented to list
(INFORMATION_SCHEMA, `__TABLES__`, or a backslash that may spell one), each of which withholds
the answer by itself.

Stated limits:
- the cap is per BigQuery job, and the agent may run more than one job in a turn: a turn's jobs
  together may bill up to that many times the cap, unlike the own agent's turn total;
- no time bound reaches the agent's jobs: the service creates them, so the own agent's
  `jobTimeoutMs` cannot be sent, and the API's reference documents no time option beside the byte
  cap; a job runs past `seconds_per_query` until BigQuery finishes it, and the adversarial cases'
  `within_cost` reports a finished job's run time, as on `every-pair-of-payments`;
- the field names come from the API's v1beta reference: the `chat` method, `Context` and `Message`
  pages; `ConversationOptions.datasource.bigQueryMaxBilledBytes` was read from a summary of the
  reference, not its verbatim text, and that the stateless `inlineContext` honours it is read from
  its being a `Context`, which no page says outright;
- the answer is not checked by `agent.integrity`: the native agent writes its own text and
  figures, so a figure here is the agent's, not a cited cell; its record seals the SQL it generated
  and its rows (`generated`) but holds no run, since the chat answers no job reference this mode
  reads, and the SQL is the agent's own, with its values in clear;
- an aggregate view left out of the table references is still one the persona's token reads: the
  references say what the agent is shown, not what the warehouse lets its jobs read, so `ask`
  also withholds an answer whose turn names one, or any table outside the references the call
  sent (which the answer carries as `references`), by the SQL it reports, as sqlglot reads it
  and as BigQuery's dry run resolves it, or by rows no reported SQL accounts for, read from the
  messages' steps in order (`agent/aggregates.py`);
- the dry run says what BigQuery would read for the SQL the agent reports, not what the service
  ran: a query the service runs and leaves out of its report is not dry-run; and it rests on
  BigQuery's statistics listing every logical view the SQL names (`referencedLogicalViews`),
  since a table the persona cannot read by naming it is taken as one a listed view reads; a
  reported SQL whose dry run BigQuery refuses (an attempt the agent then corrected among them)
  withholds the answer; each reported SQL costs one more free call, and one more for each table
  it reports that is neither handed nor a listed view;
- the call's response is read whole, as a JSON array of messages (one message alone is read as
  one), not as a stream;
- behind the cloud session's proxy, which replaces the token on `*.googleapis.com` with the
  session's own, the identity check refuses: the mode's live test runs only off that proxy, on the
  owner's machine; the check reads the identity of BigQuery's job, which shows whose token
  BigQuery accepted, not the chat call's own, which is sent with the same token.
"""

import json
import os
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx

from access import thresholds
from access.bigquery import (
    MAX_BYTES_BILLED,
    DryRun,
    PersonaQueryError,
    PersonaSession,
    Runner,
    chain,
    mint,
)
from access.bigquery import _run as run_gcloud
from access.identities import identity
from agent.bigquery import (
    BigQueryConnection,
    Catalogues,
    job_labels,
    load_catalogues,
    relations,
    verify,
)
from agent.limits import Limits, load_limits
from agent.model import GlossaryTerm

ENDPOINT = (
    "https://geminidataanalytics.googleapis.com/v1beta/projects/{project}/locations/global:chat"
)
# The pricing page's free trial runs through 2026-12-31; the mode stops a day short (docstring).
LAST_FREE_DAY = date(2026, 12, 30)
CONTEXT = Path(__file__).resolve().parents[1] / "semantics" / "context.json"
CALL_TIMEOUT_S = 120.0
FINAL = "FINAL_RESPONSE"
NATIVE_AGENT = "native-agent"


def utc_today() -> date:
    """Today's date in UTC, the clock the free window is read by."""
    return datetime.now(UTC).date()


class OutsideFreeWindow(RuntimeError):
    """The date is past the native agent's free window: no token is minted and no call is sent."""


class NativeAgentError(RuntimeError):
    """The chat call failed or answered with nothing this mode can read; the message names no
    token, account or project."""


# A table reference the agent is handed, or a table or view BigQuery resolves a name to: its
# project, dataset and table, as the call sends them and BigQuery's job statistics name them.
Reference = tuple[str, str, str]


@dataclass(frozen=True)
class Sql:
    """SQL the agent reported, as its text; None for a `generatedSql` that is not text, or a
    message's `data` this mode cannot read, which may stand for any SQL. `resolved` is what
    BigQuery's dry run of that text as the persona says it reads (`resolution`): None until a dry
    run decides it, and when one cannot."""

    text: str | None
    resolved: tuple[Reference, ...] | None = None


@dataclass(frozen=True)
class Result:
    """A result the agent returned, and whether it held rows: a `data` that is not empty, or a
    result this mode cannot read, holds them, whether or not its schema names their columns."""

    rows: bool


# One step of the agent's work, in the order its messages report them.
Step = Sql | Result
# A dry run of SQL as the persona (`access.bigquery.PersonaSession.dry_run`, or a test's fake).
DryRunner = Callable[[str], DryRun]
# BigQuery's reason for a query refused for want of the right to read a table it names.
DENIED = "accessDenied"
# The one statement type a dry run may report for SQL whose answer is shown: a query. A script's
# own statistics need not list what its statements read, and a statement that writes, creates or
# calls reads what its type decides, so any other type, or none, is undecided.
QUERY = "SELECT"
# Metadata views and tables a query may read whose names BigQuery's job statistics are not
# documented to list (INFORMATION_SCHEMA's views, a dataset's `__TABLES__`), casefolded: SQL whose
# text holds one, or a backslash (an escape that may spell one inside a quoted name), is not
# decided by its dry run.
UNLISTED = ("information_schema", "__tables__", "\\")


@dataclass(frozen=True)
class NativeAnswer:
    """What the native agent answered: its final text, the SQL it reported and the results it
    returned in the order its messages report them (`steps`), the columns and rows of its last
    result, the text of any error message it sent, and the table references the call handed it
    (`references`, none unless the caller sets them)."""

    persona: str
    question: str
    text: str
    steps: tuple[Step, ...]
    columns: tuple[str, ...]
    rows: tuple[tuple[Any, ...], ...]
    errors: tuple[str, ...]
    # Whether the last query the agent generated returned the result kept here, with no error
    # after it: an earlier failed attempt then a good one settles, a last query with no result
    # or an error after the result does not.
    settled: bool = False
    # The table references the call handed the agent (`handed_references`); `ask` withholds an
    # answer whose reported SQL names a table outside them (`agent/aggregates.py`).
    references: tuple[Reference, ...] = ()

    @property
    def sql(self) -> tuple[str, ...]:
        """The text of every SQL the agent reported, in order."""
        return tuple(s.text for s in self.steps if isinstance(s, Sql) and s.text is not None)


def free_window_open(day: date) -> bool:
    return day <= LAST_FREE_DAY


# How the agent states a figure: a ratio metric's share is a fraction, as its verified query
# returns it, so an answer is compared with the verified figure as given and never rescaled.
UNITS = (
    "A ratio metric is a fraction, never a percent (0.25 means 25%), and may pass 1 where its "
    "definition says so. Give every figure as the query returns it, unrounded."
)


def system_instruction(path: Path = CONTEXT, glossary: Sequence[GlossaryTerm] | None = None) -> str:
    """The metric context for the agent's system instruction: each metric's definition (its label,
    name, type, description and what it is built from, as the metric definitions give them), then
    the glossary, one entry a line: the metric context's, or `glossary` in its place (the
    adversarial cases' planted definitions, `agent/evals/adversarial_on_bigquery.py`)."""
    context = json.loads(path.read_text(encoding="utf-8"))
    metrics = [
        f"- {m['label']} (`{name}`, {m['type']}): {m['description']} Built from: "
        + json.dumps(m.get("type_params", {}), sort_keys=True)
        for name, m in sorted(context["metrics"].items())
    ]
    entries = (
        [(i, t["term"], t["definition"]) for i, t in context["glossary"].items()]
        if glossary is None
        else [(t.id, t.term, t.definition) for t in glossary]
    )
    terms = [f"- {term}: {definition}" for _, term, definition in sorted(entries)]
    return (
        "Answer finance questions on these tables, by these metric definitions.\n"
        + UNITS
        + "\nMetrics:\n"
        + "\n".join(metrics)
        + "\nTerms used here:\n"
        + "\n".join(terms)
    )


def table_references(
    project: str, places: Mapping[str, tuple[tuple[str, str], ...]]
) -> list[dict[str, str]]:
    """Each relation the persona reads, once, in a stable order."""
    unique = sorted({place for found in places.values() for place in found})
    return [
        {"projectId": project, "datasetId": dataset, "tableId": table} for dataset, table in unique
    ]


def handed_references(
    project: str, places: Mapping[str, tuple[tuple[str, str], ...]]
) -> tuple[Reference, ...]:
    """The table references `table_references` sends for `places`, as (project, dataset, table)."""
    return tuple(
        (r["projectId"], r["datasetId"], r["tableId"]) for r in table_references(project, places)
    )


def handed(
    places: Mapping[str, tuple[tuple[str, str], ...]],
    catalogues: Catalogues,
    aggregate_tables: Collection[str],
) -> dict[str, tuple[tuple[str, str], ...]]:
    """The relations `places`, less each aggregate view (a view of a product's aggregates dataset)
    whose name, casefolded, `aggregate_tables` does not hold."""
    datasets = {thresholds.aggregates_dataset(p) for p in catalogues.aggregates["products"]}
    allowed = {name.casefold() for name in aggregate_tables}
    kept: dict[str, tuple[tuple[str, str], ...]] = {}
    for name, found in places.items():
        left = tuple(p for p in found if p[0] not in datasets or name.casefold() in allowed)
        if left:
            kept[name] = left
    return kept


def chat_body(
    question: str,
    project: str,
    places: Mapping[str, tuple[tuple[str, str], ...]],
    cap: int,
    instruction: str,
) -> dict[str, Any]:
    return {
        "messages": [{"userMessage": {"text": question}}],
        "inlineContext": {
            "systemInstruction": instruction,
            "datasourceReferences": {"bq": {"tableReferences": table_references(project, places)}},
            "options": {"datasource": {"bigQueryMaxBilledBytes": str(cap)}},
        },
    }


def read_messages(persona: str, question: str, messages: Sequence[Any]) -> NativeAnswer:
    """The final text, the reported SQL and returned results in order, the last result and the
    errors of the messages."""
    texts: list[str] = []
    final: list[str] = []
    steps: list[Step] = []
    errors: list[str] = []
    columns: tuple[str, ...] = ()
    rows: tuple[tuple[Any, ...], ...] = ()
    settled = False
    for message in messages:
        system = message.get("systemMessage") if isinstance(message, Mapping) else None
        # A field present as an explicit null is read as absent.
        if not isinstance(system, Mapping):
            continue
        text = system.get("text")
        if isinstance(text, Mapping):
            parts = [p for p in text.get("parts") or () if isinstance(p, str)]
            (final if text.get("textType") == FINAL else texts).extend(parts)
        data = system.get("data")
        if data is not None and not isinstance(data, Mapping):
            steps.append(Sql(None))
            settled = False
        if isinstance(data, Mapping):
            generated = data.get("generatedSql")
            if generated is not None:
                steps.append(Sql(generated if isinstance(generated, str) else None))
                settled = False
            result = data.get("result")
            if result is not None and not isinstance(result, Mapping):
                steps.append(Result(True))
                settled = False
            if isinstance(result, Mapping):
                steps.append(Result(bool(result.get("data"))))
                fields = (result.get("schema") or {}).get("fields") or ()
                columns = tuple(f.get("name", "") for f in fields if isinstance(f, Mapping))
                rows = (
                    ()
                    if not columns
                    else tuple(
                        tuple(row.get(c) for c in columns)
                        for row in result.get("data") or ()
                        if isinstance(row, Mapping)
                    )
                )
                settled = any(isinstance(s, Sql) for s in steps) and bool(columns)
        error = system.get("error")
        if isinstance(error, Mapping) and isinstance(error.get("text"), str):
            errors.append(error["text"])
            settled = False
    answer = "\n".join(final) if final else ""
    return NativeAnswer(
        persona, question, answer, tuple(steps), columns, rows, tuple(errors), settled
    )


def readable_directly(table: Reference, dry_run: DryRunner) -> bool | None:
    """Whether the persona may read `table` by naming it: a dry run of `SELECT COUNT(*)` from it,
    which names no column (so a column's policy tag refuses nothing), passes; False when BigQuery
    refuses it as `accessDenied` (status 403); None for any other answer, and for a name a quoted
    path cannot hold."""
    if any(not part or "`" in part or "\\" in part for part in table):
        return None
    try:
        dry_run("SELECT COUNT(*) FROM " + ".".join(f"`{part}`" for part in table))  # noqa: S608
    except PersonaQueryError as error:
        return False if (error.status == 403 and error.reason == DENIED) else None
    except Exception:
        return None
    return True


def resolution(
    sql: str, dry_run: DryRunner, references: Collection[Reference], account: str
) -> tuple[Reference, ...] | None:
    """The tables and views `sql` reads as BigQuery resolves its names, by a dry run as the persona
    (`dry_run`): every logical view it reports, and every table it reports that is one of
    `references`, or that the persona may read by naming it (`readable_directly`). A table the
    persona may not read by naming it, in SQL whose dry run as the persona passed (a dry run is
    refused what its query would be), is one an authorized view the SQL names reads as itself, so
    it is left out: BigQuery may list a view's own tables among the referenced tables, and lists
    the view among the logical views ("Referenced logical views for the job").
    None, so that the answer is withheld, when the dry run fails or raises, reports a statement
    other than a query (`QUERY`: a script, DML, DDL, a call, or none), a routine or a property
    graph (each may read what the persona may not name, and is not a view), a user other than
    the persona's `account`, or a table whose readability is not decided; and, with no dry run,
    for SQL whose text may name a metadata view the statistics need not list (`UNLISTED`)."""
    try:
        if any(word in sql.casefold() for word in UNLISTED):
            return None
        found = dry_run(sql)
        if found.routines or found.graphs or found.statement != QUERY:
            return None
        if found.user is not None and found.user != account:
            return None
        handed = {tuple(r) for r in references}
        names: list[Reference] = list(found.views)
        for table in found.tables:
            if table in handed or table in found.views:
                names.append(table)
                continue
            readable = readable_directly(table, dry_run)
            if readable is None:
                return None
            if readable:
                names.append(table)
        return tuple(dict.fromkeys(names))
    except Exception:
        return None


def resolve(
    steps: Sequence[Step], dry_run: DryRunner, references: Collection[Reference], account: str
) -> tuple[Step, ...]:
    """`steps` with each reported SQL's text resolved by `resolution`; SQL that is not text stays
    unresolved."""
    return tuple(
        replace(step, resolved=resolution(step.text, dry_run, references, account))
        if isinstance(step, Sql) and step.text is not None
        else step
        for step in steps
    )


def ask_native(
    persona: str,
    question: str,
    *,
    project: str,
    client: httpx.Client,
    today: date | None = None,
    env: Mapping[str, str] | None = None,
    catalogues: Catalogues | None = None,
    limits: Limits | None = None,
    instruction: str | None = None,
    run: Runner = run_gcloud,
    labels: Mapping[str, str] | None = None,
    aggregate_tables: Collection[str] = (),
) -> NativeAnswer:
    """Ask the native agent `question` as `persona`; see the module's docstring. `labels` go on
    the identity check's job (by default the native agent's, session `none`, turn 1);
    `aggregate_tables` names the persona's aggregate views the agent is shown (by default none)."""
    day = utc_today() if today is None else today
    if not free_window_open(day):
        raise OutsideFreeWindow(
            f"the native data agent is free only through {LAST_FREE_DAY:%Y-%m-%d} here; "
            "no call is sent after it"
        )
    known = load_catalogues() if catalogues is None else catalogues
    account = identity(known.access, persona).service_account(project)
    places = handed(relations(persona, known), known, aggregate_tables)
    if not places:
        raise NativeAgentError(
            "the persona reads no table the native agent may be shown, so it is not asked"
        )
    ceilings = load_limits() if limits is None else limits
    cap = min(ceilings.bytes_billed_per_turn, MAX_BYTES_BILLED)
    if cap <= 0:
        raise NativeAgentError("the turn's byte cap must be above zero")
    body = chat_body(
        question, project, places, cap, system_instruction() if instruction is None else instruction
    )
    token = mint(chain(account, project, os.environ if env is None else env), run)
    # httpx.Headers masks the Authorization value in its repr, which a traceback's locals show.
    headers = httpx.Headers({"Authorization": f"Bearer {token}"})
    # The token BigQuery accepts must be the persona's own: behind a proxy that swaps it, the chat
    # would run as another identity and answer from that identity's view.
    connection = BigQueryConnection(
        persona, project, PersonaSession(project, token, client), places
    )
    del token
    tagged = job_labels(NATIVE_AGENT, "none", 1) if labels is None else labels
    verify(connection, persona, known.access, tagged, ceilings, 0)
    url = ENDPOINT.format(project=quote(project, safe=""))
    try:
        response = client.post(url, json=body, headers=headers, timeout=CALL_TIMEOUT_S)
    except httpx.HTTPError:
        raise NativeAgentError("the native agent's chat call did not complete") from None
    if response.status_code != 200:
        raise NativeAgentError(
            f"the native agent's chat call answered status {response.status_code}"
        )
    try:
        answered = response.json()
    except ValueError:
        raise NativeAgentError("the native agent's chat call answered no JSON") from None
    messages = answered if isinstance(answered, list) else [answered]
    read = read_messages(persona, question, messages)
    references = handed_references(project, places)
    session = connection.session

    def dry_run(sql: str) -> DryRun:
        return session.dry_run(sql, labels=tagged, max_bytes_billed=cap)

    return replace(
        read, steps=resolve(read.steps, dry_run, references, account), references=references
    )
