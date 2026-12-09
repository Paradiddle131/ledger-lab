"""The stack's ERP (`workflow/erp/`), read back over its API after `make stack-up PROFILE=erp`
(`make stack-test`)."""

from typing import Any

import pytest

from tests.stack import compose
from workflow.erp import identities, odoo


@pytest.fixture
def erp(monkeypatch: pytest.MonkeyPatch) -> odoo.Odoo:
    monkeypatch.setenv("LEDGER_LAB_ERP_URL", f"http://{compose('port', 'erp', '8069')}")
    return odoo.admin()


@pytest.mark.stack
def test_the_erp_keeps_chicagos_books_in_dollars_by_calendar_year(erp: odoo.Odoo) -> None:
    [company] = erp.execute(
        "res.company",
        "read",
        [1],
        fields=["name", "currency_id", "fiscalyear_last_month", "fiscalyear_last_day"],
    )
    assert (company["name"], company["currency_id"][1]) == ("City of Chicago", "USD")
    assert (company["fiscalyear_last_month"], company["fiscalyear_last_day"]) == ("12", 31)


@pytest.mark.stack
def test_the_erp_has_a_chart_of_accounts_and_purchase_and_payment_journals(
    erp: odoo.Odoo,
) -> None:
    accounts = erp.execute("account.account", "search_read", [], fields=["account_type"])
    assert {"liability_payable", "expense", "asset_cash"} <= {a["account_type"] for a in accounts}
    journals = erp.execute("account.journal", "search_read", [], fields=["type"])
    assert {"purchase", "bank"} <= {j["type"] for j in journals}


@pytest.mark.stack
def test_the_erp_admin_has_the_generated_password_not_the_default(erp: odoo.Odoo) -> None:
    with pytest.raises(PermissionError):
        odoo.Odoo(odoo.ADMIN, "admin")


def accrual(erp: odoo.Odoo) -> dict[str, Any]:
    [journal] = erp.execute("account.journal", "search", [("type", "=", "general")], limit=1)
    kinds = [("account_type", "in", ["expense", "liability_current"])]
    accounts = {
        a["account_type"]: a["id"]
        for a in erp.execute("account.account", "search_read", kinds, fields=["account_type"])
    }
    lines = [
        (0, 0, {"account_id": accounts["expense"], "debit": 1250}),
        (0, 0, {"account_id": accounts["liability_current"], "credit": 1250}),
    ]
    return {"move_type": "entry", "journal_id": journal, "line_ids": lines}


@pytest.mark.stack
def test_the_proposer_drafts_an_entry_it_cannot_post_and_the_approver_posts_it(
    erp: odoo.Odoo,
) -> None:
    proposer, approver = identities.as_persona("proposer"), identities.as_persona("approver")
    entry = proposer.execute("account.move", "create", accrual(proposer))
    with pytest.raises(RuntimeError, match="access rights to post"):
        proposer.execute("account.move", "action_post", [entry])
    with pytest.raises(RuntimeError, match="Only an approver posts"):
        proposer.execute("account.move", "write", [entry], {"state": "posted"})
    approver.execute("account.move", "action_post", [entry])
    [read] = erp.execute("account.move", "read", [entry], fields=["state"])
    assert read["state"] == "posted"


@pytest.mark.stack
def test_the_conflicting_pair_check_reads_the_erp_users(erp: odoo.Odoo) -> None:
    held = identities.held(erp)
    assert {"proposer", "approver"} <= held.keys()
    assert [login for login, grants in held.items() if identities.conflicting(grants)] == []
    groups = identities.groups(erp)
    both = erp.execute(
        "res.users",
        "create",
        {"name": "both", "login": "both", "groups_id": [(6, 0, [groups["draft"], groups["post"]])]},
    )
    try:
        assert identities.conflicting(identities.held(erp)["both"]) == ["enter-and-approve-entry"]
    finally:
        erp.execute("res.users", "unlink", [both])
