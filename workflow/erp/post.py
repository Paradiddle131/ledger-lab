"""Posts one fiscal year of Chicago's payments to the ERP as paid vendor bills.

`python -m workflow.erp.post --entity chicago --year <y>` reads `LEDGER_LAB_DUCKDB_PATH`. A row's
`payment_key` is its bill's only identity, so a rerun creates nothing, but a rebuild under another
hash key, a vendor merge or two runs at once post again.
"""

import argparse
import os
from collections import defaultdict
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

import duckdb

from workflow.erp import odoo

ENTITY = "chicago"
BATCH = 500
# The ERP stops a request after 120 s and pays about five bills a second.
PAYMENTS = 100
BILL_TYPES = ["in_invoice", "in_refund"]
# Repeats are one payment served under a second name; rolled-up rows have no day or voucher;
# a zero row moves no money and Odoo marks its bill paid with no payment.
ROWS = """
select payment_key, document_number, contract_number, vendor_name, payment_date, amount
from main.int_chicago__payments
where entity_id = ? and fiscal_year = ? and not is_repeat and not is_rolled_up and amount <> 0
order by payment_date, payment_key
"""


@dataclass(frozen=True)
class Row:
    payment_key: str
    document_number: str | None
    contract_number: str | None
    vendor_name: str
    payment_date: date
    amount: Decimal


@dataclass(frozen=True)
class Posted:
    vendors: int
    bills: int
    payments: int


def rows(warehouse: Path, entity: str, year: int) -> list[Row]:
    if entity != ENTITY:
        raise ValueError(f"the ERP keeps {ENTITY}'s books only, not {entity}'s")
    with duckdb.connect(str(warehouse), read_only=True) as db:
        return [Row(*r) for r in db.execute(ROWS, [entity, year]).fetchall()]


def chunks(items: Sequence[Any], size: int = BATCH) -> Iterator[Sequence[Any]]:
    for start in range(0, len(items), size):
        yield items[start : start + size]


def vendors(erp: odoo.Odoo, names: set[str]) -> tuple[dict[str, int], int]:
    found: dict[str, int] = {}
    for part in chunks(sorted(names), 1000):
        for p in erp.execute(
            "res.partner", "search_read", [("name", "in", list(part))], fields=["name"]
        ):
            found.setdefault(p["name"], p["id"])
    missing = sorted(names - set(found))
    for part in chunks(missing):
        values = [{"name": n, "supplier_rank": 1, "is_company": True} for n in part]
        found |= dict(zip(part, erp.execute("res.partner", "create", values), strict=True))
    return found, len(missing)


def one(erp: odoo.Odoo, model: str, domain: list[Any]) -> int:
    [found] = erp.execute(model, "search", domain, limit=1)
    return found


def bills(erp: odoo.Odoo, keys: Sequence[str]) -> dict[str, dict[str, Any]]:
    found: dict[str, dict[str, Any]] = {}
    fields = ["payment_reference", "state", "payment_state", "move_type", "invoice_date"]
    for part in chunks(keys, 1000):
        domain = [("payment_reference", "in", list(part)), ("move_type", "in", BILL_TYPES)]
        for bill in erp.execute("account.move", "search_read", domain, fields=fields):
            found[bill["payment_reference"]] = bill
    return found


def bill(row: Row, vendor: int, journal: int, expense: int) -> dict[str, Any]:
    line = {
        "name": f"Voucher {row.document_number}",
        "quantity": 1,
        "price_unit": float(abs(row.amount)),
        "account_id": expense,
        "tax_ids": [(6, 0, [])],
    }
    return {
        "move_type": "in_refund" if row.amount < 0 else "in_invoice",
        "partner_id": vendor,
        "journal_id": journal,
        "invoice_date": row.payment_date.isoformat(),
        "date": row.payment_date.isoformat(),
        "ref": row.document_number,
        "payment_reference": row.payment_key,
        "invoice_origin": row.contract_number,
        "invoice_line_ids": [(0, 0, line)],
    }


def post(erp: odoo.Odoo, source: Sequence[Row]) -> Posted:
    """Creates what is missing, posts drafts and pays unpaid bills: a rerun resumes."""
    by_vendor, new_vendors = vendors(erp, {r.vendor_name for r in source})
    purchases = one(erp, "account.journal", [("type", "=", "purchase")])
    bank = one(erp, "account.journal", [("type", "=", "bank")])
    expense = one(erp, "account.account", [("account_type", "=", "expense")])
    have = bills(erp, [r.payment_key for r in source])
    missing = [r for r in source if r.payment_key not in have]
    for part in chunks(missing):
        values = [bill(r, by_vendor[r.vendor_name], purchases, expense) for r in part]
        erp.execute("account.move", "create", values)
    have = bills(erp, [r.payment_key for r in source])
    drafts = [b["id"] for b in have.values() if b["state"] == "draft"]
    for part in chunks(drafts):
        erp.execute("account.move", "action_post", list(part))
    have = bills(erp, [r.payment_key for r in source])
    unpaid: dict[tuple[str, str], list[int]] = defaultdict(list)
    for b in have.values():
        if b["state"] == "posted" and b["payment_state"] == "not_paid":
            unpaid[(b["invoice_date"], b["move_type"])].append(b["id"])
    paid = 0
    for (day, _), ids in sorted(unpaid.items()):
        for part in chunks(ids, PAYMENTS):
            context = {"active_model": "account.move", "active_ids": list(part)}
            values = {"payment_date": day, "journal_id": bank, "group_payment": False}
            wizard = erp.execute("account.payment.register", "create", values, context=context)
            erp.execute(
                "account.payment.register", "action_create_payments", [wizard], context=context
            )
            paid += len(part)
    return Posted(new_vendors, len(missing), paid)


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="python -m workflow.erp.post")
    parser.add_argument("--entity", required=True)
    parser.add_argument("--year", required=True, type=int)
    args = parser.parse_args(argv)
    warehouse = Path(os.environ.get("LEDGER_LAB_DUCKDB_PATH", "models/target/ledger_lab.duckdb"))
    source = rows(warehouse, args.entity, args.year)
    if not source:
        raise SystemExit(f"post: no {args.entity} rows in fiscal {args.year}")
    done = post(odoo.admin(), source)
    print(
        f"post: {len(source)} rows of {args.year}; created {done.vendors} vendors,"
        f" {done.bills} bills, {done.payments} payments"
    )


if __name__ == "__main__":
    main()
