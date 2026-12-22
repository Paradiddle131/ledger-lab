"""The visibility matrix's BigQuery engine: each persona reads through its own session."""

import base64
import hashlib
import math
import os
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from functools import partial
from typing import Any

import httpx

from access import purpose_views, thresholds
from access.bigquery import PersonaQueryError, PersonaSession, chain, mint, service_account
from access.purpose_views import same_query
from access.row_policies import ENTITY, MAX_BYTES_BILLED, PUBLISHER, clear_readers, path
from tests.access.test_visibility import Catalogues, Row, mask

NAME = re.compile(r"^[a-z][a-z0-9_]*$")
ENTITY_ID = re.compile(r"^[a-z][a-z0-9-]*$")
MARTS = "intermediate"
# An answer over a page's 10 MB is refused, never cut short.
ANSWER_BYTES = 6_000_000
ROW_FRAMING = 32
STAND_IN = {"auditor": "group-controller"}
REFERENCE = "auditor"
FIXED = (
    "BigQuery's rules and tables are the applied ones: a test can neither invent tables there nor"
    " rebuild the rules from other catalogues"
)
MASK_PROBES = ("invented value", "abc", "")


class Unreadable(RuntimeError):
    """A read the BigQuery engine does not make: the local engine's own SQL."""


def checked(*names: str) -> None:
    for name in names:
        if not NAME.fullmatch(name):
            raise PersonaQueryError(f"{name!r} is not a column name")


def where(entities: set[str] | None) -> str:
    if entities is None:
        return ""
    for entity in entities:
        if not ENTITY_ID.fullmatch(entity):
            raise PersonaQueryError(f"{entity!r} is not an entity id")
    listed = ", ".join(f"'{e}'" for e in sorted(entities)) or "NULL"
    return f" WHERE {ENTITY} IN ({listed})"


def digest(value: str) -> str:
    """BigQuery's `SUBSTR(TO_BASE64(MD5(value)), 1, 12)`; a clash only adds a red."""
    return base64.b64encode(hashlib.md5(value.encode()).digest()).decode()[:12]  # noqa: S324


def masked_sql(rule: str, value: str) -> str:
    """A masking rule of access/columns.yaml applied to a value."""
    digest = f"TO_BASE64(SHA256({value}))"
    if rule == "nullify":
        return "CAST(NULL AS STRING)"
    if rule == "last-four":
        last = f"CONCAT('XXXXX', SUBSTR({value}, -4))"
        return f"CASE WHEN CHAR_LENGTH({value}) > 4 THEN {last} ELSE {digest} END"
    if rule == "hash":
        return digest
    raise PersonaQueryError(f"no masking rule {rule!r}")


def typed(kind: str, value: Any) -> Any:
    """A REST answer's cell, given as text, as the type its schema names."""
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
    if kind == "DATE":
        return date.fromisoformat(value)
    return value


def asked[T](on: str, ask: Callable[[], T]) -> T:
    try:
        return ask()
    except PersonaQueryError as error:
        raise PersonaQueryError(f"{error} on {on}", error.status, error.reason) from None
    except httpx.TransportError as error:
        raise PersonaQueryError(f"bigquery: {type(error).__name__} on {on}") from None


@dataclass(frozen=True)
class Place:
    """Where a table sits on BigQuery, and the session reading it."""

    session: PersonaSession
    dataset: str
    table: str


def fingerprint(columns: Sequence[str], apart: Mapping[str, str | None]) -> str:
    fields = ", ".join(
        f"{masked_sql(str(apart[c]), c)} AS {c}" if apart.get(c) else c for c in columns
    )
    return f"FARM_FINGERPRINT(TO_JSON_STRING(STRUCT({fields})))"


