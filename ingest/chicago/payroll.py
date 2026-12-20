"""Chicago's payroll costing and budget appropriations, as they land.

Each employee's dataset id leaves as a keyed hash: the City's own files join it to a name.
"""

import csv
import io
import uuid
from collections.abc import Callable

import duckdb

from ingest import StepError
from ingest.individuals import identifier_hasher
from ingest.scrub import MEMORY, in_memory

PAYROLL: tuple[str, ...] = (
    "payroll_year",
    "payroll_period",
    "fund",
    "department",
    "appropriation",
    "title",
    "pay_element",
    "employee_dataset_id",
    "amount",
)
APPROPRIATIONS: tuple[str, ...] = (
    "fund_type",
    "fund_code",
    "fund_description",
    "department_number",
    "department_description",
    "appropriation_authority",
    "appropriation_authority_description",
    "appropriation_account",
    "appropriation_account_description",
    "_ordinance_amount_",
)


def _landed(
    raw: bytes, columns: tuple[str, ...], rows: Callable[[duckdb.DuckDBPyConnection], str]
) -> bytes:
    """Text Parquet of the query `rows` writes over the served CSV `t`."""
    line = raw[: raw.find(b"\n")].decode("utf-8")
    if tuple(next(csv.reader(io.StringIO(line)), ())) != columns:
        raise StepError("the served columns differ from the table's")
    work = f"/{uuid.uuid4().hex}"
    try:
        MEMORY.pipe(f"{work}/rows.csv", raw)
        con = in_memory()
        con.read_csv(f"memory://{work}/rows.csv", header=True, all_varchar=True).create_view("t")
        con.sql(rows(con)).write_parquet(f"memory://{work}/rows.parquet")
        return MEMORY.cat(f"{work}/rows.parquet")
    finally:
        if MEMORY.exists(work):
            MEMORY.rm(work, recursive=True)


def _hashed_ids(con: duckdb.DuckDBPyConnection) -> str:
    as_key = identifier_hasher()
    ids = [i for (i,) in con.execute("select distinct employee_dataset_id from t").fetchall()]
    if None in ids:
        raise StepError("a row carries no employee id")
    con.execute("create table keys (id varchar, key varchar)")
    con.executemany("insert into keys values (?, ?)", [(i, as_key(i)) for i in ids])
    return (
        "select t.* replace (keys.key as employee_dataset_id)"
        " from t join keys on t.employee_dataset_id = keys.id"
    )


def payroll_step(raw: bytes) -> bytes:
    """Every served row, its employee id replaced by its keyed hash."""
    identifier_hasher()  # refuses before any row is read
    return _landed(raw, PAYROLL, _hashed_ids)


def appropriations_step(raw: bytes) -> bytes:
    return _landed(raw, APPROPRIATIONS, lambda con: "select * from t")
