"""Compile the access catalogues into one DuckDB database per persona.

Each database holds only what its persona may see, since DuckDB cannot filter per user. Masked
values are stored masked, so a filter or join on a masked column sees the masked value.
"""

import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import duckdb

from access.identities import ReservedPersonaError, identity

# draft and post act through the proposal workflow, which carries the entry, so they read nothing.
ACCESSES = frozenset({"read", "edit", "aggregate", "draft", "post"})
AGGREGATE = "aggregate"
ENTITY = "entity_id"
SOURCE = "warehouse"
MASKING_RULES = frozenset({"nullify", "hash", "last-four"})
STRING_ONLY = frozenset({"hash", "last-four"})

RESERVED_SCHEMAS = frozenset({"main", "temp", "system", "information_schema", "pg_catalog", SOURCE})
PURPOSE_ID = re.compile(r"[a-z][a-z0-9-]*[a-z0-9]")

Schema = Mapping[str, Sequence[tuple[str, str]]]


class CompileError(ValueError):
    """The catalogues ask for something the compiler cannot express, so nothing is compiled."""


@dataclass(frozen=True)
class Column:
    name: str
    type: str
    rule: str


@dataclass(frozen=True)
class Rows:
    table: str
    entities: frozenset[str] | None  # None: every row (a group product)
    columns: tuple[Column, ...]
    purpose: str

    @property
    def name(self) -> str:
        return f"{self.purpose}.{self.table}"


@dataclass(frozen=True)
class Aggregate:
    name: str
    source: str
    entities: frozenset[str] | None
    group_by: tuple[str, ...]
    sums: tuple[str, ...]
    units: str
    count: str
    units_of: str
    minimum: int
    known: frozenset[str] | None = None
    minimum_entities: int = 0
    one_count_over: str | None = None


@dataclass(frozen=True)
class Plan:
    persona: str
    tables: tuple[Rows | Aggregate, ...]


