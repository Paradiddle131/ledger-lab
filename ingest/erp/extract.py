"""Lands a year of the ERP's posted journal lines from source rows, as `erp-journal-lines`.

`python -m ingest.erp.extract --year <y>` reads, as the auditor, the year's posted bills keyed by a
`payment_key` (`workflow/erp/post.py`), the payments referencing that key and posted accruals. It
lands their lines as Parquet in `LEDGER_LAB_LANDING`, replacing the year landed before."""

import argparse
import hashlib
import tempfile
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import duckdb

from ingest import lineage
from ingest.fetch import land_files, landing, location
from workflow.erp import identities, odoo
from workflow.erp.post import BILL_TYPES, chunks

NAME = "erp-journal-lines"
# The sources whose rows `workflow/erp/post.py` posts, as the models declare (`posted_from`).
POSTED_FROM = ("chicago-payments",)
ACCRUAL_REFS = "accrual %"
# Reads through a persona that holds ledger read only, never the admin.
READER = "auditor"
COLUMNS = (
    "entity_id varchar, journal_entry varchar, journal_line bigint, posting_date date,"
    " account varchar, debit decimal(18, 2), credit decimal(18, 2), currency varchar,"
    " source_document_id varchar"
)


def moves(erp: odoo.Odoo, year: int) -> dict[int, tuple[str, str]]:
    """Each kept entry's id: its name and source key (an accrual's is its ref)."""
    fields = ["name", "payment_reference"]
    dated = [
        ("state", "=", "posted"),
        ("date", ">=", f"{year}-01-01"),
        ("date", "<=", f"{year}-12-31"),
    ]
    domain = [*dated, ("move_type", "in", BILL_TYPES), ("payment_reference", "!=", False)]
    bills = erp.execute("account.move", "search_read", domain, fields=fields)
    kept = {b["id"]: (b["name"], b["payment_reference"]) for b in bills}
    keys = sorted({key for _, key in kept.values()})
    for part in chunks(keys, 1000):
        domain = [*dated, ("move_type", "=", "entry"), ("ref", "in", list(part))]
        for p in erp.execute("account.move", "search_read", domain, fields=["name", "ref"]):
            kept[p["id"]] = (p["name"], p["ref"])
    domain = [*dated, ("move_type", "=", "entry"), ("ref", "=like", ACCRUAL_REFS)]
    for a in erp.execute("account.move", "search_read", domain, fields=["name", "ref"]):
        kept[a["id"]] = (a["name"], a["ref"])
    return kept


def lines(erp: odoo.Odoo, kept: dict[int, tuple[str, str]]) -> list[tuple[Any, ...]]:
    codes = {
        a["id"]: a["code"]
        for a in erp.execute("account.account", "search_read", [], fields=["code"])
    }
    fields = ["move_id", "date", "account_id", "debit", "credit", "currency_id"]
    found = []
    for part in chunks(sorted(kept), 1000):
        for x in erp.execute(
            "account.move.line", "search_read", [("move_id", "in", list(part))], fields=fields
        ):
            name, key = kept[x["move_id"][0]]
            found.append(
                (
                    identities.ENTITY,
                    name,
                    x["id"],
                    x["date"],
                    codes[x["account_id"][0]],
                    x["debit"],
                    x["credit"],
                    x["currency_id"][1],
                    key,
                )
            )
    return found


def parquet(rows: Sequence[tuple[Any, ...]]) -> bytes:
    with tempfile.TemporaryDirectory() as folder, duckdb.connect() as db:
        db.execute(f"create table lines ({COLUMNS})")
        if rows:
            db.executemany("insert into lines values (?, ?, ?, ?, ?, ?, ?, ?, ?)", rows)
        out = Path(folder) / NAME
        db.table("lines").order("journal_line").write_parquet(str(out))
        return out.read_bytes()


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="python -m ingest.erp.extract")
    parser.add_argument("--year", required=True, type=int)
    year = parser.parse_args(argv).year
    erp = identities.as_persona(READER)
    found = lines(erp, moves(erp, year))
    if not found:
        raise SystemExit(f"extract: no posted bills from source rows in {year}")
    data, place = parquet(found), landing()
    [landed] = land_files(NAME, place, {NAME: data})
    lineage.posted(NAME, POSTED_FROM, location(place), hashlib.sha256(data).hexdigest())
    print(f"extract: {len(found)} journal lines of {year} landed at {landed}")


if __name__ == "__main__":
    main()
