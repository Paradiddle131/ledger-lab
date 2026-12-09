"""Each run's evidence in the audit log (`agent/audit.schema.json`): the proposal record when
the entry is drafted, the decision record before it posts. A run whose record is not written
stops there. `rebuild` reads one approval back from the log and its kept values alone."""

import json
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from agent.audit import FileLog, new_salt, seal, verify_links
from workflow.approval import Decision, Refused, now, seen, verify

AGENT = "proposer"


@dataclass(frozen=True)
class Evidence:
    log: FileLog
    release: str

    def proposed(self, proposal: Mapping[str, Any]) -> dict[str, Any]:
        """Records the proposal as drafted; returns its position, digest and the draft's salt."""
        salts = {path: new_salt() for path in ("request", "inputs", "draft")}
        record = self.log.append(
            {
                "kind": "proposal",
                "at": now(),
                "requester": proposal["requester"],
                "agent": AGENT,
                "release": {"commit": self.release},
            }
            | {path: seal(salt, dict(proposal)) for path, salt in salts.items()},
            {path: (salt, dict(proposal)) for path, salt in salts.items()},
        )
        return {"seq": record["seq"], "digest": record["digest"], "salt": salts["draft"]}

    def decided(
        self,
        proposed: Mapping[str, Any],
        proposal: Mapping[str, Any],
        decision: Decision,
        draft: str,
    ) -> None:
        """Records the decision, once: a run stopped after its record keeps that decision."""
        outcome = "approved" if decision.approved else "rejected"
        with self.log.turn(proposed["digest"]):
            recorded = [
                (r["decision"], r["approver"])
                for r in self.log.records()
                if r["kind"] == "approval" and r["proposal"]["seq"] == proposed["seq"]
            ]
            if recorded:
                if recorded != [(outcome, decision.approver)]:
                    raise Refused("this run's decision is already recorded")
                return
            body = {
                "kind": "approval",
                "at": decision.at or now(),
                "proposal": {"seq": proposed["seq"], "digest": proposed["digest"]},
                "approver": decision.approver,
                "seen": seal(proposed["salt"], dict(proposal)),
                "decision": outcome,
            }
            if decision.approved:
                body |= {"posting": draft, "signature": decision.signature}
            self.log.append(body, {"seen": (proposed["salt"], dict(proposal))})


def rebuild(
    log: FileLog, approvers: Mapping[str, Ed25519PublicKey], seq: int
) -> tuple[dict[str, Any], Decision]:
    """The proposal the approval at `seq` approved, and the approval, both checked."""
    records = log.records()
    verify_links(records)
    if not 0 <= seq < len(records) or records[seq].get("decision") != "approved":
        raise Refused(f"no approval at position {seq}")
    record = records[seq]
    salt, proposal = json.loads((log.kept / f"{record['proposal']['seq']}.json").read_bytes())[
        "draft"
    ]
    if seal(salt, proposal) != record["seen"]:
        raise Refused("the kept proposal does not open the seal the approver saw")
    decision = Decision(record["approver"], True, record["at"], seen(proposal), record["signature"])
    verify(approvers, decision, proposal)
    return proposal, decision
