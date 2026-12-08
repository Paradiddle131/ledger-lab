"""The ECB's euro reference rates: the step that lands them as Parquet.

Any other series is refused.
"""

import csv
import io
import re
import tempfile
from datetime import date
from decimal import Decimal
from pathlib import Path

import duckdb

COLUMNS: tuple[str, ...] = (
    "KEY",
    "FREQ",
    "CURRENCY",
    "CURRENCY_DENOM",
    "EXR_TYPE",
    "EXR_SUFFIX",
    "TIME_PERIOD",
    "OBS_VALUE",
)
# Daily euro reference rates: frequency, denominator, type, suffix.
SERIES = ("D", "EUR", "SP00", "A")
DECIMAL = re.compile(r"[0-9]+(?:\.[0-9]+)?")


class RatesError(ValueError):
    """Raised when the file is not the daily euro reference rates."""


def _rate(row: list[str]) -> tuple[str, str, str]:
    """A served row as (date, currency, rate)."""
    if len(row) != len(COLUMNS):
        raise RatesError("a row has a different number of fields than the columns")
    _key, freq, currency, denominator, kind, suffix, day, value = row
    if (freq, denominator, kind, suffix) != SERIES:
        raise RatesError("a row is not a daily ECB reference rate against the euro")
    try:
        date.fromisoformat(day)
    except ValueError:
        raise RatesError("a row's date is not a date") from None
    if not DECIMAL.fullmatch(value) or Decimal(value) <= 0:
        raise RatesError("a rate is not a positive decimal")
    return day, currency, value


def step(raw: bytes) -> bytes:
    """The verified CSV as Parquet, one row per date and currency."""
    reader = csv.reader(io.StringIO(raw.decode("utf-8"), newline=""))
    if tuple(next(reader, ())) != COLUMNS:
        raise RatesError("the served columns differ from the reference rates'")
    rates: dict[tuple[str, str], str] = {}
    for row in reader:
        day, currency, value = _rate(row)
        if (day, currency) in rates:
            raise RatesError("a date and currency has more than one rate")
        rates[day, currency] = value
    if not rates:
        raise RatesError("the served file holds no rate")
    with tempfile.TemporaryDirectory() as work:
        parquet = Path(work, "rates.parquet")
        con = duckdb.connect()
        con.execute("CREATE TABLE rates (date VARCHAR, currency VARCHAR, rate VARCHAR)")
        con.executemany(
            "INSERT INTO rates VALUES (?, ?, ?)", [(d, c, v) for (d, c), v in rates.items()]
        )
        con.sql("SELECT * FROM rates ORDER BY currency, date").write_parquet(str(parquet))
        con.close()
        return parquet.read_bytes()
