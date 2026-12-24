"""The month's close (`workflow/close.py`): its row, and its ERP drafts on the stack."""

import shutil
import uuid
from collections.abc import Mapping
from datetime import date
from pathlib import Path
from typing import Any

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
    with duckdb.connect(str(books)) as db:
        seed = db.execute(plants.SEEDS, ["2025-01", "0", 1]).fetchone()
        assert seed is not None
        plants.plant_duplicate(db, plants.DUPLICATE_SHAPES[0], seed)
    folder = tmp_path / "run"
    folder.mkdir()
    row = close.close(books, "2025-01", 1, {}, folder, RUN_KEY)
    planted = row["plants"]
    assert planted["duplicates"]["planted"] == len(plants.DUPLICATE_SHAPES)
    assert planted["duplicates"]["found"] == len(plants.DUPLICATE_SHAPES) - 1
    assert planted["over_award"] == {"planted": 1, "found": 1, "missed": 0}
    assert row["proposals"]["hold_duplicate_payment"] == 1  # the books' own, none planted since
    assert row["refused_drafts"] == {f"{k}: LookupError": n for k, n in row["proposals"].items()}


class Drafts:
    """An accrual ledger that keeps the vendors it was asked to draft for."""

    def __init__(self) -> None:
        self.vendors: list[str] = []

    def draft(self, run: str, proposal: Mapping[str, Any]) -> str:
        self.vendors.append(proposal["vendor"])
        return run

    def rebuild(self, asked: Mapping[str, Any], draft: str) -> dict[str, Any]:
        return dict(asked)

    def post(self, draft: str) -> None:
        raise AssertionError("a close posts nothing")


def test_a_bill_the_close_removes_to_test_itself_is_never_accrued(
    warehouse: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    books, vendor = with_series(warehouse, tmp_path)
    billed = f"{vendor} BILLED"
    with duckdb.connect(str(books)) as db:
        seed = db.execute(plants.SEEDS, ["%", "0", 1]).fetchall()[0][0]
        for month in range(4, 11):
            values = {"vendor_name": billed, "amount": 70, "payment_date": date(2026, month, 5)}
            values |= {"contract_number": None, "document_number": f"{billed}-{month}"}
            plants.plant_payment(db, seed, f"{billed}-{month}", **values)
    monkeypatch.setattr(close.odoo, "admin", lambda: None)
    monkeypatch.setattr(close.post, "vendors", lambda erp, names: None)
    ledger, folder = Drafts(), tmp_path / "run"
    folder.mkdir()
    row = close.close(books, MONTH, 1, {"accrual": ledger}, folder, RUN_KEY)
    assert row["plants"]["missing_bill"] == {"planted": 1, "found": 1, "missed": 0}
    assert vendor in ledger.vendors and billed not in ledger.vendors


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
