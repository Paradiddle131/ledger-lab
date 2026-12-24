"""Accruals for goods or services received but not yet invoiced, each drafted with its reversal.

`proposal` asks to accrue an amount at a month's end; `Accruals` is the proposals' ledger: the
proposer drafts the accrual on the month's last day and its reversal on the next month's first,
and only the approver posts the two."""

from collections.abc import Mapping, Sequence
from datetime import date, timedelta
from decimal import Decimal
from typing import Any

from workflow.approval import Refused
from workflow.erp import identities
from workflow.erp.odoo import Odoo

# Debit expenses, credit bills to receive; the reversal swaps them.
ACCOUNTS = ("600000", "211100")
# A bill this close to the usual amount is that bill repriced.
REPRICED = 0.1
LOCKS = ["fiscalyear_lock_date", "hard_lock_date"]


def proposal(
    requester: Mapping[str, Any],
    month: str,
    amount: Decimal,
    description: str,
    vendor: str | None = None,
    bills: Sequence[str] = (),
) -> dict[str, Any]:
    return {
        "kind": "accrual",
        "requester": dict(requester),
        "month": month,
        "amount": format(amount, "f"),
        "description": description,
        "vendor": vendor,
        "bills": list(bills),
    }


def dates(month: str) -> tuple[date, date]:
    """The month's last day and the next month's first."""
    first = date.fromisoformat(f"{month}-01")
    following = (first + timedelta(days=32)).replace(day=1)
    return following - timedelta(days=1), following


def expected(proposal: Mapping[str, Any]) -> list[tuple[str, dict[str, Any], dict[str, Decimal]]]:
    """The posting's movement of `posted_amount` per account: its month, the next, no other."""
    amount, (debit, credit) = Decimal(proposal["amount"]), ACCOUNTS
    first, second = (day.replace(day=1) for day in dates(proposal["month"]))
    end = (second + timedelta(days=32)).replace(day=1)
    outside = f"ledger.posting_date < DATE '{first}' OR ledger.posting_date >= DATE '{end}'"
    query = {"metrics": ["posted_amount"], "dimensions": ["ledger.account"], "filters": [outside]}
    found = [("posted_amount:elsewhere", query, {})]
    for name, day, sign in zip(
        ("month", "next_month"), dates(proposal["month"]), (1, -1), strict=True
    ):
        start = day.replace(day=1)
        end = (start + timedelta(days=32)).replace(day=1)
        bounds = f"ledger.posting_date >= DATE '{start}' AND ledger.posting_date < DATE '{end}'"
        query = {
            "metrics": ["posted_amount"],
            "dimensions": ["ledger.account"],
            "filters": [bounds],
        }
        found.append(
            (f"posted_amount:{name}", query, {debit: sign * amount, credit: -sign * amount})
        )
    return found


Line = tuple[int, Any, str, float, float, Any]


def _line(line: Mapping[str, Any]) -> Line:
    partner = line["partner_id"] and line["partner_id"][0]
    analytic = line["analytic_distribution"] or None
    return (line["account_id"][0], partner, line["name"], line["debit"], line["credit"], analytic)


def targets(erp: Odoo) -> tuple[int, int, int]:
    """The general journal and the debit and credit accounts an accrual is drafted to."""
    [journal] = erp.execute("account.journal", "search", [("type", "=", "general")], limit=1)
    codes = [("code", "in", list(ACCOUNTS))]
    found = erp.execute("account.account", "search_read", codes, fields=["code"])
    debit, credit = ({a["code"]: a["id"] for a in found}[code] for code in ACCOUNTS)
    return journal, debit, credit


def partner(erp: Odoo, proposal: Mapping[str, Any]) -> Any:
    """The vendor's partner, False for none."""
    if not (vendor := proposal.get("vendor")):
        return False
    if not (found := erp.execute("res.partner", "search", [("name", "=", vendor)], limit=1)):
        raise Refused("the accrual's vendor is not in the books")
    return found[0]


def _entries(
    proposal: Mapping[str, Any], journal: int, debit: int, credit: int, vendor: Any
) -> list[tuple[int, str, list[Line]]]:
    """Each entry's journal, date and lines, as `Accruals.draft` writes them."""
    amount, name = float(Decimal(proposal["amount"])), proposal["description"]
    return [
        (
            journal,
            day.isoformat(),
            sorted(
                [(to, vendor, name, amount, 0.0, None), (back, vendor, name, 0.0, amount, None)]
            ),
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
        ids = []
        refs = (f"accrual {run}", f"accrual {run} reversal")
        entries = _entries(proposal, *targets(erp), partner(erp, proposal))
        for ref, (journal, day, lines) in zip(refs, entries, strict=True):
            if drafted := erp.execute("account.move", "search", [("ref", "=", ref)]):
                ids += drafted
                continue
            written = [
                {"account_id": a, "name": n, "debit": d, "credit": c}
                | ({"partner_id": p} if p else {})
                for a, p, n, d, c, _ in lines
            ]
            entry = {"journal_id": journal, "date": day, "ref": ref, "lines": written}
            ids.append(identities.draft(erp, self.drafting, entry))
        return "/".join(map(str, ids))

    def rebuild(self, asked: Mapping[str, Any], draft: str) -> dict[str, Any]:
        """The proposal, refused once posted, accrued or billed, in a closed month, or unlike what
        `draft` writes in any journal, date, account, vendor, name, amount or analytic."""
        erp = self.approver
        ids = [int(i) for i in draft.split("/")]
        fields = ["date", "state", "company_id", "journal_id"]
        moves = sorted(erp.execute("account.move", "read", ids, fields), key=lambda m: m["date"])
        if len(moves) != len(ids) or any(m["state"] != "draft" for m in moves):
            raise Refused("the accrual is no longer a draft")
        [company] = erp.execute("res.company", "read", [moves[0]["company_id"][0]], LOCKS)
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
        vendor = partner(erp, asked)
        if found != _entries(asked, journal, debit, credit, vendor):
            raise Refused("the drafted entries are not the accrual and reversal it drafts")
        if vendor:
            self._unsettled(asked, debit, vendor)
        return dict(asked)

    def _unsettled(self, asked: Mapping[str, Any], debit: int, vendor: int) -> None:
        amount, (last, _) = float(asked["amount"]), dates(asked["month"])
        posted = [("move_id.state", "=", "posted"), ("partner_id", "=", vendor)]
        accrued = [("move_id.move_type", "=", "entry"), ("move_id.reversal_move_ids", "=", False)]
        accrued += [("date", "=", last.isoformat()), ("account_id", "=", debit)]
        if self.approver.execute(
            "account.move.line", "search", [*posted, *accrued, ("debit", "=", amount)], limit=1
        ):
            raise Refused(f"{asked['vendor']}'s bill of {asked['month']} is already accrued")
        billed = [("state", "!=", "cancel"), ("partner_id", "=", vendor)]
        billed += [("move_type", "=", "in_invoice")]
        billed += [("invoice_date", ">=", f"{asked['month']}-01")]
        billed += [("invoice_date", "<=", last.isoformat())]
        billed += [("amount_total", ">=", amount * (1 - REPRICED))]
        billed += [("amount_total", "<=", amount * (1 + REPRICED))]
        if self.approver.execute("account.move", "search", billed, limit=1):
            raise Refused(f"{asked['vendor']}'s bill of {asked['month']} arrived")

    def post(self, draft: str) -> None:
        identities.post(self.approver, self.posting, [int(i) for i in draft.split("/")])