@dataclass
class BigQueryReader:
    """One persona's connection, or the source: where each table it names sits."""

    project: str
    places: dict[str, Place]
    held: dict[str, dict[str, str]]
    foreign: set[str] = field(default_factory=set)
    remembered: dict[tuple[str, str], list[Row]] = field(default_factory=dict)

    def _run(self, table: str, sql: str, kind: str) -> list[Row]:
        if (table, sql) not in self.remembered:
            place = self.places[table]
            on = f"{place.dataset}.{place.table}, its {kind} query"
            answer = asked(on, lambda: place.session.query(sql))
            kinds = answer.types or ("",) * (len(answer.rows[0]) if answer.rows else 0)
            self.remembered[(table, sql)] = [
                tuple(typed(k, v) for k, v in zip(kinds, row, strict=True)) for row in answer.rows
            ]
        return self.remembered[(table, sql)]

    def _path(self, table: str) -> str:
        place = self.places[table]
        return path(self.project, place.dataset, place.table)

    def tables(self) -> dict[str, dict[str, str]]:
        return self.held

    def views(self) -> set[str]:
        return set(self.foreign)

    def is_string(self, kind: str) -> bool:
        return kind == "STRING"

    def read(self, table: str, columns: Sequence[str]) -> list[Row]:
        checked(*columns)
        sql = f"SELECT {', '.join(columns)} FROM {self._path(table)}"  # noqa: S608
        return self._run(table, sql, "read")

    def count(self, table: str, entities: set[str] | None, column: str | None = None) -> int:
        what = "COUNT(*)"
        if column is not None:
            checked(column)
            what = f"COUNT({column})"
        sql = f"SELECT {what} FROM {self._path(table)}{where(entities)}"  # noqa: S608
        ((n,),) = self._run(table, sql, "count")
        return int(n)

    def digest(
        self,
        table: str,
        columns: Sequence[str],
        entities: set[str] | None,
        apart: Mapping[str, str | None] | None = None,
    ) -> tuple[Any, ...]:
        checked(*columns)
        printed = fingerprint(columns, apart or {})
        sql = (
            f"SELECT COUNT(*), CAST(SUM(CAST({printed} AS BIGNUMERIC)) AS STRING),"  # noqa: S608
            f" BIT_XOR({printed}) FROM {self._path(table)}{where(entities)}"
        )
        (row,) = self._run(table, sql, "digest")
        return tuple(row)

    def unique(self, table: str, column: str) -> bool:
        checked(column)
        ((same,),) = self._run(
            table,
            f"SELECT COUNT(*) = COUNT(DISTINCT {column}) FROM {self._path(table)}",  # noqa: S608
            "uniqueness",
        )
        return bool(same)

    def distinct(
        self,
        table: str,
        column: str,
        entities: set[str] | None = None,
        without: Sequence[str] = (),
    ) -> set[Any]:
        checked(column, *without)
        source = f"{self._path(table)}{where(entities)}"
        values = f"SELECT {column} AS v FROM {source}" + "".join(  # noqa: S608
            f" EXCEPT DISTINCT SELECT {other} FROM {source}"  # noqa: S608
            for other in without
        )
        return self._distinct(table, values, "distinct-values size", "distinct values")

    def among(self, table: str, column: str, entities: set[str] | None, values: set[Any]) -> int:
        """By digest: the persona's job is sent no value."""
        checked(column)
        held_at = f"{self._path(table)}{where(entities)}"
        digests = f"SELECT SUBSTR(TO_BASE64(MD5({column})), 1, 12) AS v FROM {held_at}"  # noqa: S608
        held = self._distinct(table, digests, "held-digests size", "held digests")
        return len(held & {digest(v) for v in values if isinstance(v, str)})

    def _distinct(self, table: str, values: str, sizing: str, kind: str) -> set[Any]:
        answer = f"SELECT DISTINCT v FROM ({values})"  # noqa: S608
        parted = self._parted(table, answer, "FARM_FINGERPRINT(t.v)", sizing, kind)
        return {row[0] for row in parted}

    def _parted(self, table: str, answer: str, key: str, sizing: str, kind: str) -> list[Row]:
        ((n, longest),) = self._run(
            table,
            f"SELECT COUNT(*), MAX(BYTE_LENGTH(TO_JSON_STRING(t))) FROM ({answer}) AS t",  # noqa: S608
            sizing,
        )
        parts = max(1, math.ceil(int(n or 0) * (int(longest or 0) + ROW_FRAMING) / ANSWER_BYTES))
        rows: list[Row] = []
        for part in range(parts):
            bucket = (
                ""
                if parts == 1
                else f" WHERE ABS(MOD({key}, {parts})) = {part}"
                + (f" OR {key} IS NULL" if part == 0 else "")
            )
            rows += self._run(table, f"SELECT * FROM ({answer}) AS t{bucket}", kind)  # noqa: S608
        return rows

    def grouped(
        self,
        table: str,
        keys: Sequence[str],
        sums: Sequence[str],
        kind: str,
        of: str,
        entities: set[str] | None,
    ) -> list[tuple[Row, list[Any], Any]]:
        """Counts each group's payees in BigQuery, exact only for a grain keeping entities apart."""
        checked(*keys, *sums, of)
        units = f"COUNT(DISTINCT {of})" if kind == "count_distinct" else f"MAX({of})"
        totals = ", ".join([*(f"SUM({s})" for s in sums), units])
        listed = ", ".join(keys)
        sql = (
            f"SELECT {listed}, {totals} FROM {self._path(table)}{where(entities)}"  # noqa: S608
            f" GROUP BY {listed}"
        )
        key = f"FARM_FINGERPRINT(TO_JSON_STRING(STRUCT({', '.join(f't.{k}' for k in keys)})))"
        return [
            (tuple(row[: len(keys)]), list(row[len(keys) : -1]), row[-1])
            for row in self._parted(table, sql, key, "grouped-totals size", "grouped totals")
        ]

    def rows(self, sql: str) -> list[Row]:
        raise Unreadable("the local engine's SQL is not run on BigQuery")


