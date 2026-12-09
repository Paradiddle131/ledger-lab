"""An approval: who approved, when, and a hash of exactly the proposal they saw, signed.

`sign` makes one with the approval key; `verify` refuses one whose signature fails, whose
proposal changed since, or whose approver is the proposal's requester. The caller supplies the
key; none is committed."""

import hashlib
import hmac
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import rfc8785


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


def _mac(key: bytes, approver: str, at: str, proposal_hash: str) -> str:
    message = rfc8785.dumps({"approver": approver, "at": at, "seen": proposal_hash})
    return hmac.new(key, message, hashlib.sha256).hexdigest()


def sign(key: bytes, approver: str, proposal: Mapping[str, Any]) -> Decision:
    at = datetime.now(UTC).isoformat()
    proposal_hash = seen(proposal)
    signature = _mac(key, approver, at, proposal_hash)
    return Decision(approver, True, at, proposal_hash, signature)


def verify(key: bytes, decision: Decision, proposal: Mapping[str, Any]) -> None:
    expected = _mac(key, decision.approver, decision.at, decision.seen)
    if not hmac.compare_digest(expected, decision.signature):
        raise Refused("the approval's signature does not match")
    if decision.seen != seen(proposal):
        raise Refused("the proposal changed after it was approved")
    if decision.approver == proposal["requester"]:
        raise Refused("the requester cannot approve their own proposal")
