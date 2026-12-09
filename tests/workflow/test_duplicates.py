"""Duplicate payments (`workflow/proposals/duplicates.py`) on the committed real Chicago rows."""

from pathlib import Path

from langgraph.checkpoint.memory import InMemorySaver

from tests.workflow.test_engine import ACCRUAL, APPROVERS, KEY, Ledger, evidence
from workflow.approval import Decision, sign
from workflow.engine import Workflow
from workflow.proposals.duplicates import flags, proposal

PERSON = "person:591e3b3f9a35ab9d3e90e97b2d4eb7308c2b64f0277c2be2a3e7d08d4dec7b72"


def test_flags_name_the_rule_that_matched(warehouse: Path) -> None:
    assert [(f.vendor, f.amount, f.paid_on, f.rules) for f in flags(warehouse)] == [
        ("UNITED AIRLINES INC", "565883.46", "2025-01-03", ("same_reference",)),
        (PERSON, "280000", "2026-06-30", ("same_amount_close_dates",)),
        (PERSON, "280000", "2026-07-30", ("same_amount_close_dates",)),
        (PERSON, "280000", "2026-08-24", ("same_amount_close_dates",)),
    ]


def test_only_an_approved_hold_reaches_the_erp(warehouse: Path, tmp_path: Path) -> None:
    ledger = Ledger()
    workflow = Workflow(ledger, InMemorySaver(), APPROVERS, evidence(tmp_path))
    held, kept = (proposal(f, ACCRUAL["requester"]) for f in flags(warehouse)[:2])
    runs = [workflow.propose(held), workflow.propose(kept)]
    assert ledger.posted == []
    workflow.decide(runs[0], sign(KEY, "approver", held))
    workflow.decide(runs[1], Decision("approver", False))
    assert ledger.posted == [runs[0]]
    decisions = [r for r in workflow.evidence.log.records() if r["kind"] == "approval"]
    assert [r["decision"] for r in decisions] == ["approved", "rejected"]
