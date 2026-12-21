"""Approvals (`workflow/approval.py`): a forged, altered, self-made or other kind posts nothing."""

import base64
import json
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
import rfc8785
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from langgraph.checkpoint.memory import InMemorySaver

from access import signoff
from agent.audit import FileLog, RecordRefused, new_salt
from tests.workflow.test_engine import ACCRUAL, APPROVERS, KEY, RUN_KEY, Ledger, evidence
from workflow.approval import PAYLOAD_TYPE, Decision, Refused, _signed, seen, sign, verify
from workflow.dsse import seal
from workflow.engine import Workflow
from workflow.evidence import rebuild
from workflow.screening import Drill

REQUESTER = Ed25519PrivateKey.generate()


@pytest.fixture
def ledger() -> Ledger:
    return Ledger()


@pytest.fixture
def workflow(ledger: Ledger, tmp_path: Path) -> Workflow:
    approvers = APPROVERS | {
        ACCRUAL["requester"]["persona"]: REQUESTER.public_key(),
    }
    return Workflow(ledger, InMemorySaver(), approvers, evidence(tmp_path), RUN_KEY)


Signer = Callable[[str], Decision]
AT = "2026-12-01T00:00:00.000000Z"


def bare(signature: dict[str, Any] | str) -> Decision:
    """An approval signed over the bare hash, as logs before salted seals hold."""
    return Decision("approver", True, AT, seen(ACCRUAL), signature)


@pytest.mark.parametrize(
    ("approval", "reason"),
    [
        (lambda salt: sign(KEY, "someone", ACCRUAL, salt), "not a named approver"),
        (lambda salt: sign(REQUESTER, "approver", ACCRUAL, salt), "signature"),
        (lambda salt: sign(KEY, "approver", ACCRUAL | {"amount": "1.00"}, salt), "changed"),
        (lambda salt: sign(KEY, "approver", ACCRUAL, new_salt()), "its approver, time"),
        (
            lambda salt: bare(seal(KEY, PAYLOAD_TYPE, _signed("approver", AT, seen(ACCRUAL)))),
            "time",
        ),
        (lambda salt: bare(KEY.sign(_signed("approver", AT, seen(ACCRUAL))).hex()), "envelope"),
        (
            lambda salt: replace(sign(KEY, "approver", ACCRUAL, salt), at="2030-01-01T00:00:00Z"),
            "its approver, time",
        ),
        (lambda salt: sign(REQUESTER, ACCRUAL["requester"]["persona"], ACCRUAL, salt), "requester"),
        (lambda salt: Decision(ACCRUAL["requester"]["persona"], False), "requester"),
        (lambda salt: Decision("someone", False), "not a named approver"),
    ],
    ids=[
        "unnamed",
        "forged",
        "proposal-changed",
        "other-salt",
        "bare-envelope",
        "bare-hex",
        "time-moved",
        "requester",
        "requester-rejects",
        "unnamed-rejects",
    ],
)
def test_a_bad_approval_is_refused_and_nothing_posts(
    workflow: Workflow, ledger: Ledger, approval: Signer, reason: str
) -> None:
    run = workflow.propose(ACCRUAL)
    with pytest.raises(Refused, match=reason):
        workflow.decide(run, approval(workflow.asked(run)[1]))
    assert (workflow.status(run), ledger.posted) == ("waiting", [])
    assert workflow.decide(run, sign(KEY, "approver", *workflow.asked(run))) == "posted"


def pae(payload_type: str, payload: bytes) -> bytes:
    """DSSE's pre-authentication encoding, from the spec rather than the library."""
    kind = payload_type.encode()
    return b"DSSEv1 %d %s %d %s" % (len(kind), kind, len(payload), payload)


def test_an_approval_is_a_dsse_envelope_any_verifier_reads() -> None:
    envelope = sign(KEY, "approver", ACCRUAL, new_salt()).signature
    assert isinstance(envelope, dict)
    payload = base64.b64decode(envelope["payload"])
    (signature,) = envelope["signatures"]
    KEY.public_key().verify(base64.b64decode(signature["sig"]), pae(PAYLOAD_TYPE, payload))
    assert envelope["payloadType"] == PAYLOAD_TYPE
    assert json.loads(payload)["approver"] == "approver"


