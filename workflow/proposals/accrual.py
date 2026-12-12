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


Line = tuple[int, Any, str, float, float, Any]


def _line(line: Mapping[str, Any]) -> Line:
    partner = line["partner_id"] and line["partner_id"][0]
    analytic = line["analytic_distribution"] or None
    return (line["account_id"][0], partner, line["name"], line["debit"], line["credit"], analytic)


def targets(erp: Odoo) -> tuple[int, int, int]:
    """The general journal and the debit and credit accounts an accrual is drafted to."""
    [journal] = erp.execute("account.journal", "search", [("type", "=", "general")], limit=1)
    kinds = [("account_type", "in", list(ACCOUNTS))]
    found = erp.execute("account.account", "search_read", kinds, fields=["account_type"])
    debit, credit = ({a["account_type"]: a["id"] for a in found}[kind] for kind in ACCOUNTS)
    return journal, debit, credit


def _entries(
    proposal: Mapping[str, Any], journal: int, debit: int, credit: int
) -> list[tuple[int, str, list[Line]]]:
    """Each entry's journal, date and lines, as `Accruals.draft` writes them."""
    amount, name = float(Decimal(proposal["amount"])), proposal["description"]
    return [
        (
            journal,
            day.isoformat(),
            sorted([(to, False, name, amount, 0.0, None), (back, False, name, 0.0, amount, None)]),
        )
        for day, (to, back) in zip(
            dates(proposal["month"]), ((debit, credit), (credit, debit)), strict=True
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
        journal, debit, credit = targets(erp)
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
        """The proposal the drafted entries carry, refused once posted, in a closed month, or
        unlike what `draft` writes in any journal, account, partner, currency or analytic."""
        erp = self.approver
        ids = [int(i) for i in draft.split("/")]
        fields = ["date", "state", "company_id", "journal_id", "currency_id"]
        moves = sorted(erp.execute("account.move", "read", ids, fields), key=lambda m: m["date"])
        [company] = erp.execute(
            "res.company", "read", [moves[0]["company_id"][0]], [*LOCKS, "currency_id"]
        )
        if any(m["state"] != "draft" or m["currency_id"] != company["currency_id"] for m in moves):
            raise Refused("the accrual is no longer a draft in the company's currency")
        if any(company[lock] and moves[0]["date"] <= company[lock] for lock in LOCKS):
            raise Refused(f"the accrual's month {moves[0]['date'][:7]} is closed")
        fields = ["move_id", "account_id", "partner_id", "name", "debit", "credit"]
        fields.append("analytic_distribution")
        lines = erp.execute("account.move.line", "search_read", [("move_id", "in", ids)], fields)
        found = [
            (
                m["journal_id"][0],
                m["date"],
                sorted(_line(x) for x in lines if x["move_id"][0] == m["id"]),
            )
            for m in moves
        ]
        journal, debit, credit = targets(erp)
        first = next((x for x in found[0][2] if x[0] == debit), (0, False, "", 0.0, 0.0, None))
        month = moves[0]["date"][:7]
        books = proposal(asked["requester"], month, amount(first[3], asked), first[2])
        if found != _entries(books, journal, debit, credit):
            raise Refused("the drafted entries are not the accrual and reversal it drafts")
        return books

    def post(self, draft: str) -> None:
        identities.post(self.approver, self.posting, [int(i) for i in draft.split("/")])