def quote(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def literal(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def source_schema(database: Path) -> dict[str, list[tuple[str, str]]]:
    with duckdb.connect(str(database), read_only=True) as db:
        rows = db.execute(
            "select table_name, column_name, data_type from duckdb_columns()"
            " where schema_name = 'main' order by table_name, column_index"
        ).fetchall()
    schema: dict[str, list[tuple[str, str]]] = {}
    for table, column, kind in rows:
        schema.setdefault(table, []).append((column, kind))
    return schema


def column_rules(columns: Mapping[str, Any], persona: str) -> dict[str, dict[str, str]]:
    tags: dict[str, str] = {}
    for tag in columns["tags"]:
        if tag["masking"] not in MASKING_RULES:
            raise CompileError(f"tag {tag['id']}: no masking rule {tag['masking']!r}")
        clear, masked = persona in tag["clear"], persona in tag["masked"]
        if clear and masked:
            raise CompileError(f"{persona} reads tag {tag['id']} both in clear and masked")
        tags[tag["id"]] = "clear" if clear else tag["masking"] if masked else "denied"
    rules: dict[str, dict[str, str]] = {}
    for product, entry in columns["products"].items():
        for column, tag in entry.get("columns", {}).items():
            if tag not in tags:
                raise CompileError(f"{product} {column}: no tag {tag!r}")
            rules.setdefault(product, {})[column] = tags[tag]
    return rules


def schema_of(purpose: str) -> str:
    return purpose.replace("-", "_")


def _purposes(
    catalogue: Mapping[str, Any],
    purposes: Mapping[str, Any],
    persona: str,
    reads: Mapping[str, frozenset[str] | None],
    tables_of: Mapping[str, list[str]],
    rules: Mapping[str, Mapping[str, str]],
    schema: Schema,
) -> list[Rows]:
    ids = [p["id"] for p in purposes["purposes"]]
    if len(ids) != len(set(ids)):
        raise CompileError(f"two purposes share an id: {sorted(ids)}")
    known = {p["id"] for p in catalogue["personas"]}
    product_of = {table: product for product, tables in tables_of.items() for table in tables}
    aggregated = {
        g["product"]
        for g in catalogue["grants"]
        if g["persona"] == persona and g["access"] == AGGREGATE
    }
    plan: list[Rows] = []
    served: set[str] = set()
    for purpose in purposes["purposes"]:
        where = schema_of(purpose["id"])
        if where.lower() in RESERVED_SCHEMAS:
            raise CompileError(f"purpose {purpose['id']}: {where} is a schema the engine keeps")
        if not PURPOSE_ID.fullmatch(purpose["id"]):
            raise CompileError(f"purpose {purpose['id']!r}: an id is lowercase words joined by -")
        if unknown := sorted(set(purpose["personas"]) - known):
            raise CompileError(f"purpose {purpose['id']}: no persona {', '.join(unknown)}")
        if persona not in purpose["personas"]:
            continue
        if where.lower() == persona.lower():
            raise CompileError(f"purpose {purpose['id']}: {where} is the persona's catalog name")
        for table, listed in purpose["tables"].items():
            product = product_of.get(table)
            if product is None:
                raise CompileError(f"purpose {purpose['id']}: {table} is no product's table")
            if product not in reads:
                how = "only in aggregate" if product in aggregated else "with no row grant"
                raise CompileError(f"purpose {purpose['id']}: {persona} reads {product} {how}")
            source = _columns_of(schema, table)
            if missing := [c for c in listed if c not in source]:
                raise CompileError(f"purpose {purpose['id']}: {table} has no {', '.join(missing)}")
            entities = reads[product]
            if entities is not None and ENTITY not in listed:
                raise CompileError(f"purpose {purpose['id']}: {table} without its {ENTITY}")
            tagged = rules.get(product, {})
            kept: list[Column] = []
            for name, kind in source.items():
                if name not in listed:
                    continue
                rule = tagged.get(f"{table}.{name}", "clear")
                if rule == "denied":
                    raise CompileError(
                        f"purpose {purpose['id']}: {persona} reads the tag on {table}.{name}"
                        " neither in clear nor masked"
                    )
                if rule in STRING_ONLY and kind != "VARCHAR":
                    raise CompileError(f"{table}.{name}: {rule} masks strings only")
                kept.append(Column(name, kind, rule))
            plan.append(Rows(table, entities, tuple(kept), where))
            served.add(product)
    for product in sorted(reads):
        if tables_of[product] and product not in served:
            raise CompileError(f"{persona} reads {product} by rows but holds no purpose of it")
    return plan


def _entities(catalogue: Mapping[str, Any], persona: str, product: str) -> frozenset[str] | None:
    scope = {p["id"]: p["scope"] for p in catalogue["data_products"]}[product]
    if scope != "entity":
        return None
    return frozenset(
        g["entity"]
        for g in catalogue["grants"]
        if g["persona"] == persona and g["product"] == product and g["access"] == AGGREGATE
    )


def _columns_of(schema: Schema, table: str) -> dict[str, str]:
    if table not in schema:
        raise CompileError(f"the source has no table {table}")
    return dict(schema[table])


def compile_persona(
    catalogue: Mapping[str, Any],
    columns: Mapping[str, Any],
    aggregates: Mapping[str, Any],
    purposes: Mapping[str, Any],
    persona: str,
    schema: Schema,
) -> Plan:
    who = identity(catalogue, persona)
    mine = [g for g in catalogue["grants"] if g["persona"] == persona]
    for grant in mine:
        if grant["access"] not in ACCESSES:
            raise CompileError(f"{persona}: no rule for the access {grant['access']!r}")
    minimum = aggregates["minimum_group"]
    if not isinstance(minimum, int) or isinstance(minimum, bool) or minimum < 2:
        raise CompileError(f"the minimum group must be a whole number of two or more: {minimum!r}")
    apart = aggregates["minimum_entities"]
    if not isinstance(apart, int) or isinstance(apart, bool) or apart < 1:
        raise CompileError(f"the minimum entities must be a whole number of one or more: {apart!r}")
    per_entity = {p for p, e in aggregates["products"].items() if e.get("entity_rows") is True}
    known = frozenset(
        {e for entities in who.reads.values() if entities for e in entities}
        | {
            g["entity"]
            for g in mine
            if g["access"] == AGGREGATE and g["product"] in per_entity and "entity" in g
        }
    )
    tables_of = {p["id"]: list(p.get("tables", [])) for p in catalogue["data_products"]}
    rules = column_rules(columns, persona)
    for product, tagged in rules.items():
        for column in tagged:
            table, _, name = column.partition(".")
            if not tables_of.get(product):
                continue  # no table built yet: the tag waits for it
            if table not in tables_of[product]:
                raise CompileError(f"{product} {column}: {table} is not a table of {product}")
            if name not in _columns_of(schema, table):
                raise CompileError(f"{product}: the source table {table} has no {name}")
    plan: list[Rows | Aggregate] = []
    aggregated = sorted({g["product"] for g in mine if g["access"] == AGGREGATE})
    if both := [product for product in aggregated if product in who.reads]:
        raise CompileError(f"{persona} reads {both[0]} both by rows and in aggregate")
    for product in sorted(who.reads):
        for table in tables_of[product]:
            if who.reads[product] is not None and ENTITY not in _columns_of(schema, table):
                raise CompileError(f"{product} is entity-scoped but {table} has no {ENTITY}")
    plan += _purposes(catalogue, purposes, persona, who.reads, tables_of, rules, schema)
    for product in aggregated:
        if not tables_of[product]:
            continue  # no table built yet
        entry = aggregates["products"].get(product)
        if not entry or not entry["tables"]:
            raise CompileError(f"{product}: an aggregate grant with no aggregate table")
        if not isinstance(entry["entity_rows"], bool):
            raise CompileError(f"{product}: entity_rows must be true or false")
        for view in entry["tables"]:
            if view["from"] not in tables_of[product]:
                raise CompileError(f"{view['name']}: {view['from']} is not a table of {product}")
            source = _columns_of(schema, view["from"])
            units = view["units"]
            count = "count_distinct" if "count_distinct" in units else "max"
            if count not in units or set(units) != {"name", count}:
                raise CompileError(f"{view['name']}: units count no column it knows: {units}")
            group_by = list(view["group_by"])
            sums = list(view["sum"])
            if entry["entity_rows"]:
                group_by += view["entity_group_by"]
                sums += view.get("entity_sum", [])
            elif ENTITY in group_by:
                raise CompileError(f"{view['name']}: all-entity figures grouped by {ENTITY}")
            shown = [*group_by, *sums]
            over = view.get("one_count_over")
            if over is not None and over not in group_by:
                raise CompileError(f"{view['name']}: one_count_over {over} is not grouped by")
            if units["name"] in shown or len(shown) != len(set(shown)):
                raise CompileError(f"{view['name']}: a column is shown twice: {shown}")
            for name in [*shown, units[count]]:
                if name not in source:
                    raise CompileError(f"{view['name']}: {view['from']} has no column {name}")
            personal = {
                name
                for table, _, name in (c.partition(".") for c in rules.get(product, {}))
                if table == view["from"]
            }
            if personal & set(shown):
                raise CompileError(f"{view['name']} shows a tagged column: {sorted(personal)}")
            entities = _entities(catalogue, persona, product)
            if entities is not None and ENTITY not in source:
                raise CompileError(f"{product} is entity-scoped but {view['from']} has no {ENTITY}")
            if not entry["entity_rows"] and ENTITY not in source:
                raise CompileError(f"{view['name']}: {view['from']} has no {ENTITY} to keep apart")
            plan.append(
                Aggregate(
                    view["name"],
                    view["from"],
                    entities,
                    tuple(group_by),
                    tuple(sums),
                    units["name"],
                    count,
                    units[count],
                    minimum,
                    None if entry["entity_rows"] else known,
                    0 if entry["entity_rows"] else apart,
                    over,
                )
            )
    names = [t.name for t in plan]
    if len(names) != len(set(names)):
        raise CompileError(f"{persona}: two tables share a name: {sorted(names)}")
    return Plan(persona, tuple(plan))


def masked(column: Column) -> str:
    """The column as the persona reads it; hash is Base64 of SHA-256, so equal values still join."""
    name = quote(column.name)
    digest = f"to_base64(unhex(sha256({name})))"
    if column.rule == "clear":
        return name
    if column.rule == "hash":
        return digest
    if column.rule == "last-four":
        return f"case when length({name}) > 4 then 'XXXXX' || right({name}, 4) else {digest} end"
    if column.rule == "nullify":
        return f"cast(null as {column.type})"
    raise CompileError(f"{column.name}: no masking rule {column.rule!r}")


def _where(entities: frozenset[str] | None) -> str:
    if entities is None:
        return ""
    # An empty set of entities still compiles, to no rows.
    listed = ", ".join(literal(e) for e in sorted(entities)) or "null"
    return f" where {quote(ENTITY)} in ({listed})"


def _kept(table: Aggregate) -> str:
    of = quote(table.units_of)
    count = "count(distinct {})" if table.count == "count_distinct" else "max({})"
    if table.known is None:
        return f"{count.format(of)} >= {table.minimum}"
    # Only rows of entities the persona reads in no product count; CASE stands in for FILTER.
    entity = quote(ENTITY)
    if table.known:
        other = f"{entity} not in ({', '.join(literal(e) for e in sorted(table.known))})"
        of, entity = (f"case when {other} then {c} end" for c in (of, entity))
    return (
        f"{count.format(of)} >= {table.minimum}"
        f" and count(distinct {entity}) >= {table.minimum_entities}"
    )


def statements(plan: Plan) -> list[str]:
    sql: list[str] = []
    for table in plan.tables:
        if isinstance(table, Rows):
            sql.append(f"create schema if not exists {quote(table.purpose)}")
            listed = ", ".join(f"{masked(c)} as {quote(c.name)}" for c in table.columns)
            source = f"{SOURCE}.main.{quote(table.table)}"
            sql.append(
                f"create table {quote(table.purpose)}.{quote(table.table)}"  # noqa: S608
                f" as select {listed} from {source}{_where(table.entities)}"
            )
        else:
            of = quote(table.units_of)
            units = f"count(distinct {of})" if table.count == "count_distinct" else f"max({of})"
            keys = ", ".join(quote(c) for c in table.group_by)
            sums = "".join(f", sum({quote(c)}) as {quote(c)}" for c in table.sums)
            source = f"{SOURCE}.main.{quote(table.source)}"
            grouped = (
                f"select {keys}{sums}, {units} as {quote(table.units)}"  # noqa: S608
                f" from {source}{_where(table.entities)} group by {keys} having {_kept(table)}"
            )
            if table.one_count_over is not None:
                grouped = one_count(
                    grouped, table.group_by, table.sums, table.units, table.one_count_over, quote
                )
            sql.append(f"create table {quote(table.name)} as {grouped}")
    return sql


def one_count(
    grouped: str,
    keys: Sequence[str],
    sums: Sequence[str],
    units: str,
    over: str,
    name: Callable[[str], str] = str,
) -> str:
    """Each series' groups at its most frequent unit count only, the smallest on a tie: two
    shown groups of one series then hold as many units, so neither differences out one unit."""
    series = ", ".join(name(c) for c in keys if c != over) or "null"
    shown = ", ".join(name(c) for c in (*keys, *sums, units))
    units = name(units)
    return (
        f"select {shown} from (select *, first_value({units}) over (partition by {series}"  # noqa: S608
        f" order by times desc, {units}) as usual from (select *, count(*) over"
        f" (partition by {series}, {units}) as times from ({grouped}) as grouped) as counted)"
        f" as ranked where {units} = usual"
    )


def materialise(plan: Plan, warehouse: Path, directory: Path) -> Path:
    """Build `<persona>.duckdb` in `directory`, each table from its final select."""
    database = directory / f"{plan.persona}.duckdb"
    if database.exists():
        raise FileExistsError(database)
    with duckdb.connect(str(database)) as build:
        # DuckDB renames a reserved file stem (`system` opens as `system_db`), so check the catalog.
        (catalog,) = build.execute("select system.main.current_database()").fetchone() or ("",)
        if catalog != plan.persona or plan.persona == SOURCE:
            raise ReservedPersonaError(
                f"{plan.persona} cannot name a DuckDB catalog: it is reserved or used by the build"
            )
        build.execute(f"attach {literal(str(warehouse))} as {SOURCE} (read_only)")
        for statement in statements(plan):
            build.execute(statement)
        build.execute(f"detach {SOURCE}")
        build.execute("checkpoint")
    return database


def connect(database: Path) -> duckdb.DuckDBPyConnection:
    return duckdb.connect(
        str(database),
        read_only=True,
        config={
            "enable_external_access": False,
            "autoload_known_extensions": False,
            "autoinstall_known_extensions": False,
            "lock_configuration": True,
        },
    )


def open_persona(
    catalogue: Mapping[str, Any],
    columns: Mapping[str, Any],
    aggregates: Mapping[str, Any],
    purposes: Mapping[str, Any],
    persona: str,
    warehouse: Path,
    directory: Path,
) -> duckdb.DuckDBPyConnection:
    plan = compile_persona(
        catalogue, columns, aggregates, purposes, persona, source_schema(warehouse)
    )
    return connect(materialise(plan, warehouse, directory))