def test_another_kind_of_signed_record_is_refused_as_an_approval(workflow: Workflow) -> None:
    run = workflow.propose(ACCRUAL)
    approval = sign(KEY, "approver", *workflow.asked(run))
    assert isinstance(approval.signature, dict)
    other = seal(KEY, signoff.PAYLOAD_TYPE, base64.b64decode(approval.signature["payload"]))
    with pytest.raises(Refused, match="not a 'application/vnd.ledger-lab.approval"):
        workflow.decide(run, replace(approval, signature=other))


def test_approvals_signed_over_the_bare_hash_verify_only_from_a_log() -> None:
    at, proposal = "2026-12-01T00:00:00.000000Z", seen(ACCRUAL)
    signed = _signed("approver", at, proposal)
    for signature in (KEY.sign(signed).hex(), seal(KEY, PAYLOAD_TYPE, signed)):
        old = Decision("approver", True, at, proposal, signature)
        verify(APPROVERS, old, ACCRUAL, new_salt(), bare=True)
        with pytest.raises(Refused, match="signature does not match"):
            verify(APPROVERS, old, ACCRUAL, new_salt())
        with pytest.raises(Refused, match="signature does not match"):
            moved = replace(old, at="2026-12-02T00:00:00.000000Z")
            verify(APPROVERS, moved, ACCRUAL, new_salt(), bare=True)


def test_a_log_holding_an_approval_signed_over_the_bare_hash_rebuilds(tmp_path: Path) -> None:
    workflow = Workflow(Ledger(), InMemorySaver(), APPROVERS, evidence(tmp_path), RUN_KEY)
    run = workflow.propose(ACCRUAL)
    state = workflow.graph.get_state(workflow._config(run)).values
    at = "2026-12-01T00:00:00.000000Z"
    signature = seal(KEY, PAYLOAD_TYPE, _signed("approver", at, seen(ACCRUAL)))
    old = Decision("approver", True, at, seen(ACCRUAL), signature)
    workflow.evidence.decided(state["evidence"], ACCRUAL, old, state["draft"])
    assert rebuild(workflow.evidence.log, APPROVERS, 1) == (ACCRUAL, old)


def test_a_log_reader_with_the_public_key_cannot_test_a_guessed_proposal(tmp_path: Path) -> None:
    workflow = Workflow(Drill(set()), InMemorySaver(), APPROVERS, evidence(tmp_path), RUN_KEY)
    run = workflow.propose(ACCRUAL)
    workflow.decide(run, sign(KEY, "approver", *workflow.asked(run)))
    log = (tmp_path / "audit.log").read_text()
    (approval,) = [
        r
        for r in FileLog(tmp_path / "audit.log", tmp_path / "kept").records()
        if r["kind"] == "approval"
    ]
    payload = json.loads(base64.b64decode(approval["signature"]["payload"]))
    assert payload["seen"] == approval["seen"]
    for guess in (ACCRUAL, ACCRUAL | {"amount": "1.00"}):
        assert seen(guess) not in log
        assert _signed("approver", approval["at"], seen(guess)) != rfc8785.dumps(payload)


def test_the_log_refuses_an_approval_whose_envelope_is_another_kind(tmp_path: Path) -> None:
    workflow = Workflow(Ledger(), InMemorySaver(), APPROVERS, evidence(tmp_path), RUN_KEY)
    run = workflow.propose(ACCRUAL)
    workflow.decide(run, sign(KEY, "approver", *workflow.asked(run)))
    log = FileLog(tmp_path / "audit.log", tmp_path / "kept")
    (approval,) = [r for r in log.records() if r["kind"] == "approval"]
    body = {k: v for k, v in approval.items() if k not in ("seq", "prev", "digest")}
    other = approval["signature"] | {"payloadType": signoff.PAYLOAD_TYPE}
    with pytest.raises(RecordRefused, match="signature"):
        log.append(body | {"signature": other}, {})
