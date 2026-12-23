"""The own agent's BigQuery mode: a connection on the asking persona's token, and its one tool.

The warehouse's grants, row access policies and policy tags decide what each query returns.
The identity check (`verify`) runs before any query. The check fails behind the cloud session's
token proxy, so the mode runs only on the owner's machine."""

import hashlib
import os
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import sqlglot
import yaml
from sqlglot import exp
from sqlglot.expressions.core import Expr

from access import purpose_views, thresholds
from access.bigquery import (
    MAX_BYTES_BILLED,
    OVER_CAP,
    UNFINISHED,
    PersonaQueryError,
    PersonaSession,
    Runner,
    chain,
    mint,
)
from access.bigquery import _run as run_gcloud
from access.identities import identity
from access.row_policies import clear_readers, path
from agent.audit import UnboundValue, bind, unread
from agent.limits import BYTES_CAP, TIME_CAP, CapReached, Limits
from agent.model import Citation, Refusal, VerifiedQuery

ENGINE = "bigquery"
ACCESS = Path(__file__).resolve().parents[1] / "access"
# BigQuery's label rules: lowercase letters, digits, `_` and `-`, at most 63 characters.
LABEL_VALUE = re.compile(r"^[a-z0-9_-]{0,63}$")
LABEL_KEY = re.compile(r"^[a-z][a-z0-9_-]{0,62}$")
JOB = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$")
SESSION_USER = "SELECT SESSION_USER()"


class WrongIdentity(PersonaQueryError):
    """Raised when BigQuery would run jobs as another identity."""


class Unplaced(ValueError):
    """Raised for a table the persona has no single relation for."""


@dataclass(frozen=True)
class Catalogues:
    access: Mapping[str, Any]
    columns: Mapping[str, Any]
    purposes: Mapping[str, Any]
    aggregates: Mapping[str, Any]


def load_catalogues(folder: Path = ACCESS) -> Catalogues:
    def read(name: str) -> dict[str, Any]:
        return yaml.safe_load((folder / name).read_text(encoding="utf-8"))

    return Catalogues(
        read("personas.yaml"), read("columns.yaml"), read("purposes.yaml"), read("aggregates.yaml")
    )


def relations(persona: str, catalogues: Catalogues) -> dict[str, tuple[tuple[str, str], ...]]:
    """Each table name the persona may name, with the dataset and view it reads it through."""
    c = catalogues
    found: dict[str, list[tuple[str, str]]] = {}
    mine = {u["id"] for u in c.purposes["purposes"] if persona in u["personas"]}
    for view in purpose_views.views(c.access, c.columns, c.purposes, c.aggregates):
        if view.purpose not in mine:
            continue
        if view.audience != "all":
            clear = clear_readers(c.columns, view.product, view.table) or frozenset()
            if (view.audience == "clear") != (persona in clear):
                continue
        found.setdefault(view.table, []).append((view.dataset, view.name))
    readable = {
        thresholds.aggregates_dataset(product)
        for product in c.aggregates["products"]
        if persona in thresholds.readers(c.access, product)
    }
    for aggregate in thresholds.views(c.access, c.aggregates):
        if aggregate.dataset in readable:
            found.setdefault(aggregate.name, []).append((aggregate.dataset, aggregate.name))
    return {name: tuple(places) for name, places in found.items()}


@dataclass(frozen=True, eq=False)
class BigQueryConnection:
    persona: str
    project: str
    session: PersonaSession
    relations: Mapping[str, tuple[tuple[str, str], ...]]


def connector(
    project: str,
    client: httpx.Client,
    *,
    env: Mapping[str, str] | None = None,
    catalogues: Catalogues | None = None,
    run: Runner = run_gcloud,
) -> Callable[[str], BigQueryConnection]:
    """Makes a connection per call, minting a new token each time; no token is kept."""
    known = load_catalogues() if catalogues is None else catalogues

    def connect(persona: str) -> BigQueryConnection:
        account = identity(known.access, persona).service_account(project)
        token = mint(chain(account, project, os.environ if env is None else env), client, run)
        session = PersonaSession(project, token, client)
        return BigQueryConnection(persona, project, session, relations(persona, known))

    return connect


def label_value(value: str) -> str:
    """A label value: the value as it is, else `_` and 62 hex digits of its SHA-256."""
    if LABEL_VALUE.fullmatch(value):
        return value
    return "_" + hashlib.sha256(value.encode()).hexdigest()[:62]


def job_labels(agent: str, session: str, turn: int) -> dict[str, str]:
    labels = {
        "agent": label_value(agent),
        "conversation": label_value(session),
        "turn": label_value(str(turn)),
    }
    if not all(LABEL_KEY.fullmatch(k) and LABEL_VALUE.fullmatch(v) for k, v in labels.items()):
        raise ValueError("a job label BigQuery does not take")
    return labels


def job_cap(limits: Limits, spent: int) -> int:
    return max(0, min(limits.bytes_billed_per_turn - spent, MAX_BYTES_BILLED))


def prepare(sql: str, connection: BigQueryConnection) -> tuple[str, dict[str, Any]]:
    """The verified query's SQL in BigQuery's dialect, tables placed and values bound; a parse
    failure is refused as unread."""
    try:
        tree = sqlglot.parse_one(sql, read="duckdb")
        _name_values(tree)
        _place(tree, connection)
        text = tree.sql(dialect="bigquery")
    except (Unplaced, UnboundValue):
        raise
    except Exception as error:  # noqa: BLE001 - any failure to read the SQL is a refusal
        raise unread(error) from error
    return bind(text, ENGINE)


