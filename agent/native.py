"""The native mode: a question to BigQuery's data agent as the asking persona, on its own token.

`ask_native` makes one stateless chat call and reads its messages into a `NativeAnswer`. It refuses
past `LAST_FREE_DAY`, one day short of the pricing page's free end, so no call goes out on
2026-12-31 in UTC.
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
    CLOUD_PLATFORM_SCOPE,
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
from semantics import bundle

ENDPOINT = (
    "https://geminidataanalytics.googleapis.com/v1beta/projects/{project}/locations/global:chat"
)
LAST_FREE_DAY = date(2026, 12, 30)
CONTEXT = Path(__file__).resolve().parents[1] / "semantics" / "context.json"
CALL_TIMEOUT_S = 120.0
FINAL = "FINAL_RESPONSE"
NATIVE_AGENT = "native-agent"


def utc_today() -> date:
    return datetime.now(UTC).date()


class OutsideFreeWindow(RuntimeError):
    """The date is past the native agent's free window: no token is minted and no call is sent."""


class NativeAgentError(RuntimeError):
    """The chat call failed or answered with nothing this mode can read; the message names no
    token, account or project."""


# A table as its project, dataset and table.
Reference = tuple[str, str, str]


@dataclass(frozen=True)
class Sql:
    """SQL the agent reported; `text` is None when it is not text. `resolved` holds the tables
    its dry run resolved, None until one decides them.
    """

    text: str | None
    resolved: tuple[Reference, ...] | None = None


@dataclass(frozen=True)
class Result:
    """A result the agent returned; `rows` is true when it holds rows, or cannot be read."""

    rows: bool


Step = Sql | Result
# A dry run of SQL as the persona (`access.bigquery.PersonaSession.dry_run`, or a test's fake).
DryRunner = Callable[[str], DryRun]
# BigQuery's refusal reason for a table the persona may not read.
DENIED = "accessDenied"
# Only a query's dry run lists what it reads; any other statement type is undecided.
QUERY = "SELECT"
# Metadata names the job statistics may not list; SQL that may name one is undecided.
UNLISTED = ("information_schema", "__tables__", "\\")


@dataclass(frozen=True)
class NativeAnswer:
    """What the native agent answered: its text, its SQL and results in the order it reported
    them (`steps`), and the rows of its last result.
    """

    persona: str
    question: str
    text: str
    steps: tuple[Step, ...]
    columns: tuple[str, ...]
    rows: tuple[tuple[Any, ...], ...]
    errors: tuple[str, ...]
    # Set only when the last generated query's result came with no error after it.
    settled: bool = False
    references: tuple[Reference, ...] = ()

    @property
    def answered(self) -> bool:
        """The audit's outcome and the BigQuery eval's shown result both read this one rule."""
        figure = any(cell is not None for row in self.rows for cell in row)
        return self.settled and figure and bool(self.text)

    @property
    def sql(self) -> tuple[str, ...]:
        """The text of every SQL the agent reported, in order."""
        return tuple(s.text for s in self.steps if isinstance(s, Sql) and s.text is not None)


def free_window_open(day: date) -> bool:
    return day <= LAST_FREE_DAY


# Ratios are fractions: the agent must state them as returned, never rescaled.
UNITS = (
    "A ratio metric is a fraction, never a percent (0.25 means 25%), and may pass 1 where its "
    "definition says so. Give every figure as the query returns it, unrounded."
)


def system_instruction(path: Path = CONTEXT, glossary: Sequence[GlossaryTerm] | None = None) -> str:
    """The system instruction: the metric definitions, then the glossary (`glossary` when given)."""
    context = bundle.context(path, Path(__file__).resolve().parents[1] / bundle.OSSIE)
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
    """The answer text, steps, last result and errors of `messages`, read in order."""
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
    """Whether the persona may read `table` by naming it, by a COUNT dry run; None if undecided."""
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
    """The tables and views `sql` reads, by BigQuery's dry run as the persona.

    None when the dry run fails or is undecided, so the answer is withheld.
    """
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
    """`steps` with each reported SQL's `resolved` set by `resolution`."""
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
    """Ask the native agent `question` as `persona`. `labels` tag the identity check's job;
    `aggregate_tables` names the aggregate views the agent is shown.
    """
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
    accounts = chain(account, project, os.environ if env is None else env)
    # httpx.Headers masks the Authorization value in its repr, which a traceback's locals show.
    # Only the chat API needs cloud-platform; the persona's own BigQuery jobs get BigQuery's scope.
    headers = httpx.Headers(
        {"Authorization": f"Bearer {mint(accounts, client, run, CLOUD_PLATFORM_SCOPE)}"}
    )
    # Proves the session's identity; the chat's token comes from the same chain and caller.
    connection = BigQueryConnection(
        persona, project, PersonaSession(project, mint(accounts, client, run), client), places
    )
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
