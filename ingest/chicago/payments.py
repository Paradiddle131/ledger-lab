"""The City of Chicago's payments as they land, and the profile of their mess.

A payee who may be a person leaves only as a keyed hash, and so does any voucher number they carry.
"""

import re
from pathlib import Path
from typing import TypedDict

from ingest.chicago.table import Table, TableError, counter

COLUMNS: tuple[str, ...] = (
    "voucher_number",
    "amount",
    "check_date",
    "department_name",
    "contract_number",
    "vendor_name",
)
CODES = ("voucher_number", "contract_number")
# Codes hold a digit and no space; placeholders are exceptions.
CODE = re.compile(r"\S*\d\S*")
PLACEHOLDERS = frozenset({"DV", "Multiple"})

ITEMISED = r"regexp_full_match(check_date, '\d{2}/\d{2}/\d{4}')"
ROLLED_UP = r"regexp_full_match(check_date, '\d{4}')"
HASHED = "vendor_name LIKE 'person:%'"


class Profile(TypedDict):
    rows: int
    itemised_rows: int
    rolled_up_rows: int
    rolled_up_by_year: dict[str, int]
    without_contract: int
    negative_amounts: int
    rows_hashed: int
    payees_hashed: int


def _codes_only(row: dict[str, str]) -> None:
    for column in CODES:
        value = row[column]
        if value and value not in PLACEHOLDERS and not CODE.fullmatch(value):
            raise TableError(f"a {column} is not a code")


TABLE = Table(
    COLUMNS,
    name="vendor_name",
    identifier="voucher_number",
    identifier_hashed_on_every_row=True,
    kept=PLACEHOLDERS,
    check=_codes_only,
)


def profile(path: Path) -> Profile:
    con, one = counter(path)
    years = con.execute(
        f"SELECT check_date, count(*) FROM t WHERE {ROLLED_UP} GROUP BY 1 ORDER BY 1"  # noqa: S608
    ).fetchall()
    return Profile(
        rows=one("SELECT count(*) FROM t"),
        itemised_rows=one(f"SELECT count(*) FROM t WHERE {ITEMISED}"),  # noqa: S608
        rolled_up_rows=one(f"SELECT count(*) FROM t WHERE {ROLLED_UP}"),  # noqa: S608
        rolled_up_by_year={str(y): int(n) for y, n in years},
        without_contract=one(
            "SELECT count(*) FROM t WHERE contract_number IS NULL OR contract_number = 'DV'"
        ),
        negative_amounts=one("SELECT count(*) FROM t WHERE TRY_CAST(amount AS DECIMAL(18, 2)) < 0"),
        rows_hashed=one(f"SELECT count(*) FROM t WHERE {HASHED}"),  # noqa: S608
        payees_hashed=one(f"SELECT count(DISTINCT vendor_name) FROM t WHERE {HASHED}"),  # noqa: S608
    )