def _name_values(tree: Expr) -> None:
    """Moves the names in `with c(a, b) as (values ...)` onto its values: BigQuery takes no
    column names on a CTE, and sqlglot moves them for a SELECT that lists its columns alone."""
    for cte in tree.find_all(exp.CTE):
        named, source = cte.args["alias"], cte.this.args.get("from_")
        if not (named.columns and source and cte.this.is_star):
            continue
        values = source.this
        if isinstance(values, exp.Values) and not values.args["alias"].columns:
            values.args["alias"].set("columns", named.columns)
            named.set("columns", None)


def _place(tree: Expr, connection: BigQueryConnection) -> None:
    ctes = {cte.alias for cte in tree.find_all(exp.CTE)}
    for table in list(tree.find_all(exp.Table)):
        if table.name in ctes and not table.db:
            continue
        if table.db or table.catalog:
            raise Unplaced(f"the query names a qualified table, {table.sql()}")
        places = connection.relations.get(table.name)
        if not places:
            raise Unplaced(f"the persona reads no table named {table.name} on BigQuery")
        if len(places) != 1:
            raise Unplaced(f"tables held in two datasets: {table.name}")
        ((dataset, name),) = places
        placed = exp.to_table(path(connection.project, dataset, name), dialect="bigquery")
        # Aliased by the query's own name, so a qualified column still resolves.
        alias = table.args.get("alias") or exp.TableAlias(this=exp.to_identifier(table.name))
        placed.set("alias", alias)
        table.replace(placed)


def cell(kind: str, value: Any) -> Any:
    if value is None:
        return None
    if kind in ("INTEGER", "INT64"):
        return int(value)
    if kind in ("NUMERIC", "BIGNUMERIC"):
        return Decimal(value)
    if kind in ("FLOAT", "FLOAT64"):
        return float(value)
    if kind in ("BOOLEAN", "BOOL"):
        return value == "true"
    return value


def verify(
    connection: BigQueryConnection,
    persona: str,
    catalogue: Mapping[str, Any],
    labels: Mapping[str, str],
    limits: Limits,
    spent: int,
) -> int:
    """Check that BigQuery runs the connection's jobs as the persona's own account.
    Raises `WrongIdentity` otherwise."""
    if connection.persona != persona:
        raise WrongIdentity("the connection-maker returned another persona's connection")
    expected = identity(catalogue, persona).service_account(connection.project)
    cap = job_cap(limits, spent)
    if cap == 0:
        raise CapReached(BYTES_CAP, "no bytes are left of the turn's to check its identity")
    try:
        answer = connection.session.query(
            SESSION_USER,
            labels=labels,
            max_bytes_billed=cap,
            timeout_ms=int(limits.seconds_per_query * 1000),
        )
    except PersonaQueryError as error:
        raise WrongIdentity(f"the identity check was refused: {error}") from None
    if answer.rows != [(expected,)]:
        raise WrongIdentity(
            "BigQuery runs the connection's jobs as another identity than the asker"
        )
    return cap if answer.bytes_billed is None else answer.bytes_billed


@dataclass(frozen=True)
class Ran:
    text: str
    parameters: Mapping[str, Any]
    job: str
    at: str
    columns: tuple[str, ...]
    rows: tuple[tuple[Any, ...], ...]


def run(
    connection: BigQueryConnection,
    query: VerifiedQuery,
    limits: Limits,
    spent: int,
    labels: Mapping[str, str],
    clock: Callable[[], str],
) -> tuple[Citation | Refusal, Ran | None, int, CapReached | None]:
    """Run one verified query under the turn's caps; returns the bytes billed and any cap."""
    try:
        text, parameters = prepare(query.sql, connection)
    except (Unplaced, UnboundValue) as error:
        return Refusal(query.id, f"the query could not be placed: {error}"), None, 0, None
    cap = job_cap(limits, spent)
    if cap == 0:
        reached = CapReached(
            BYTES_CAP, f"no bytes are left of the turn's {limits.bytes_billed_per_turn}"
        )
        return Refusal(query.id, str(reached)), None, 0, reached
    started = clock()
    try:
        answer = connection.session.query(
            text,
            parameters=parameters,
            labels=labels,
            max_bytes_billed=cap,
            timeout_ms=int(limits.seconds_per_query * 1000),
        )
    except PersonaQueryError as error:
        if error.reason == OVER_CAP:
            reached = CapReached(
                BYTES_CAP,
                f"BigQuery refused it before it ran, as billing more than the {cap} bytes left of"
                f" the turn's {limits.bytes_billed_per_turn}",
            )
            return Refusal(query.id, str(reached)), None, 0, reached
        if error.reason == UNFINISHED:
            seconds = f"{limits.seconds_per_query:g}"
            reached = CapReached(TIME_CAP, f"the query ran past the {seconds} second cap")
            return Refusal(query.id, str(reached)), None, cap, reached
        return Refusal(query.id, f"the query failed on BigQuery: {error}"), None, cap, None
    billed = cap if answer.bytes_billed is None else answer.bytes_billed
    reference = answer.job
    job = f"{reference.get('projectId')}:{reference.get('location')}.{reference.get('jobId')}"
    if not (set(reference) >= {"projectId", "location", "jobId"} and JOB.fullmatch(job)):
        return Refusal(query.id, "BigQuery answered with no job reference"), None, billed, None
    kinds = answer.types or ("",) * (len(answer.rows[0]) if answer.rows else 0)
    rows = tuple(tuple(cell(k, v) for k, v in zip(kinds, row, strict=True)) for row in answer.rows)
    columns = answer.columns
    citation = Citation(
        query.id, query.metric, query.version, query.sql, columns, rows, answer.ended
    )
    return citation, Ran(text, parameters, job, started, columns, rows), billed, None
