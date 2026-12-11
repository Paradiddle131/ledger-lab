"""Accruals for goods or services received but not yet invoiced, each drafted with its reversal.

`proposal` asks to accrue an amount at a month's end; `Accruals` is the proposals' ledger: the
proposer drafts the accrual on the month's last day and its reversal on the next month's first,
and only the approver posts the two."""

from collections.abc import Mapping
from datetime import date, timedelta
from decimal import Decimal
from typing import Any

from workflow.approval import Refused
from workflow.erp import identities
from workflow.erp.odoo import Odoo

# Debit the expense, credit what is owed; the reversal swaps them.
ACCOUNTS = ("expense", "liability_current")
LOCKS = ["fiscalyear_lock_date", "hard_lock_date"]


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


def amount(booked: float, asked: Mapping[str, Any]) -> Decimal:
    """The ERP's amount to the asked amount's places, so equal amounts hash alike."""
    return Decimal(str(booked)).quantize(Decimal(asked["amount"]))


def _line(line: Mapping[str, Any]) -> tuple[str, str, float, float]:
    return (line["account_type"], line["name"], line["debit"], line["credit"])


def _entries(proposal: Mapping[str, Any]) -> list[tuple[str, list[tuple[str, str, float, float]]]]:
    """Each entry's date and lines, as `Accruals.draft` writes them."""
    amount, name = float(Decimal(proposal["amount"])), proposal["description"]
    return [
        (day.isoformat(), sorted([(to, name, amount, 0.0), (back, name, 0.0, amount)]))
        for day, (to, back) in zip(
            dates(proposal["month"]), (ACCOUNTS, ACCOUNTS[::-1]), strict=True
        )
    ]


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

    def rebuild(self, asked: Mapping[str, Any], draft: str) -> dict[str, Any]:
        """The proposal the drafted entries carry, refused once posted or in a closed month."""
        erp = self.approver
        ids = [int(i) for i in draft.split("/")]
        fields = ["date", "state", "company_id"]
        moves = sorted(erp.execute("account.move", "read", ids, fields), key=lambda m: m["date"])
        [company] = erp.execute("res.company", "read", [moves[0]["company_id"][0]], LOCKS)
        if any(m["state"] != "draft" for m in moves) or any(
            company[lock] and moves[0]["date"] <= company[lock] for lock in LOCKS
        ):
            raise Refused("the accrual is no longer a draft in an open month")
        fields = ["move_id", "account_type", "name", "debit", "credit"]
        lines = erp.execute("account.move.line", "search_read", [("move_id", "in", ids)], fields)
        found = [
            (m["date"], sorted(_line(x) for x in lines if x["move_id"][0] == m["id"]))
            for m in moves
        ]
        debit = next((x for x in found[0][1] if x[0] == ACCOUNTS[0]), ("", "", 0.0, 0.0))
        month = moves[0]["date"][:7]
        books = proposal(asked["requester"], month, amount(debit[2], asked), debit[1])
        if found != _entries(books):
            raise Refused("the drafted entries are not one accrual and its reversal")
        return books

    def post(self, draft: str) -> None:
        identities.post(self.approver, self.posting, [int(i) for i in draft.split("/")])
