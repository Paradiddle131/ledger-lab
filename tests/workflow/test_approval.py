"""Approvals (`workflow/approval.py`): a forged, altered or self-made one posts nothing."""

from dataclasses import replace

import pytest
from langgraph.checkpoint.memory import InMemorySaver

from tests.workflow.test_engine import ACCRUAL, KEY, Ledger
from workflow.approval import Decision, Refused, sign
from workflow.engine import Workflow


@pytest.fixture
def ledger() -> Ledger:
    return Ledger()


@pytest.fixture
def workflow(ledger: Ledger) -> Workflow:
    return Workflow(ledger, InMemorySaver(), KEY)


@pytest.mark.parametrize(
    ("approval", "reason"),
    [
        (sign(b"another key", "approver", ACCRUAL), "signature"),
        (replace(sign(KEY, "approver", ACCRUAL), approver="auditor"), "signature"),
        (sign(KEY, "approver", ACCRUAL | {"amount": "1.00"}), "proposal changed"),
        (sign(KEY, ACCRUAL["requester"], ACCRUAL), "requester"),
    ],
    ids=["forged", "approver-swapped", "proposal-changed", "requester"],
)
def test_a_bad_approval_is_refused_and_nothing_posts(
    workflow: Workflow, ledger: Ledger, approval: Decision, reason: str
) -> None:
    run = workflow.propose(ACCRUAL)
    with pytest.raises(Refused, match=reason):
        workflow.decide(run, approval)
    assert (workflow.status(run), ledger.posted) == ("waiting", [])
    assert workflow.decide(run, sign(KEY, "approver", ACCRUAL)) == "posted"
