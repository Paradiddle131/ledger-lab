"""Accruals for goods or services received but not yet invoiced, each drafted with its reversal.

`proposal` asks to accrue an amount at a month's end; `Accruals` is the proposals' ledger: the
proposer drafts the accrual on the month's last day and its reversal on the next month's first,
and only the approver posts the two."""

from collections.abc import Mapping
from datetime import date, timedelta
from decimal import Decimal
from typing import Any

from workflow.erp import identities
from workflow.erp.odoo import Odoo

# Debit the expense, credit what is owed; the reversal swaps them.
ACCOUNTS = ("expense", "liability_current")


def proposal(
    requester: Mapping[str, Any], month: str, amount: Decimal, description: str
) -> dict[str, Any]:
    return {
        "kind": "accrual",
        "requester": dict(requester),
        "month": month,
        "amount": format(amount, "f"),
        "description": description,
    }


def dates(month: str) -> tuple[date, date]:
    """The month's last day and the next month's first."""
    first = date.fromisoformat(f"{month}-01")
    following = (first + timedelta(days=32)).replace(day=1)
    return following - timedelta(days=1), following


class Accruals:
    def __init__(self, proposer: Odoo, approver: Odoo, drafting: int, posting: int) -> None:
        self.proposer = proposer
        self.approver = approver
        self.drafting = drafting
        self.posting = posting

    def draft(self, run: str, proposal: Mapping[str, Any]) -> str:
        """The accrual's and its reversal's entry ids; a rerun drafts only what is missing."""
        erp = self.proposer
        [journal] = erp.execute("account.journal", "search", [("type", "=", "general")], limit=1)
        kinds = [("account_type", "in", list(ACCOUNTS))]
        found = erp.execute("account.account", "search_read", kinds, fields=["account_type"])
        debit, credit = ({a["account_type"]: a["id"] for a in found}[kind] for kind in ACCOUNTS)
        amount = float(Decimal(proposal["amount"]))
        ids = []
        for day, ref, (to, back) in zip(
            dates(proposal["month"]),
            (f"accrual {run}", f"accrual {run} reversal"),
            ((debit, credit), (credit, debit)),
            strict=True,
        ):
            if drafted := erp.execute("account.move", "search", [("ref", "=", ref)]):
                ids += drafted
                continue
            name = proposal["description"]
            lines = [
                {"account_id": to, "name": name, "debit": amount},
                {"account_id": back, "name": name, "credit": amount},
            ]
            entry = {"journal_id": journal, "date": day.isoformat(), "ref": ref, "lines": lines}
            ids.append(identities.draft(erp, self.drafting, entry))
        return "/".join(map(str, ids))

    def post(self, draft: str) -> None:
        identities.post(self.approver, self.posting, [int(i) for i in draft.split("/")])
