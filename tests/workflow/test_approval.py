"""Approvals (`workflow/approval.py`): a forged, altered, self-made or other kind posts nothing."""

import base64
import json
from dataclasses import replace
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from langgraph.checkpoint.memory import InMemorySaver

from access import signoff
from agent.audit import FileLog, RecordRefused
from tests.workflow.test_engine import ACCRUAL, APPROVERS, KEY, Ledger, evidence
from workflow.approval import PAYLOAD_TYPE, Decision, Refused, _signed, seen, sign, verify
from workflow.dsse import seal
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
        (
            replace(sign(KEY, "approver", ACCRUAL), at="2030-01-01T00:00:00.000000Z"),
            "its approver, time",
        ),
        (sign(REQUESTER, ACCRUAL["requester"]["persona"], ACCRUAL), "requester"),
        (Decision(ACCRUAL["requester"]["persona"], False), "requester"),
        (Decision("someone", False), "not a named approver"),
    ],
    ids=[
        "unnamed",
        "forged",
        "proposal-changed",
        "time-moved",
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


def pae(payload_type: str, payload: bytes) -> bytes:
    """DSSE's pre-authentication encoding, from the spec rather than the library."""
    kind = payload_type.encode()
    return b"DSSEv1 %d %s %d %s" % (len(kind), kind, len(payload), payload)


def test_an_approval_is_a_dsse_envelope_any_verifier_reads() -> None:
    envelope = sign(KEY, "approver", ACCRUAL).signature
    assert isinstance(envelope, dict)
    payload = base64.b64decode(envelope["payload"])
    (signature,) = envelope["signatures"]
    KEY.public_key().verify(base64.b64decode(signature["sig"]), pae(PAYLOAD_TYPE, payload))
    assert envelope["payloadType"] == PAYLOAD_TYPE
    assert json.loads(payload)["approver"] == "approver"


def test_another_kind_of_signed_record_is_refused_as_an_approval(workflow: Workflow) -> None:
    approval = sign(KEY, "approver", ACCRUAL)
    assert isinstance(approval.signature, dict)
    other = seal(KEY, signoff.PAYLOAD_TYPE, base64.b64decode(approval.signature["payload"]))
    run = workflow.propose(ACCRUAL)
    with pytest.raises(Refused, match="not a 'application/vnd.ledger-lab.approval"):
        workflow.decide(run, replace(approval, signature=other))


def test_an_approval_signed_before_envelopes_still_verifies_and_a_changed_one_does_not() -> None:
    at, proposal = "2026-12-01T00:00:00.000000Z", seen(ACCRUAL)
    old = Decision(
        "approver", True, at, proposal, KEY.sign(_signed("approver", at, proposal)).hex()
    )
    verify(APPROVERS, old, ACCRUAL)
    with pytest.raises(Refused, match="signature does not match"):
        verify(APPROVERS, replace(old, at="2026-12-02T00:00:00.000000Z"), ACCRUAL)


def test_the_log_refuses_an_approval_whose_envelope_is_another_kind(tmp_path: Path) -> None:
    workflow = Workflow(Ledger(), InMemorySaver(), APPROVERS, evidence(tmp_path))
    workflow.decide(workflow.propose(ACCRUAL), sign(KEY, "approver", ACCRUAL))
    log = FileLog(tmp_path / "audit.log", tmp_path / "kept")
    (approval,) = [r for r in log.records() if r["kind"] == "approval"]
    body = {k: v for k, v in approval.items() if k not in ("seq", "prev", "digest")}
    other = approval["signature"] | {"payloadType": signoff.PAYLOAD_TYPE}
    with pytest.raises(RecordRefused, match="signature"):
        log.append(body | {"signature": other}, {})
