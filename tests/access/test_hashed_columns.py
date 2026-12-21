"""Every column a persona reads that holds a person's keyed hash carries a policy tag.

A classifier finds no name in a hash, so the check keys on the hashes' own prefixes
(`ingest/individuals.py`): a column holding one is a person's, whatever its name.
"""

from collections.abc import Callable
from pathlib import Path
from typing import Any

import duckdb
import pytest

from access.compile import open_persona, quote
from tests.access.test_compile import LANDED_SOURCES
from tests.conftest import landed_file

HASHED = "(person|id):[0-9a-f]{64}"


def untagged(db: duckdb.DuckDBPyConnection, tagged: set[str]) -> list[str]:
    """Each `<table>.<column>` `db` exposes that holds a hashed value, anywhere in it, and is not
    in `tagged`."""
    found = db.execute(
        "select database_name, schema_name, table_name, column_name from duckdb_columns()"
        " where not internal"
    ).fetchall()
    return [
        f"{table}.{column}"
        for catalog, schema, table, column in found
        if f"{table}.{column}" not in tagged
        and db.execute(
            f"select count(*) from {quote(catalog)}.{quote(schema)}.{quote(table)}"  # noqa: S608
            f" where regexp_matches(cast({quote(column)} as varchar), ?)",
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


@pytest.fixture(scope="module")
def landed_warehouse(tmp_path_factory: pytest.TempPathFactory) -> Path:
    from ingest.fetch import landing_path
    from tests.models.dbt_build import built

    for name in LANDED_SOURCES:
        landed_file(name)
    landing = landing_path().resolve()
    return built(tmp_path_factory.mktemp("dbt-landed"), "landed", landing).database


@pytest.mark.landed
def test_no_persona_reads_a_hashed_person_in_an_untagged_column_of_the_landed_build(
    access: dict[str, Any],
    columns: dict[str, Any],
    aggregates: dict[str, Any],
    purposes: dict[str, Any],
    landed_warehouse: Path,
    tmp_path: Path,
) -> None:
    tagged, found = tagged_columns(columns), {}
    for p in access["personas"]:
        folder = tmp_path / p["id"]
        folder.mkdir()
        args = (access, columns, aggregates, purposes, p["id"], landed_warehouse, folder)
        with open_persona(*args) as db:
            found[p["id"]] = untagged(db, tagged)
    assert {p: f for p, f in found.items() if f} == {}


def test_a_planted_untagged_column_holding_a_hash_is_found() -> None:
    hashed = "person:" + "a" * 64
    with duckdb.connect() as db:
        db.execute(
            "create table payments (vendor_name varchar, payee varchar, memo varchar,"
            " payees varchar[], amount bigint)"
        )
        db.execute(
            "insert into payments values (?, ?, ?, [?], 1),"
            " ('a company', 'another company', 'paid', ['a company'], 2)",
            [hashed, "id:" + "b" * 64, f"paid to {hashed} in June", hashed],
        )
        found = untagged(db, {"payments.vendor_name"})
        assert found == ["payments.payee", "payments.memo", "payments.payees"]
