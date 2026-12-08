"""The City of Chicago's contracts as they land, and the profile of their mess.

`TABLE` hashes a person-vendor and its id, and drops street addresses.
"""

from pathlib import Path
from typing import TypedDict

from ingest.chicago.table import Table, counter

COLUMNS: tuple[str, ...] = (
    "purchase_order_description",
    "purchase_order_contract_number",
    "revision_number",
    "specification_number",
    "contract_type",
    "start_date",
    "end_date",
    "approval_date",
    "department",
    "vendor_name",
    "vendor_id",
    "address_1",
    "address_2",
    "city",
    "state",
    "zip",
    "award_amount",
    "procurement_type",
    "contract_pdf",
)
TABLE = Table(
    COLUMNS,
    name="vendor_name",
    identifier="vendor_id",
    personal=("purchase_order_description", "zip", "contract_pdf"),
    dropped=("address_1", "address_2"),
    descriptions=("purchase_order_description",),
)


HASHED = "vendor_name LIKE 'person:%'"


class Profile(TypedDict):
    rows: int
    contracts: int
    contracts_with_several_rows: int
    most_rows_for_one_contract: int
    negative_awards: int
    non_numeric_revisions: int
    vendors_hashed: int
    hashed_rows: int
    order_number_formats: dict[str, int]


def profile(path: Path) -> Profile:
    con, one = counter(path)
    shapes = con.execute(
        "SELECT regexp_replace(regexp_replace(purchase_order_contract_number, '[0-9]', '9', 'g'),"
        " '[A-Za-z]', 'A', 'g') AS shape, count(*) AS n FROM t GROUP BY shape ORDER BY n DESC"
    ).fetchall()
    return Profile(
        rows=one("SELECT count(*) FROM t"),
        contracts=one("SELECT count(DISTINCT purchase_order_contract_number) FROM t"),
        contracts_with_several_rows=one(
            "SELECT count(*) FROM (SELECT 1 FROM t GROUP BY purchase_order_contract_number"
            " HAVING count(*) > 1)"
        ),
        most_rows_for_one_contract=one(
            "SELECT max(n) FROM"
            " (SELECT count(*) AS n FROM t GROUP BY purchase_order_contract_number)"
        ),
        negative_awards=one(
            "SELECT count(*) FROM t WHERE TRY_CAST(award_amount AS DECIMAL(18, 2)) < 0"
        ),
        non_numeric_revisions=one(
            "SELECT count(*) FROM t WHERE TRY_CAST(revision_number AS INTEGER) IS NULL"
        ),
        vendors_hashed=one(
            "SELECT count(DISTINCT vendor_name) FROM t WHERE vendor_name LIKE 'person:%'"
        ),
        hashed_rows=one(f"SELECT count(*) FROM t WHERE {HASHED}"),  # noqa: S608
        order_number_formats={str(k): int(v) for k, v in shapes},
    )
