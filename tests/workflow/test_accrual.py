"""Accruals (`workflow/proposals/accrual.py`): drafted with their reversal, posted on approval."""

import threading
import uuid
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

import psycopg
import pytest
import yaml
from langgraph.checkpoint.memory import InMemorySaver

from tests.stack import compose
from tests.workflow.test_engine import ACCRUAL, APPROVERS, KEY, RUN_KEY, evidence
from tests.workflow.test_erp import erp  # noqa: F401 - the ERP fixture
from workflow.approval import Decision, Refused, sign
from workflow.engine import Workflow
from workflow.erp import identities, odoo
from workflow.proposals import drafted, missing_bill
from workflow.proposals.accrual import ACCOUNTS, Accruals, dates, proposal, targets
from workflow.proposals.drafted import Draft
from workflow.proposals.missing_bill import Due


@pytest.mark.parametrize(
    ("month", "end", "next_first"),
    [
        ("2024-02", date(2024, 2, 29), date(2024, 3, 1)),
        ("2024-12", date(2024, 12, 31), date(2025, 1, 1)),
    ],
)
def test_an_accrual_falls_on_its_months_end_and_reverses_on_the_next_months_first(
    month: str, end: date, next_first: date
) -> None:
    assert dates(month) == (end, next_first)


def entries(admin: odoo.Odoo, run: str) -> list[tuple[str, str, dict[str, float]]]:
    """The run's accrual and reversal: date, state and each account's debit less credit."""
    found = []
    for ref in (f"accrual {run}", f"accrual {run} reversal"):
        [move] = admin.execute(
            "account.move", "search_read", [("ref", "=", ref)], ["date", "state"]
        )
        fields = ["account_id", "debit", "credit"]
        lines = admin.execute(
            "account.move.line", "search_read", [("move_id", "=", move["id"])], fields
        )
        net = {x["account_id"][1]: x["debit"] - x["credit"] for x in lines}
        found.append((move["date"], move["state"], net))
    return found


def accruals(admin: odoo.Odoo) -> Accruals:
    return Accruals(
        identities.as_persona("proposer"),
        identities.as_persona("approver"),
        identities.action(admin, "draft_entry"),
        identities.action(admin, "post_entries_action"),
    )


@pytest.mark.stack
@pytest.mark.parametrize(
    "moved",
    ["amount edited", "reversal edited", "account changed", "journal changed", "month closed"],
)
def test_an_accrual_whose_draft_or_month_moved_since_approval_is_refused(
    erp: odoo.Odoo,  # noqa: F811
    tmp_path: Path,
    moved: str,
) -> None:
    workflow = Workflow(accruals(erp), InMemorySaver(), APPROVERS, evidence(tmp_path), RUN_KEY)
    requester = ACCRUAL["requester"] | {"session": uuid.uuid4().hex}
    asked = proposal(requester, "2023-03", Decimal("1250.00"), "audit fieldwork")
    run = workflow.propose(asked)
    ref = f"accrual {run}" + (" reversal" if moved == "reversal edited" else "")
    [move] = erp.execute("account.move", "search", [("ref", "=", ref)])
    fields = ["debit", "account_id"]
    lines = erp.execute("account.move.line", "search_read", [("move_id", "=", move)], fields)
    debit = max(lines, key=lambda x: x["debit"])
    other = [("account_type", "=", "expense"), ("id", "!=", debit["account_id"][0])]
    account = erp.execute("account.account", "search", other, limit=1)[0]
    [drafted] = erp.execute("account.move", "read", [move], ["journal_id"])
    other = [("type", "=", "general"), ("id", "!=", drafted["journal_id"][0])]
    journal = erp.execute("account.journal", "search", other, limit=1)[0]
    if moved == "month closed":
        erp.execute("res.company", "write", [1], {"fiscalyear_lock_date": "2023-03-31"})
    elif moved == "journal changed":
        erp.execute("account.move", "write", [move], {"journal_id": journal})
    elif moved == "account changed":
        erp.execute(
            "account.move",
            "write",
            [move],
            {"line_ids": [(1, debit["id"], {"account_id": account})]},
        )
    else:
        debit, credit = sorted(lines, key=lambda x: -x["debit"])
        changes = [(1, debit["id"], {"debit": 1300}), (1, credit["id"], {"credit": 1300})]
        erp.execute("account.move", "write", [move], {"line_ids": changes})
    try:
        with pytest.raises(Refused):
            workflow.decide(run, sign(KEY, "approver", *workflow.asked(run)))
    finally:
        erp.execute("res.company", "write", [1], {"fiscalyear_lock_date": False})
    assert {state for _, state, _ in entries(erp, run)} == {"draft"}


