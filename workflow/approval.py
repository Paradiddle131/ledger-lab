"""An approval: who approved, when, and a hash of exactly the proposal they saw, signed.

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


class Refused(PermissionError):
    pass


@dataclass(frozen=True)
class Decision:
    approver: str
    approved: bool
    at: str = ""
    seen: str = ""
    signature: str = ""


def seen(proposal: Mapping[str, Any]) -> str:
    return hashlib.sha256(rfc8785.dumps(dict(proposal))).hexdigest()


def _signed(approver: str, at: str, proposal_hash: str) -> bytes:
    return rfc8785.dumps({"approver": approver, "at": at, "seen": proposal_hash})


def now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def sign(key: Ed25519PrivateKey, approver: str, proposal: Mapping[str, Any]) -> Decision:
    at = now()
    proposal_hash = seen(proposal)
    signature = key.sign(_signed(approver, at, proposal_hash)).hex()
    return Decision(approver, True, at, proposal_hash, signature)


def verify(
    approvers: Mapping[str, Ed25519PublicKey], decision: Decision, proposal: Mapping[str, Any]
) -> None:
    """Refuses an unnamed approver or the requester; an approval also needs its signature over
    this proposal. A rejection is unsigned."""
    if decision.approver not in approvers:
        raise Refused(f"{decision.approver!r} is not a named approver")
    if decision.approver == proposal["requester"]["persona"]:
        raise Refused("the requester cannot decide their own proposal")
    if not decision.approved:
        return
    try:
        approvers[decision.approver].verify(
            bytes.fromhex(decision.signature),
            _signed(decision.approver, decision.at, decision.seen),
        )
    except InvalidSignature:
        raise Refused("the approval's signature does not match") from None
    if decision.seen != seen(proposal):
        raise Refused("the proposal changed after it was approved")
