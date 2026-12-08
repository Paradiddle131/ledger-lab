"""The Dutch central government's budget statements: the step that lands them.

`step` lands each served year as Parquet, amounts in thousands of euros (`UNIT`).
"""

import csv
import io
import re
import tempfile
from pathlib import Path
from typing import TypedDict

import duckdb

KEYS: tuple[str, ...] = (
    "Begrotingsjaar",
    "VUO",
    "HoofdstukRomeins",
    "Hoofdstuknaam",
    "Artikelnummer",
    "Artikelnaam",
)
MOMENTS: tuple[str, ...] = ("StandOWB", "StandO1", "StandSBS", "StandO2", "Realisatie")
COLUMNS: tuple[str, ...] = (*KEYS, *MOMENTS)
LANDED: dict[str, str] = {
    "source_row": "BIGINT",
    **{k: "VARCHAR" for k in (*KEYS, "moment", "amount", "unit")},
}
UNIT = "EUR thousand"
YEAR = re.compile(r"[0-9]{4}")


class Profile(TypedDict):
    rows: int
    articles_on_several_rows: int


class BudgetError(ValueError):
    """Raised when the served file is not the budget statements."""


def step(raw: bytes) -> bytes:
    reader = csv.reader(io.StringIO(raw.decode("utf-8"), newline=""), delimiter=";")
    if tuple(next(reader, ())) != COLUMNS:
        raise BudgetError("the served columns differ from the budget statements'")
    with tempfile.TemporaryDirectory() as work:
        long, parquet = Path(work, "budget.csv"), Path(work, "budget.parquet")
        with long.open("w", newline="") as out:
            writer = csv.writer(out, quoting=csv.QUOTE_ALL)
            writer.writerow(LANDED)
            for position, served in enumerate(reader, 1):
                if len(served) != len(COLUMNS):
                    raise BudgetError(f"served row {position} has {len(served)} fields")
                row = dict(zip(COLUMNS, served, strict=True))
                if not YEAR.fullmatch(row["Begrotingsjaar"]):
                    raise BudgetError(f"served row {position} has a year that is not four digits")
                keys = [row[k] for k in KEYS]
                for moment in MOMENTS:
                    writer.writerow([position, *keys, moment, row[moment], UNIT])
        # Quoted fields are never null, so a blank stays empty text.
        duckdb.read_csv(
            str(long),
            header=True,
            sep=",",
            quotechar='"',
            escapechar='"',
            dtype=LANDED,
            allow_quoted_nulls=False,
        ).write_parquet(str(parquet))
        return parquet.read_bytes()


def profile(path: Path) -> Profile:
    con = duckdb.connect()
    con.read_parquet(str(path)).create_view("b")

    def first_row(sql: str) -> tuple[object, ...]:
        row = con.execute(sql).fetchone()
        if row is None:
            raise BudgetError(f"no answer from {sql!r}")
        return row

    def one(sql: str) -> int:
        return int(str(first_row(sql)[0]))

    return Profile(
        rows=one("SELECT count(*) FROM b"),
        articles_on_several_rows=one(
            "SELECT count(*) FROM (SELECT 1 FROM b WHERE moment = 'StandOWB'"
            " GROUP BY Begrotingsjaar, VUO, HoofdstukRomeins, Artikelnummer HAVING count(*) > 1)"
        ),
    )
