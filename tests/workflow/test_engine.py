"""The approval workflow's seam (`workflow/engine.py`): nothing posts before an approval."""

from collections.abc import Mapping
from typing import Any

import pytest
from langgraph.checkpoint.memory import InMemorySaver

from workflow.engine import Decision, Workflow

ACCRUAL = {"kind": "accrual", "requester": "agent", "amount": "1250.00", "account": "2100"}


class Ledger:
    def __init__(self) -> None:
        self.posted: list[Mapping[str, Any]] = []

    def post(self, proposal: Mapping[str, Any]) -> str:
        self.posted.append(proposal)
        return f"JE-{len(self.posted)}"


@pytest.fixture
def ledger() -> Ledger:
    return Ledger()


@pytest.fixture
def workflow(ledger: Ledger) -> Workflow:
    return Workflow(ledger, InMemorySaver())


def test_a_proposal_waits_for_a_decision_and_posts_nothing(
    workflow: Workflow, ledger: Ledger
) -> None:
    assert workflow.propose("run-1", ACCRUAL) == "waiting"
    assert ledger.posted == []


def test_an_approved_proposal_posts_once(workflow: Workflow, ledger: Ledger) -> None:
    workflow.propose("run-1", ACCRUAL)
    assert workflow.decide("run-1", Decision("approver", approved=True)) == "posted"
    assert ledger.posted == [ACCRUAL]
    with pytest.raises(ValueError, match="not waiting"):
        workflow.decide("run-1", Decision("approver", approved=True))
    assert len(ledger.posted) == 1


def test_a_rejected_proposal_posts_nothing(workflow: Workflow, ledger: Ledger) -> None:
    workflow.propose("run-1", ACCRUAL)
    assert workflow.decide("run-1", Decision("approver", approved=False)) == "rejected"
    assert ledger.posted == []
