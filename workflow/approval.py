"""An approval: who approved, when, and exactly the proposal they saw, salted, signed.

Each approver signs with their own private key (`sign`); the workflow holds only the named
approvers' public keys, so whoever runs it cannot approve in their name. `verify` refuses an
unnamed approver, a bad signature, a changed proposal and the proposal's requester."""

import hashlib
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import rfc8785
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

from agent import audit
from workflow.dsse import Unopened, opened, seal

PAYLOAD_TYPE = "application/vnd.ledger-lab.approval+json"


class Refused(PermissionError):
    pass


@dataclass(frozen=True)
class Decision:
    approver: str
    approved: bool
    at: str = ""
    seen: str = ""
    signature: dict[str, Any] | str = ""


def seen(proposal: Mapping[str, Any]) -> str:
    return hashlib.sha256(rfc8785.dumps(dict(proposal))).hexdigest()


def _signed(approver: str, at: str, proposal_hash: str) -> bytes:
    return rfc8785.dumps({"approver": approver, "at": at, "seen": proposal_hash})


def now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def sign(key: Ed25519PrivateKey, approver: str, proposal: Mapping[str, Any], salt: str) -> Decision:
    at = now()
    signature = seal(key, PAYLOAD_TYPE, _signed(approver, at, audit.seal(salt, dict(proposal))))
    return Decision(approver, True, at, seen(proposal), signature)


def verify(
    approvers: Mapping[str, Ed25519PublicKey],
    decision: Decision,
    proposal: Mapping[str, Any],
    salt: str,
    bare: bool = False,
) -> None:
    """Refuses an unnamed approver or the requester; an approval also needs its signature over
    this proposal. A rejection is unsigned; `bare` admits older logs' signatures."""
    if decision.approver not in approvers:
        raise Refused(f"{decision.approver!r} is not a named approver")
    if decision.approver == proposal["requester"]["persona"]:
        raise Refused("the requester cannot decide their own proposal")
    if not decision.approved:
        return
    if decision.seen != seen(proposal):
        raise Refused("the proposal changed after it was approved")
    salted = _signed(decision.approver, decision.at, audit.seal(salt, dict(proposal)))
    old = _signed(decision.approver, decision.at, decision.seen)
    if isinstance(decision.signature, str):  # raw hex, in logs written before envelopes
        if not bare:
            raise Refused("the approval's signature does not match: not an envelope")
        try:
            approvers[decision.approver].verify(bytes.fromhex(decision.signature), old)
        except (InvalidSignature, ValueError):
            raise Refused("the approval's signature does not match") from None
        payload = old
    else:
        try:
            payload = opened(approvers[decision.approver], decision.signature, PAYLOAD_TYPE)
        except Unopened as e:
            raise Refused(f"the approval's signature does not match: {e}") from None
    if payload not in ((salted, old) if bare else (salted,)):
        raise Refused("the approval's signature does not match its approver, time or proposal")


def signed(approvers: Mapping[str, Ed25519PublicKey], record: Mapping[str, Any]) -> bool:
    try:
        payload = opened(approvers[record["approver"]], record["signature"], PAYLOAD_TYPE)
    except Unopened:
        return False
    return payload == _signed(record["approver"], record["at"], record["seen"])
