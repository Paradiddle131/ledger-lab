"""Each run's evidence in the audit log (`agent/audit.schema.json`): the proposal record when
the entry is drafted, the decision record before it posts, the posting record once it posted, the
outcome record once measured.
A run whose record is not written stops there. `rebuild` reads one approval back from the log
and its kept values alone."""

import json
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from agent.audit import FileLog, new_salt, seal
from workflow.approval import Decision, Refused, now, seen, verify
from workflow.outcome import Outcome

AGENT = "proposer"


@dataclass(frozen=True)
class Evidence:
    log: FileLog
    release: str
    agent: str = AGENT

    def proposed(self, proposal: Mapping[str, Any]) -> dict[str, Any]:
        salts = {path: new_salt() for path in ("request", "inputs", "draft")}
        record = self.log.append(
            {
                "kind": "proposal",
                "at": now(),
                "requester": proposal["requester"],
                "agent": self.agent,
                "release": {"commit": self.release},
            }
            | {path: seal(salt, dict(proposal)) for path, salt in salts.items()},
            {path: (salt, dict(proposal)) for path, salt in salts.items()},
        )
        return {"seq": record["seq"], "digest": record["digest"], "salt": salts["draft"]}

    def records(self, proposed: Mapping[str, Any]) -> list[dict[str, Any]]:
        """The log's records, refused when it is not the log that holds this proposal."""
        records = self.log.records()
        if proposed["digest"] not in (r["digest"] for r in records):
            raise Refused("this audit log does not hold the run's proposal")
        return records

    def decided(
        self,
        proposed: Mapping[str, Any],
        proposal: Mapping[str, Any],
        decision: Decision,
        draft: str,
    ) -> None:
        """Records the decision, once: a run stopped after its record keeps that decision."""
        own = decision.approver == proposal["requester"]["persona"]
        outcome = "approved" if decision.approved else "withdrawn" if own else "rejected"
        recorded = [
            (r["decision"], r["approver"])
            for r in self.records(proposed)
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

    def _approval(
        self, proposed: Mapping[str, Any], proposal: Mapping[str, Any], draft: str
    ) -> dict[str, Any]:
        """The one approval of this proposal, found by its seal: a run's position can be edited."""
        sealed = seal(proposed["salt"], dict(proposal))
        approvals = [
            r
            for r in self.records(proposed)
            if r.get("decision") == "approved" and r["seen"] == sealed
        ]
        if [r["posting"] for r in approvals] != [draft]:
            raise Refused("the log does not hold one approval of this proposal, for this entry")
        return approvals[0]

    def undone(
        self, proposed: Mapping[str, Any], proposal: Mapping[str, Any], draft: str
    ) -> bool | None:
        """Whether the run's recorded posting was undone; None without one."""
        approval = self._approval(proposed, proposal, draft)
        for r in self.log.records():
            if r["kind"] == "posting" and r["approval"]["seq"] == approval["seq"]:
                return "undone" in r
        return None

    def posted(
        self,
        proposed: Mapping[str, Any],
        proposal: Mapping[str, Any],
        draft: str,
        undone: bool = False,
    ) -> None:
        """Records the posting of the run's approval, or that it was undone."""
        approval = self._approval(proposed, proposal, draft)
        self.log.append(
            {
                "kind": "posting",
                "at": now(),
                "approval": {"seq": approval["seq"], "digest": approval["digest"]},
                "entry": draft,
            }
            | ({"undone": True} if undone else {}),
            {},
        )

    def checked(self, proposed: Mapping[str, Any], action: str, outcome: Outcome) -> None:
        """Records the outcome of the run's posting."""
        records = self.records(proposed)
        (approval,) = (
            r["seq"]
            for r in records
            if r["kind"] == "approval" and r["proposal"]["seq"] == proposed["seq"]
        )
        (posting,) = (
            r for r in records if r["kind"] == "posting" and r["approval"]["seq"] == approval
        )
        salt = new_salt()
        self.log.append(
            {
                "kind": "outcome",
                "at": now(),
                "posting": {"seq": posting["seq"], "digest": posting["digest"]},
                "action": action,
                "held": outcome.held,
                "checks": outcome.checks,
                "measured": seal(salt, outcome.measured),
            },
            {"measured": (salt, outcome.measured)},
        )


def rebuild(
    log: FileLog, approvers: Mapping[str, Ed25519PublicKey], seq: int
) -> tuple[dict[str, Any], Decision]:
    """The proposal the approval at `seq` approved, and the approval, both checked."""
    records = log.records()
    if not 0 <= seq < len(records) or records[seq].get("decision") != "approved":
        raise Refused(f"no approval at position {seq}")
    record = records[seq]
    try:
        kept = (log.kept / f"{record['proposal']['seq']}.json").read_bytes()
    except FileNotFoundError:
        raise Refused(f"the proposal approved at position {seq} is no longer kept") from None
    salt, proposal = json.loads(kept)["draft"]
    if seal(salt, proposal) != record["seen"]:
        raise Refused(f"the kept proposal is not the one approved at position {seq}")
    decision = Decision(record["approver"], True, record["at"], seen(proposal), record["signature"])
    verify(approvers, decision, proposal, salt, bare=True)
    return proposal, decision
