"""Every column a persona reads that holds a person's keyed hash carries a policy tag.

A classifier finds no name in a hash, so the check keys on the hashes' own prefixes
(`ingest/individuals.py`): a column holding one is a person's, whatever its name.
"""

from collections.abc import Callable
from typing import Any

import duckdb

from access.compile import quote

HASHED = "(person|id):[0-9a-f]{64}"


def untagged(db: duckdb.DuckDBPyConnection, tagged: set[str]) -> list[str]:
    """Each `<table>.<column>` `db` exposes that holds a hashed value and is not in `tagged`."""
    found = db.execute(
        "select database_name, schema_name, table_name, column_name from duckdb_columns()"
        " where data_type = 'VARCHAR' and not internal"
    ).fetchall()
    return [
        f"{table}.{column}"
        for catalog, schema, table, column in found
        if f"{table}.{column}" not in tagged
        and db.execute(
            f"select count(*) from {quote(catalog)}.{quote(schema)}.{quote(table)}"  # noqa: S608
            f" where regexp_full_match({quote(column)}, ?)",
            [HASHED],
        ).fetchone()
        != (0,)
    ]


def tagged_columns(columns: dict[str, Any]) -> set[str]:
    return {c for entry in columns["products"].values() for c in entry.get("columns", {})}


def test_no_persona_reads_a_hashed_person_in_an_untagged_column(
    access: dict[str, Any],
    columns: dict[str, Any],
    as_persona: Callable[[str], duckdb.DuckDBPyConnection],
) -> None:
    tagged = tagged_columns(columns)
    found = {p["id"]: untagged(as_persona(p["id"]), tagged) for p in access["personas"]}
    assert {p: f for p, f in found.items() if f} == {}


def test_a_planted_untagged_column_holding_a_hash_is_found() -> None:
    with duckdb.connect() as db:
        db.execute("create table payments (vendor_name varchar, payee varchar, memo varchar)")
        db.execute(
            "insert into payments values (?, ?, 'paid'), ('a company', 'another company', 'paid')",
            ["person:" + "a" * 64, "id:" + "b" * 64],
        )
        assert untagged(db, {"payments.vendor_name"}) == ["payments.payee"]
