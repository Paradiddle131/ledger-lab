"""What an approver reads before signing: the proposal, an accrual's cited bills, why its rule
fired, what changed since the last of its kind, and the rule's hand-labelled hit rate. Data
values are JSON-quoted: they cannot add a line."""

import json
from collections.abc import Mapping, Sequence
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
    cited: tuple[Sequence[Any], int] | None = None,
) -> str:
    """`cited`: each cited bill's (vendor, amount, paid on, contract ends) or None, and the
    vendor's bills in the month at about the amount (`screening.facts`)."""
    fields = [k for k in proposal if k not in HIDDEN]
    lines = [f"Proposal: {json.dumps(proposal['kind'])}"]
    lines += [f"  {k}: {json.dumps(proposal[k], sort_keys=True)}" for k in fields]
    if cited is not None:
        bills, billed = cited
        lines.append("Cited bills (vendor, amount, paid on, contract ends):")
        for key, bill in zip(proposal["bills"], bills, strict=True):
            shown = [None if v is None else str(v) for v in bill] if bill else "no such bill"
            lines.append(f"  {json.dumps(key)}: {json.dumps(shown)}")
        lines.append(f"The vendor's bills in the month at about the amount: {billed}")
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
