"""The month's close (`workflow/close.py`): its row, and its ERP drafts on the stack."""

import shutil
import uuid
from datetime import date
from pathlib import Path

import duckdb
import pytest

from tests.stack import compose
from tests.workflow.test_engine import RUN_KEY
from workflow import close, plants
from workflow.erp import odoo

MONTH = "2026-10"


def with_series(warehouse: Path, folder: Path) -> tuple[Path, str]:
    books = folder / "books.duckdb"
    shutil.copyfile(warehouse, books)
    vendor = f"CLOSE DRILL {uuid.uuid4().hex[:8]} INC"
    with duckdb.connect(str(books)) as db:
        seed = db.execute(plants.SEEDS, ["%", "0", 1]).fetchall()[0][0]
        for month in range(5, 10):
            values = {"vendor_name": vendor, "amount": 40, "payment_date": date(2026, month, 5)}
            values |= {"contract_number": None, "document_number": f"{vendor}-{month}"}
            plants.plant_payment(db, seed, f"{vendor}-{month}", **values)
        # Seeds for every shape; keys sort before a plant's, as the later key is flagged.
        for day in range(5, 9):
            values = {"vendor_name": f"SEED {day} LLC", "amount": 1000 + day}
            values |= {"payment_date": date(2025, 1, day), "document_number": f"SEED{day}"}
            plants.plant_payment(db, seed, f"{day:032x}", **values)
    return books, vendor


def test_a_month_closes_into_one_row_counting_only_its_own_proposals_and_drafting_no_unbound_one(
    warehouse: Path, tmp_path: Path
) -> None:
    books, _ = with_series(warehouse, tmp_path)
    folder = tmp_path / "run"
    folder.mkdir()
    row = close.close(books, "2025-01", 1, {}, folder, RUN_KEY)
    planted = row["plants"]
    assert planted["duplicates"]["planted"] == len(plants.DUPLICATE_SHAPES)
    assert planted["duplicates"]["found"] == len(plants.DUPLICATE_SHAPES) - 1
    assert planted["over_award"] == {"planted": 1, "found": 1, "missed": 0}
    assert row["proposals"]["hold_duplicate_payment"] >= planted["duplicates"]["found"]
    assert row["refused_drafts"] == {f"{k}: LookupError": n for k, n in row["proposals"].items()}


@pytest.mark.stack
def test_a_month_closes_into_one_row_with_its_accruals_left_as_drafts(
    warehouse: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LEDGER_LAB_ERP_URL", f"http://{compose('port', 'erp', '8069')}")
    books, vendor = with_series(warehouse, tmp_path)
    erp = odoo.admin()
    folder = tmp_path / "run"
    folder.mkdir()

    row = close.close(books, MONTH, 1, close.drafts(erp, books), folder, RUN_KEY)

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
