"""Posting a fiscal year of Chicago's payments (`workflow/erp/post.py`) into the stack's ERP."""

from dataclasses import replace
from decimal import Decimal
from pathlib import Path

import pytest

from tests.models.dbt_build import Build
from tests.stack import compose
from workflow.erp import odoo, post

YEAR = 2026


@pytest.fixture
def erp(monkeypatch: pytest.MonkeyPatch) -> odoo.Odoo:
    monkeypatch.setenv("LEDGER_LAB_ERP_URL", f"http://{compose('port', 'erp', '8069')}")
    return odoo.admin()


@pytest.mark.stack
def test_a_year_posts_once_as_balanced_paid_bills_one_per_row(erp: odoo.Odoo, build: Build) -> None:
    source = post.rows(build.database, "chicago", YEAR)
    assert source
    # The sample's year has no refund: one is added so the in_refund path runs.
    first = source[0]
    source.append(replace(first, payment_key=f"{first.payment_key}-r", amount=Decimal("-1.25")))
    post.post(erp, source)
    assert post.post(erp, source) == post.Posted(0, 0, 0)
    keys = [r.payment_key for r in source]
    fields = ["payment_reference", "ref", "state", "payment_state", "partner_id", "amount_total"]
    domain = [("payment_reference", "in", keys), ("move_type", "in", post.BILL_TYPES)]
    bills = erp.execute("account.move", "search_read", domain, fields=fields)
    assert sorted(b["payment_reference"] for b in bills) == sorted(keys)
    by_key = {b["payment_reference"]: b for b in bills}
    for row in source:
        posted = by_key[row.payment_key]
        assert (posted["ref"] or None, posted["partner_id"][1]) == (
            row.document_number,
            row.vendor_name,
        )
        assert Decimal(str(posted["amount_total"])) == abs(row.amount)
        assert posted["state"] == "posted"
        assert posted["payment_state"] in ("paid", "in_payment")
    ids = [b["id"] for b in bills]
    payments = erp.execute(
        "account.payment",
        "search_read",
        [("reconciled_bill_ids", "in", ids)],
        fields=["move_id", "state"],
    )
    assert len(payments) == len(bills)
    moves = ids + [p["move_id"][0] for p in payments]
    fields = ["move_id", "debit", "credit"]
    lines = erp.execute(
        "account.move.line", "search_read", [("move_id", "in", moves)], fields=fields
    )
    assert {x["move_id"][0] for x in lines} == set(moves)
    assert round(sum(x["debit"] for x in lines), 2) == round(sum(x["credit"] for x in lines), 2)


def test_only_chicagos_books_are_kept(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="chicago's books only"):
        post.rows(tmp_path / "none.duckdb", "uk-transport", YEAR)


def test_a_year_with_no_rows_fails(build: Build, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LEDGER_LAB_DUCKDB_PATH", str(build.database))
    with pytest.raises(SystemExit, match="no chicago rows in fiscal 1999"):
        post.main(["--entity", "chicago", "--year", "1999"])
