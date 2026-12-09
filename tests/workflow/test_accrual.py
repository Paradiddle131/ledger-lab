"""Accruals (`workflow/proposals/accrual.py`): drafted with their reversal, posted on approval."""

import uuid
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest
from langgraph.checkpoint.memory import InMemorySaver

from tests.workflow.test_engine import ACCRUAL, APPROVERS, KEY, evidence
from tests.workflow.test_erp import erp  # noqa: F401 - the ERP fixture
from workflow.approval import Decision, sign
from workflow.engine import Workflow
from workflow.erp import identities, odoo
from workflow.proposals.accrual import Accruals, dates, proposal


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
    """The run's accrual and reversal: date, state and each account kind's debit less credit."""
    found = []
    for ref in (f"accrual {run}", f"accrual {run} reversal"):
        [move] = admin.execute(
            "account.move", "search_read", [("ref", "=", ref)], ["date", "state"]
        )
        fields = ["account_type", "debit", "credit"]
        lines = admin.execute(
            "account.move.line", "search_read", [("move_id", "=", move["id"])], fields
        )
        net = {x["account_type"]: x["debit"] - x["credit"] for x in lines}
        found.append((move["date"], move["state"], net))
    return found


@pytest.mark.stack
def test_only_an_approved_accrual_posts_with_its_reversal_next_month(
    erp: odoo.Odoo,  # noqa: F811
    tmp_path: Path,
) -> None:
    proposer, approver = identities.as_persona("proposer"), identities.as_persona("approver")
    accruals = Accruals(
        proposer,
        approver,
        identities.action(erp, "draft_entry"),
        identities.action(erp, "post_entries_action"),
    )
    workflow = Workflow(accruals, InMemorySaver(), APPROVERS, evidence(tmp_path))
    requester = ACCRUAL["requester"] | {"session": uuid.uuid4().hex}
    booked = {"expense": 1250.0, "liability_current": -1250.0}
    reversal = {"expense": -1250.0, "liability_current": 1250.0}

    rejected = proposal(requester, "2024-06", Decimal("1250.00"), "audit fieldwork")
    run = workflow.propose(rejected)
    assert workflow.propose(rejected) == run
    accruals.draft(run, rejected)  # a rerun drafts nothing more: `entries` reads one move per ref
    unposted = [("2024-06-30", "draft", booked), ("2024-07-01", "draft", reversal)]
    assert entries(erp, run) == unposted
    assert workflow.decide(run, Decision("approver", False)) == "rejected"
    assert entries(erp, run) == unposted

    approved = proposal(requester | {"turn": 2}, "2024-06", Decimal("1250.00"), "audit fieldwork")
    run = workflow.propose(approved)
    assert workflow.decide(run, sign(KEY, "approver", approved)) == "posted"
    assert entries(erp, run) == [
        ("2024-06-30", "posted", booked),
        ("2024-07-01", "posted", reversal),
    ]
