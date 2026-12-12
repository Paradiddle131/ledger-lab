"""The stack's ERP (`workflow/erp/`), read back over its API after `make stack-up PROFILE=erp`
(`make stack-test`)."""

import uuid
from typing import Any, cast

import pytest

from access.review import Grant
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
        {"account_id": accounts["expense"], "debit": 1250},
        {"account_id": accounts["liability_current"], "credit": 1250},
    ]
    return {"journal_id": journal, "ref": "accrual", "lines": lines}


def state(erp: odoo.Odoo, entry: int) -> str:
    return erp.execute("account.move", "read", [entry], fields=["state"])[0]["state"]


@pytest.mark.stack
def test_the_proposer_drafts_through_its_action_and_cannot_post_or_edit(erp: odoo.Odoo) -> None:
    proposer = identities.as_persona("proposer")
    drafting = identities.action(erp, "draft_entry")
    entry = identities.draft(proposer, drafting, accrual(proposer))
    assert state(erp, entry) == "draft"
    with pytest.raises(RuntimeError, match="journal, a date, a reference and lines only"):
        identities.draft(proposer, drafting, accrual(proposer) | {"auto_post": "at_date"})
    with pytest.raises(RuntimeError, match="access rights to post"):
        proposer.execute("account.move", "action_post", [entry])
    with pytest.raises(RuntimeError, match="not allowed to modify"):
        proposer.execute("account.move", "write", [entry], {"state": "posted"})
    with pytest.raises(RuntimeError, match="not allowed to create"):
        proposer.execute("account.move.line", "create", [{"move_id": entry}])
    assert state(erp, entry) == "draft"


@pytest.mark.stack
def test_the_approver_posts_a_draft_it_did_not_enter_and_cannot_enter_or_pay(
    erp: odoo.Odoo,
) -> None:
    proposer, approver = identities.as_persona("proposer"), identities.as_persona("approver")
    entry = identities.draft(proposer, identities.action(erp, "draft_entry"), accrual(proposer))
    identities.post(approver, identities.action(erp, "post_entries_action"), [entry])
    assert state(erp, entry) == "posted"
    for model in ("account.move", "account.move.line", "account.payment"):
        with pytest.raises(RuntimeError, match="not allowed to create"):
            approver.execute(model, "create", {"move_id": entry})


@pytest.mark.stack
def test_a_posted_entry_in_a_general_journal_is_hashed_and_cannot_change(erp: odoo.Odoo) -> None:
    general = erp.execute("account.journal", "search_read", [("type", "=", "general")], ["name"])
    locked = [("type", "=", "general"), ("restrict_mode_hash_table", "=", True)]
    assert erp.execute("account.journal", "search_count", locked) == len(general)
    proposer, approver = identities.as_persona("proposer"), identities.as_persona("approver")
    entry = identities.draft(proposer, identities.action(erp, "draft_entry"), accrual(proposer))
    identities.post(approver, identities.action(erp, "post_entries_action"), [entry])
    with pytest.raises(RuntimeError, match="protected by a hash"):
        erp.execute("account.move", "write", [entry], {"date": "2020-01-01"})
    with pytest.raises(RuntimeError, match="locked journal entry"):
        erp.execute("account.move", "button_draft", [entry])


@pytest.mark.stack
def test_the_approver_corrects_a_wrong_posting_with_its_reversal_once(erp: odoo.Odoo) -> None:
    proposer, approver = identities.as_persona("proposer"), identities.as_persona("approver")
    post, reverse = (
        identities.action(erp, a) for a in ("post_entries_action", "reverse_entries_action")
    )
    entry = identities.draft(proposer, identities.action(erp, "draft_entry"), accrual(proposer))
    identities.post(approver, post, [entry])
    with pytest.raises(RuntimeError, match="access"):
        identities.post(proposer, reverse, [entry])
    identities.post(approver, reverse, [entry])
    fields = ["account_id", "balance"]
    both = ["|", ("move_id", "=", entry), ("move_id.reversed_entry_id", "=", entry)]
    net: dict[int, float] = {}
    for line in erp.execute("account.move.line", "search_read", both, fields):
        net[line["account_id"][0]] = net.get(line["account_id"][0], 0) + line["balance"]
    assert set(net.values()) == {0}
    with pytest.raises(RuntimeError, match="each once"):
        identities.post(approver, reverse, [entry])
    [bank] = erp.execute("account.journal", "search", [("type", "=", "bank")], limit=1)
    payment = identities.draft(
        proposer, identities.action(erp, "draft_entry"), accrual(proposer) | {"journal_id": bank}
    )
    identities.post(approver, post, [payment])
    with pytest.raises(RuntimeError, match="general entries"):
        identities.post(approver, reverse, [payment])


@pytest.mark.stack
def test_one_user_holding_both_rights_is_reported_and_cannot_post_its_own_entry(
    erp: odoo.Odoo,
) -> None:
    held = identities.held(erp)
    rights_of = {login: {g.access for g in grants} for login, grants in held.items()}
    assert (rights_of["proposer"], rights_of["approver"]) == ({"read", "draft"}, {"read", "post"})
    assert [login for login, grants in held.items() if identities.conflicting(grants)] == []
    rights = [identities.ref(erp, identities.RIGHTS[a][0]) for a in ("draft", "post")]
    login = f"both-{uuid.uuid4().hex[:8]}"
    user = {"name": login, "login": login, "password": identities.password(login)}
    both = erp.execute("res.users", "create", user | {"groups_id": [(6, 0, rights)]})
    try:
        assert identities.conflicting(identities.held(erp)[login]) == ["enter-and-approve-entry"]
        alone = identities.as_persona(login)
        entry = identities.draft(alone, identities.action(erp, "draft_entry"), accrual(alone))
        with pytest.raises(RuntimeError, match="someone else entered"):
            identities.post(alone, identities.action(erp, "post_entries_action"), [entry])
        assert state(erp, entry) == "draft"
    finally:
        erp.execute("res.users", "write", [both], {"active": False})


def test_a_persona_granted_both_rights_gets_no_erp_user(monkeypatch: pytest.MonkeyPatch) -> None:
    both = (Grant("ledger", "chicago", "draft"), Grant("ledger", "chicago", "post"))
    monkeypatch.setattr(identities, "ledger_grants", lambda: {"both": both})
    monkeypatch.setattr(identities, "rights", lambda erp: {})
    with pytest.raises(PermissionError, match="enter-and-approve-entry"):
        identities.create(cast(odoo.Odoo, None))
