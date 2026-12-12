"""The City's tables at landing: each served CSV checked, scrubbed and written as text Parquet.

`land_all` scrubs one publisher's tables together.
"""

import csv
import io
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path

import duckdb

from ingest.entities import Register
from ingest.individuals import identifier_hasher, introduces_a_person, pseudonymiser
from ingest.scrub import HashedNames, parquet_from_csv


class TableError(ValueError):
    """Raised when the served file is not the table its step knows."""


@dataclass(frozen=True)
class Table:
    columns: tuple[str, ...]
    name: str
    identifier: str | None = None
    # What describes or locates the payee; blanked when hashed.
    personal: tuple[str, ...] = ()
    dropped: tuple[str, ...] = ()
    # Blanked when hashed or a person marker.
    descriptions: tuple[str, ...] = ()
    # A voucher pays several payees: once a hashed payee carries one, it is hashed on every row.
    identifier_shared: bool = False
    # Identifier values that name no one, left as served.
    kept: frozenset[str] = frozenset()
    # Raises with the column name, never the value.
    check: Callable[[dict[str, str]], None] = field(default=lambda row: None)

    @property
    def landed(self) -> tuple[str, ...]:
        return tuple(c for c in self.columns if c not in self.dropped)


def scrub(
    tables: list[tuple[list[dict[str, str]], Table]],
    register: Register,
    env: Mapping[str, str] | None,
) -> None:
    """Scrub every row in place; a name is hashed in every table or none."""
    names = {row[table.name] for rows, table in tables for row in rows}
    hide, as_id = pseudonymiser(env, register.vouched(names)), identifier_hasher(env)
    hidden = {n: h for n in names if (h := hide(n or None)) not in (n, None)}
    found = HashedNames(hidden)
    for rows, table in tables:
        ident = table.identifier
        shared = {r[ident] for r in rows if ident and r[table.name] in hidden} - {""} - table.kept
        for row in rows:
            for column in table.dropped:
                del row[column]
            if (
                ident
                and row[ident] in shared
                and (table.identifier_shared or row[table.name] in hidden)
            ):
                row[ident] = as_id(row[ident])
            if row[table.name] in hidden:
                row[table.name] = hidden[row[table.name]]
                for column in table.personal:
                    row[column] = ""
            for column in table.descriptions:
                cell = row[column]
                if cell and (introduces_a_person(cell) or found.in_any_order(cell)):
                    row[column] = ""


def land_all(
    served: Mapping[str, tuple[bytes, Table]],
    env: Mapping[str, str] | None = None,
    register: Register | None = None,
) -> dict[str, bytes]:
    """Each verified CSV as text Parquet, scrubbed across the tables together."""
    pseudonymiser(env)  # refuses before any row is read
    register = Register.landed() if register is None else register
    read = {}
    for name, (raw, table) in served.items():
        reader = csv.DictReader(io.StringIO(raw.decode("utf-8"), newline=""))
        if tuple(reader.fieldnames or ()) != table.columns:
            raise TableError(f"{name}: the served columns differ from the table's")
        rows = list(reader)
        for row in rows:
            table.check(row)
        read[name] = (rows, table)
    scrub(list(read.values()), register, env)
    landed = {}
    for name, (rows, table) in read.items():
        out = io.StringIO()
        writer = csv.DictWriter(out, table.landed)
        writer.writeheader()
        writer.writerows(rows)
        landed[name] = parquet_from_csv(out.getvalue(), all_varchar=True)
    return landed


def counter(path: Path) -> tuple[duckdb.DuckDBPyConnection, Callable[[str], int]]:
    """The landed file as view `t`, and a one-number query function."""
    con = duckdb.connect()
    con.read_parquet(str(path)).create_view("t")

    def one(sql: str) -> int:
        row = con.execute(sql).fetchone()
        if row is None or row[0] is None:
            raise TableError(f"no answer from {sql!r}")
        return int(row[0])

    return con, one
