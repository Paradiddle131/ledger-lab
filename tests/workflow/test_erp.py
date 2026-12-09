"""The stack's ERP (`workflow/erp/odoo.py`), read back over its API (`make stack-test`)."""

import pytest

from tests.stack import compose
from workflow.erp import odoo


@pytest.fixture
def erp(monkeypatch: pytest.MonkeyPatch) -> odoo.Odoo:
    monkeypatch.setenv("LEDGER_LAB_ERP_URL", f"http://{compose('port', 'erp', '8069')}")
    return odoo.setup()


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