def ours(view: purpose_views.View, columns: Mapping[str, Any], persona: str) -> bool:
    """Whether the persona's tag treatment gives it the view's source copy."""
    if view.audience == "all":
        return True
    clear = clear_readers(columns, view.product, view.table) or frozenset()
    return (view.audience == "clear") == (persona in clear)


def generated_query(view: thresholds.View, project: str) -> str:
    """An aggregate view's stored query: its statement after `as`."""
    sql = view.sql(project)
    return sql[sql.index(" as select ") + len(" as ") :]


@dataclass
class BigQueryEngine:
    """BigQuery in the lab's project: `session(<persona>)` opens a persona's session."""

    catalogues: Catalogues
    project: str
    session: Callable[[str, int], PersonaSession]
    fixed: str | None = FIXED
    opened: dict[str, PersonaSession] = field(default_factory=dict)
    sources: dict[str, BigQueryReader] = field(default_factory=dict)
    client: httpx.Client | None = None
    masks_checked: bool = False

    def __post_init__(self) -> None:
        c = self.catalogues
        self.purpose_views = purpose_views.views(c.access, c.columns, c.purposes, c.aggregates)
        self.aggregate_views = thresholds.views(c.access, c.aggregates)
        self.datasets = sorted(
            purpose_views.declared_datasets(c.access, c.aggregates)
            | {v.dataset for v in self.purpose_views}
        )

    def _session(self, persona: str) -> PersonaSession:
        if persona not in self.opened:
            if persona == PUBLISHER:
                self.client = self.client or httpx.Client(timeout=60)
                accounts = chain(service_account(PUBLISHER, self.project), self.project, os.environ)
                self.opened[persona] = PersonaSession(
                    self.project, mint(accounts, self.client), self.client, MAX_BYTES_BILLED
                )
            else:
                # The matrix reads whole tagged columns, past the agent's cap on payroll's.
                self.opened[persona] = self.session(persona, MAX_BYTES_BILLED)
        return self.opened[persona]

    def close(self) -> None:
        if self.client is not None:
            self.client.close()

    def check_masks(self) -> None:
        """The masking SQL checked against `test_visibility.mask` on invented values."""
        rules = sorted({t["masking"] for t in self.catalogues.columns["tags"]})
        cells = [masked_sql(rule, f"'{value}'") for rule in rules for value in MASK_PROBES]
        try:
            answer = self._session(PUBLISHER).query(f"SELECT {', '.join(cells)}")
        except PersonaQueryError as error:
            raise PersonaQueryError(
                f"{error}, its masking check", error.status, error.reason
            ) from None
        except httpx.TransportError as error:
            raise PersonaQueryError(
                f"bigquery: {type(error).__name__}, its masking check"
            ) from None
        want = tuple(mask(rule, value) for rule in rules for value in MASK_PROBES)
        if answer.rows != [want]:
            raise PersonaQueryError("the masking SQL renders other values than the masking rules")
        self.masks_checked = True

    def source(self, persona: str | None = None) -> BigQueryReader:
        if not self.masks_checked:
            self.check_masks()
        reference = STAND_IN.get(persona or "", REFERENCE)
        if reference not in self.sources:
            places: dict[str, Place] = {}
            held: dict[str, dict[str, str]] = {}
            for product in self.catalogues.access["data_products"]:
                for table in product.get("tables", []):
                    if product["scope"] == "entity":
                        place = Place(self._session(PUBLISHER), MARTS, table)
                    else:
                        readers = {
                            p: v
                            for v in self.purpose_views
                            if v.name == table
                            for p in self._purpose_personas(v)
                        }
                        # The widest view stands in: it holds every column another purpose lists.
                        widest = max(sorted(readers), key=lambda p: len(readers[p].columns))
                        reader = reference if reference in readers else widest
                        place = Place(self._session(reader), readers[reader].dataset, table)
                    _, columns, _ = asked(
                        f"{place.dataset}.{place.table}, its metadata read",
                        partial(place.session.table, place.dataset, place.table),
                    )
                    places[table], held[table] = place, dict(columns)
            self.sources[reference] = BigQueryReader(self.project, places, held)
        return self.sources[reference]

    def _purpose_personas(self, view: purpose_views.View) -> set[str]:
        return {
            p
            for u in self.catalogues.purposes["purposes"]
            if u["id"] == view.purpose
            for p in u["personas"]
        }

    def persona(self, persona: str) -> BigQueryReader:
        session = self._session(persona)
        reader = BigQueryReader(self.project, {}, {})
        purposes = {(v.dataset, v.name): v for v in self.purpose_views}
        aggregates = {(v.dataset, v.name): v for v in self.aggregate_views}
        listed: set[str] = set()
        for dataset in self.datasets:
            try:
                entries = asked(f"{dataset}, its listing", partial(session.tables, dataset))
            except PersonaQueryError as error:
                if error.denied:
                    continue
                raise
            listed.add(dataset)
            for name, _ in entries:
                self._hold(reader, session, persona, dataset, name, purposes, aggregates)
        named = {
            *((v.dataset, v.name) for v in self.purpose_views),
            *((v.source_dataset, v.source) for v in self.purpose_views),
            *((v.dataset, v.name) for v in self.aggregate_views),
            *((v.source_dataset, v.source) for v in self.aggregate_views),
        }
        for dataset, name in sorted(named):
            if dataset in listed:
                continue
            try:
                asked(f"{dataset}.{name}, its metadata read", partial(session.table, dataset, name))
            except PersonaQueryError as error:
                if error.denied:
                    continue
                raise
            self._hold(reader, session, persona, dataset, name, purposes, aggregates)
        return reader

    def _hold(
        self,
        reader: BigQueryReader,
        session: PersonaSession,
        persona: str,
        dataset: str,
        name: str,
        purposes: Mapping[tuple[str, str], purpose_views.View],
        aggregates: Mapping[tuple[str, str], thresholds.View],
    ) -> None:
        if not (NAME.fullmatch(dataset) and NAME.fullmatch(name)):
            raise PersonaQueryError("the persona holds a table whose name this engine cannot write")
        kind, columns, stored = asked(
            f"{dataset}.{name}, its metadata read", partial(session.table, dataset, name)
        )
        own = f"{dataset}.{name}"
        logical, generated = own, None
        if (dataset, name) in purposes:
            view = purposes[(dataset, name)]
            generated = view.select(self.project)
            if ours(view, self.catalogues.columns, persona):
                logical = f"{dataset}.{view.table}"
            else:
                place = Place(session, dataset, name)
                probe = BigQueryReader(self.project, {own: place}, {own: dict(columns)})
                try:
                    rows = probe.count(own, None)
                except PersonaQueryError as error:
                    if not error.denied:
                        raise
                    rows = 0
                if rows == 0:
                    return
        elif (dataset, name) in aggregates:
            view = aggregates[(dataset, name)]
            generated = generated_query(view, self.project)
            logical = name
        if logical in reader.held:
            logical = own
        reader.places[logical] = Place(session, dataset, name)
        reader.held[logical] = dict(columns)
        if kind == "VIEW" and (generated is None or not same_query(stored or "", generated)):
            reader.foreign.add(logical)

    def invented(self) -> "BigQueryEngine":
        raise RuntimeError(FIXED)

    def rebuilt(self, catalogues: Catalogues) -> "BigQueryEngine":
        raise RuntimeError(FIXED)
