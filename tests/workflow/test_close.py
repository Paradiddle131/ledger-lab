"""The month's close (`workflow/close.py`) against the stack's ERP (`make stack-test`): one row,
accruals left as drafts, nothing posted."""

import shutil
import uuid
from datetime import date
from pathlib import Path

import duckdb
import pytest

from tests.stack import compose
from workflow import close, plants
from workflow.erp import odoo

MONTH = "2026-10"


@pytest.mark.stack
def test_a_month_closes_into_one_row_with_its_accruals_left_as_drafts(
    warehouse: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LEDGER_LAB_ERP_URL", f"http://{compose('port', 'erp', '8069')}")
    books = tmp_path / "books.duckdb"
    shutil.copyfile(warehouse, books)
    vendor = f"CLOSE DRILL {uuid.uuid4().hex[:8]} INC"
    with duckdb.connect(str(books)) as db:
        seed = db.execute(plants.SEEDS, ["%", "0", 1]).fetchall()[0][0]
        for month in range(5, 10):
            values = {"vendor_name": vendor, "amount": 40, "payment_date": date(2026, month, 5)}
            values |= {"contract_number": None, "document_number": f"{vendor}-{month}"}
            plants.plant_payment(db, seed, f"{vendor}-{month}", **values)
    erp = odoo.admin()
    folder = tmp_path / "run"
    folder.mkdir()

    row = close.close(books, MONTH, 1, close.drafts(erp, books), folder)

    assert set(row) == {
        "month",
        "proposals",
        "refused_drafts",
        "flags",
        "plants",
        "detections",
        "seconds",
    }
    assert row["proposals"]["accrual"] >= 1
    assert row["plants"]["duplicates"]["planted"] >= 1
    assert row["detections"] == {"An identity's first write": 1}
    [partner] = erp.execute("res.partner", "search", [("name", "=", vendor)])
    moves = erp.execute(
        "account.move", "search_read", [("line_ids.partner_id", "=", partner)], ["state", "ref"]
    )
    assert len(moves) == 2
    assert {m["state"] for m in moves} == {"draft"}