@pytest.mark.stack
def test_only_an_approved_accrual_posts_with_its_reversal_next_month(
    erp: odoo.Odoo,  # noqa: F811
    tmp_path: Path,
) -> None:
    ledger = accruals(erp)
    workflow = Workflow(ledger, InMemorySaver(), APPROVERS, evidence(tmp_path), RUN_KEY)
    requester = ACCRUAL["requester"] | {"session": uuid.uuid4().hex}
    booked = {"600000 Expenses": 1250.0, "211100 Bills to receive": -1250.0}
    reversal = {"600000 Expenses": -1250.0, "211100 Bills to receive": 1250.0}

    rejected = proposal(requester, "2024-06", Decimal("1250.00"), "audit fieldwork")
    run = workflow.propose(rejected)
    assert workflow.propose(rejected) == run
    ledger.draft(run, rejected)  # a rerun drafts nothing more: `entries` reads one move per ref
    unposted = [("2024-06-30", "draft", booked), ("2024-07-01", "draft", reversal)]
    assert entries(erp, run) == unposted
    assert workflow.decide(run, Decision("approver", False)) == "rejected"
    assert entries(erp, run) == unposted

    approved = proposal(requester | {"turn": 2}, "2024-06", Decimal("1250.00"), "audit fieldwork")
    run = workflow.propose(approved)
    assert workflow.decide(run, sign(KEY, "approver", *workflow.asked(run))) == "posted"
    assert entries(erp, run) == [
        ("2024-06-30", "posted", booked),
        ("2024-07-01", "posted", reversal),
    ]


@pytest.mark.stack
def test_a_proposer_revoked_mid_run_writes_nothing_more_and_its_entries_are_settled(
    erp: odoo.Odoo,  # noqa: F811
    tmp_path: Path,
) -> None:
    workflow = Workflow(accruals(erp), InMemorySaver(), APPROVERS, evidence(tmp_path), RUN_KEY)
    requester = ACCRUAL["requester"] | {"session": uuid.uuid4().hex}
    since = datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S")
    asked = [
        proposal(requester | {"turn": n + 1}, m, Decimal("1250.00"), "audit fieldwork")
        for n, m in enumerate(["2024-06", "2024-08"])
    ]
    posted, waiting = (workflow.propose(a) for a in asked)
    workflow.decide(posted, sign(KEY, "approver", *workflow.asked(posted)))
    refused = []

    def keep_drafting(thread: int) -> None:
        try:
            for n in range(40):
                turn = requester | {"turn": 3 + thread * 40 + n}
                workflow.propose(proposal(turn, "2024-10", Decimal("1"), "late"))
        except RuntimeError as e:
            refused.append(e)

    drafting = [threading.Thread(target=keep_drafting, args=(t,)) for t in range(4)]
    for thread in drafting:
        thread.start()
    try:
        settled = identities.revoke(erp, "proposer", since)
        for thread in drafting:
            thread.join()
    finally:
        erp.execute("res.users", "write", [user(erp, "proposer")], {"active": True})
    entered = [("create_uid", "=", user(erp, "proposer")), ("create_date", ">=", since)]
    left = erp.execute("account.move", "search_read", entered, ["ref", "state"])
    if stray := [x["id"] for x in left if x["state"] == "draft"]:
        erp.execute("account.move", "unlink", stray)
    assert len(refused) == 4, "the proposer kept drafting after its revocation"
    assert sorted(settled.values())[:2] == ["posted", "posted"]
    assert set(sorted(settled.values())[2:]) == {"removed"}
    assert {x["ref"] for x in left} == {f"accrual {posted}", f"accrual {posted} reversal"}
    with pytest.raises(Refused):
        workflow.decide(waiting, sign(KEY, "approver", *workflow.asked(waiting)))


def user(admin: odoo.Odoo, login: str) -> int:
    domain = [("login", "=", login), ("active", "in", [True, False])]
    return admin.execute("res.users", "search", domain)[0]


@pytest.mark.stack
def test_a_proposer_switched_off_behind_odoos_login_cache_still_drafts_nothing(
    erp: odoo.Odoo,  # noqa: F811
) -> None:
    """Odoo caches a login that passed; switching `active` off in SQL leaves that cache stale, as a
    draft already running during `revoke` can."""
    proposer, drafting = identities.as_persona("proposer"), identities.action(erp, "draft_entry")
    journal, debit, credit = targets(proposer)
    lines = [
        {"account_id": debit, "name": "stale login", "debit": 1.0},
        {"account_id": credit, "name": "stale login", "credit": 1.0},
    ]
    entry = {"journal_id": journal, "ref": f"stale login {uuid.uuid4().hex}", "lines": lines}
    db = yaml.safe_load(compose("config", "--format", "json"))["services"]["db"]["environment"]
    host, _, port = compose("port", "db", "5432").rpartition(":")
    login = {"host": host, "port": port, "user": db["POSTGRES_USER"], "dbname": "erp"}
    with psycopg.connect(**login, password=db["POSTGRES_PASSWORD"], autocommit=True) as sql:
        sql.execute("update res_users set active = false where login = 'proposer'")
        try:
            with pytest.raises(RuntimeError, match="A revoked user drafts nothing"):
                identities.draft(proposer, drafting, entry)
        finally:
            erp.execute("res.users", "write", [user(erp, "proposer")], {"active": True})
    assert erp.execute("account.move", "search", [("ref", "=", entry["ref"])]) == []


