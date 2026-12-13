"""What an approver reads before signing: the proposal, why its rule fired, what changed since
the last of its kind, and the rule's hand-labelled hit rate. Data values are JSON-quoted: they
cannot add a line."""

import json
from collections.abc import Mapping
from typing import Any

from workflow import labels
from workflow.proposals.duplicates import CLOSE_DAYS

WHY = {
    "same_reference": (
        "an earlier payment to this vendor carries the same voucher and about its amount"
    ),
    "same_amount_close_dates": (
        f"an earlier payment to this vendor has the same amount within {CLOSE_DAYS} days,"
        " off the vendor's usual cadence for it"
    ),
    "over_award": "the contract's payments pass its award from this payment on",
}
HIDDEN = {"kind", "requester"}


def rates() -> dict[str, dict[str, Any]]:
    return {row["rule"]: row for row in labels.report(labels.read())}


def fired(proposal: Mapping[str, Any]) -> tuple[str, ...]:
    if proposal["kind"] == "hold_over_award_payment":
        return ("over_award",)
    return tuple(proposal.get("rules", ()))


def view(
    proposal: Mapping[str, Any],
    last: Mapping[str, Any] | None,
    rates: Mapping[str, Mapping[str, Any]],
) -> str:
    fields = [k for k in proposal if k not in HIDDEN]
    lines = [f"Proposal: {json.dumps(proposal['kind'])}"]
    lines += [f"  {k}: {json.dumps(proposal[k], sort_keys=True)}" for k in fields]
    lines.append("Why it fired:")
    for rule in fired(proposal):
        rate = rates[rule]
        lines.append(
            f"  {WHY[rule]}: right in {rate['right']} of {rate['labelled']} hand-labelled flags"
            f" (95% interval {rate['low']:.0%} to {rate['high']:.0%})"
        )
    if last is None:
        lines.append("Changed since the last proposal of its kind: no earlier proposal")
    else:
        changed = [k for k in fields if last.get(k) != proposal[k]]
        lines.append(f"Changed since the last proposal of its kind: {', '.join(changed) or 'none'}")
    return "\n".join(lines)
