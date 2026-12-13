"""Missing monthly bills (`workflow/proposals/missing_bill.py`)."""

from pathlib import Path

import duckdb

from tests.workflow.test_engine import ACCRUAL
from workflow.proposals.missing_bill import Due, due, proposal


def books(tmp_path: Path, *rows: tuple[str, str, str, bool, str | None]) -> Path:
    """Payments (vendor, amount, date, hashed, contract); only `ended` has ended."""
    warehouse = tmp_path / "books.duckdb"
    with duckdb.connect(str(warehouse)) as db:
        db.execute(
            "create table int_chicago__payments (payment_key varchar, vendor_name varchar,"
            " amount decimal(18, 2), payment_date date, contract_number varchar,"
            " vendor_is_hashed boolean, is_repeat boolean default false, department_name varchar)"
        )
        db.executemany(
            "insert into int_chicago__payments values (?, ?, ?, ?, ?, ?, false, 'V')",
            [(f"{v}-{d}", v, a, d, c, h) for v, a, d, h, c in rows],
        )
        db.execute(
            "create table int_chicago__contracts (contract_number varchar, last_ends_on date)"
        )
        db.execute(
            "insert into int_chicago__contracts select distinct contract_number,"
            " if(contract_number = 'ended', date '2026-05-31', date '2030-01-01')"
            " from int_chicago__payments where contract_number is not null"
        )
    return warehouse


def monthly(vendor: str, until: int, hashed: bool = False, contract: str | None = "open") -> list:
    return [(vendor, "40.00", f"2026-{m:02}-05", hashed, contract) for m in range(1, until + 1)]


def test_a_monthly_bill_missing_from_its_month_is_due_with_the_bills_it_rests_on(
    tmp_path: Path,
) -> None:
    warehouse = books(
        tmp_path,
        *monthly("Missing", 5),
        *monthly("Billed", 6),
        *monthly("Repriced", 5),
        ("Repriced", "42.00", "2026-06-05", False, "open"),
        *monthly("Hashed", 5, hashed=True),
        *monthly("Ended", 5, contract="ended"),
        *monthly("No contract", 5, contract=None),
        ("Other amount", "40.00", "2026-06-05", False, "open"),
        *monthly("Other amount", 5)[:-1],
        ("Other amount", "41.00", "2026-05-05", False, "open"),
    )
    found = due(warehouse, "2026-06")
    assert [d.vendor for d in found] == ["Missing", "No contract"]
    bills = ("Missing-2026-03-05", "Missing-2026-04-05", "Missing-2026-05-05")
    assert found[0] == Due("Missing", "40", "2026-06", bills)
    assert due(warehouse, "2026-08") == []


def test_its_proposal_carries_the_vendor_and_the_cited_bills(tmp_path: Path) -> None:
    found = Due("Missing", "40", "2026-06", ("a", "b", "c"))
    asked = proposal(found, ACCRUAL["requester"])
    assert (asked["kind"], asked["month"], asked["amount"]) == ("accrual", "2026-06", "40")
    assert (asked["vendor"], asked["bills"]) == ("Missing", ["a", "b", "c"])
    assert asked["description"].endswith("usual bills a, b, c")