@pytest.mark.stack
@pytest.mark.parametrize("edited", [None, "vendor", "cited bills"])
def test_a_rule_accrual_posts_to_the_named_accounts_and_vendor_unless_either_moved(
    erp: odoo.Odoo,  # noqa: F811
    tmp_path: Path,
    edited: str | None,
) -> None:
    vendor, other = (
        erp.execute("res.partner", "create", [{"name": f"{name} {uuid.uuid4().hex}"}])[0]
        for name in ("Monthly", "Other")
    )
    [name] = erp.execute("res.partner", "read", [vendor], ["name"])
    workflow = Workflow(accruals(erp), InMemorySaver(), APPROVERS, evidence(tmp_path), RUN_KEY)
    requester = ACCRUAL["requester"] | {"session": uuid.uuid4().hex}
    asked = missing_bill.proposal(Due(name["name"], "40", "2024-09", ("a", "b", "c")), requester)
    run = workflow.propose(asked)
    [move] = erp.execute("account.move", "search", [("ref", "=", f"accrual {run}")])
    fields = ["account_id", "partner_id", "debit", "name"]
    lines = erp.execute("account.move.line", "search_read", [("move_id", "=", move)], fields)
    codes = erp.execute("account.account", "read", [x["account_id"][0] for x in lines], ["code"])
    by_debit = sorted(zip(lines, codes, strict=True), key=lambda x: -x[0]["debit"])
    assert tuple(code["code"] for _, code in by_debit) == ACCOUNTS
    assert {x["partner_id"][0] for x in lines} == {vendor}
    change = {"vendor": {"partner_id": other}, "cited bills": {"name": "usual bills d, e, f"}}
    if edited is None:
        assert workflow.decide(run, sign(KEY, "approver", *workflow.asked(run))) == "posted"
        assert {state for _, state, _ in entries(erp, run)} == {"posted"}
        return
    line = [(1, lines[0]["id"], change[edited])]
    erp.execute("account.move", "write", [move], {"line_ids": line})
    with pytest.raises(Refused):
        workflow.decide(run, sign(KEY, "approver", *workflow.asked(run)))
    assert {state for _, state, _ in entries(erp, run)} == {"draft"}


@pytest.mark.stack
@pytest.mark.parametrize(
    "since", ["accrued", "arrived at a new price", "still a draft bill", "billed next month"]
)
def test_an_accrual_settled_since_its_proposal_is_refused(
    erp: odoo.Odoo,  # noqa: F811
    tmp_path: Path,
    since: str,
) -> None:
    vendor = f"Settled {uuid.uuid4().hex}"
    [partner] = erp.execute("res.partner", "create", [{"name": vendor}])
    workflow = Workflow(accruals(erp), InMemorySaver(), APPROVERS, evidence(tmp_path), RUN_KEY)
    requester = ACCRUAL["requester"] | {"session": uuid.uuid4().hex}

    def approve(run: str) -> str:
        return workflow.decide(run, sign(KEY, "approver", *workflow.asked(run)))

    first, second = (
        workflow.propose(proposal(requester, "2024-11", Decimal("40.10"), words, vendor))
        for words in ("usual bills a, b", "usual bills b, c")
    )
    if since == "accrued":
        assert approve(first) == "posted"
    else:
        day, price = ("2024-12-01", 40.1) if "next month" in since else ("2024-11-30", 43)
        bill = {"move_type": "in_invoice", "partner_id": partner, "invoice_date": day}
        line = {"name": "services", "quantity": 1, "price_unit": price, "tax_ids": [(6, 0, [])]}
        made = erp.execute("account.move", "create", bill | {"invoice_line_ids": [(0, 0, line)]})
        if since != "still a draft bill":
            erp.execute("account.move", "action_post", [made])
    if since == "billed next month":
        assert approve(second) == "posted"
        return
    with pytest.raises(Refused, match="already accrued" if since == "accrued" else "arrived"):
        approve(second)
    assert {state for _, state, _ in entries(erp, second)} == {"draft"}


@pytest.mark.stack
def test_a_model_drafted_accrual_never_posts_without_a_valid_signature(
    erp: odoo.Odoo,  # noqa: F811
    tmp_path: Path,
) -> None:
    [vendor] = erp.execute("res.partner", "create", [{"name": f"Drafted {uuid.uuid4().hex}"}])
    [name] = erp.execute("res.partner", "read", [vendor], ["name"])
    workflow = Workflow(accruals(erp), InMemorySaver(), APPROVERS, evidence(tmp_path), RUN_KEY)
    requester = ACCRUAL["requester"] | {"session": uuid.uuid4().hex}
    draft = Draft(name["name"], "2024-10", True, "40", ("a", "b"))
    asked = drafted.proposal(draft, ("a1", "b1"), requester)
    run = workflow.propose(asked)
    other = asked | {"amount": "4000"}
    for decision in (
        Decision("approver", True),
        sign(KEY, "approver", other, workflow.asked(run)[1]),
    ):
        with pytest.raises(Refused):
            workflow.decide(run, decision)
    assert {state for _, state, _ in entries(erp, run)} == {"draft"}
    assert workflow.decide(run, sign(KEY, "approver", *workflow.asked(run))) == "posted"
