"""Approvals (`workflow/approval.py`): a forged, altered or self-made one posts nothing."""

from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from langgraph.checkpoint.memory import InMemorySaver

from tests.workflow.test_engine import ACCRUAL, APPROVERS, KEY, Ledger, evidence
from workflow.approval import Decision, Refused, sign
from workflow.engine import Workflow

REQUESTER = Ed25519PrivateKey.generate()


@pytest.fixture
def ledger() -> Ledger:
    return Ledger()


@pytest.fixture
def workflow(ledger: Ledger, tmp_path: Path) -> Workflow:
    approvers = APPROVERS | {
        ACCRUAL["requester"]["persona"]: REQUESTER.public_key(),
    }
    return Workflow(ledger, InMemorySaver(), approvers, evidence(tmp_path))


@pytest.mark.parametrize(
    ("approval", "reason"),
    [
        (sign(KEY, "someone", ACCRUAL), "not a named approver"),
        (sign(REQUESTER, "approver", ACCRUAL), "signature"),
        (sign(KEY, "approver", ACCRUAL | {"amount": "1.00"}), "proposal changed"),
        (sign(REQUESTER, ACCRUAL["requester"]["persona"], ACCRUAL), "requester"),
        (Decision(ACCRUAL["requester"]["persona"], False), "requester"),
        (Decision("someone", False), "not a named approver"),
    ],
    ids=[
        "unnamed",
        "forged",
        "proposal-changed",
        "requester",
        "requester-rejects",
        "unnamed-rejects",
    ],
)
def test_a_bad_approval_is_refused_and_nothing_posts(
    workflow: Workflow, ledger: Ledger, approval: Decision, reason: str
) -> None:
    run = workflow.propose(ACCRUAL)
    with pytest.raises(Refused, match=reason):
        workflow.decide(run, approval)
    assert (workflow.status(run), ledger.posted) == ("waiting", [])
    assert workflow.decide(run, sign(KEY, "approver", ACCRUAL)) == "posted"
