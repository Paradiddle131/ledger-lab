"""One landed month's close against the ERP, measured on cases planted in a copy.

`python -m workflow.close <warehouse> <YYYY-MM> [--per-shape N]` proposes every kind the rules
have for the month, drafts each bound kind in the ERP (`LEDGER_LAB_ERP_*`), refuses the rest,
runs the detections over the run's audit log, printing one JSON row. Nothing
posts: no approver signs."""

import argparse
import json
import re
import shutil
import sys
import tempfile
import time
from collections import Counter
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import duckdb
from langgraph.checkpoint.memory import InMemorySaver

from agent.audit import FileLog
from ingest.individuals import hash_key
from operations.detect import detect
from semantics import actions
from workflow import plants
from workflow.engine import Ledger, Workflow
from workflow.erp import identities, odoo, post
from workflow.evidence import Evidence
from workflow.proposals import accrual, duplicates, missing_bill, over_award, vendor_merge
from workflow.screening import release

LAST_SEED_DAY = 18
MONTH = re.compile(r"[0-9]{4}-(0[1-9]|1[0-2])")
REQUESTER = {"persona": "accountant-chicago", "session": "month-close", "turn": 1}


def planted(copy: Path, month: str, per_shape: int) -> dict[str, list[set[str]]]:
    """Plants dated in `month`: the keys each rule should flag, per rule."""
    found: dict[str, list[set[str]]] = {"duplicates": [], "over_award": [], "missing_bill": []}
    with duckdb.connect(str(copy)) as db:
        shapes = [*plants.DUPLICATE_SHAPES, "crosses"]
        rows = db.execute(plants.SEEDS, [month, "0", 10 * per_shape * len(shapes)]).fetchall()
        # A plant's later payment comes up to ten days after its seed: keep it in the month.
        rows = [r for r in rows if r[3].day <= LAST_SEED_DAY][: per_shape * len(shapes)]
        for n, row in enumerate(rows):
            if (shape := shapes[n % len(shapes)]) == "crosses":
                found["over_award"].append(set(plants.plant_over_award(db, shape, row)))
            else:
                found["duplicates"].append({plants.plant_duplicate(db, shape, row)})
        for row in db.execute(plants.MONTHLY_SEEDS, [month, "0", "0"]).fetchall()[:per_shape]:
            found["missing_bill"].append(plants.plant_accrual(db, "missing", row)[1])
    return found


def drafts(erp: odoo.Odoo, warehouse: Path) -> dict[str, Ledger]:
    """The ERP's ledger per action its binding binds; the close runs as the ERP's admin."""
    ledgers = {
        "merge_vendors": lambda: vendor_merge.Merges(
            identities.as_persona("proposer"),
            identities.as_persona("approver"),
            identities.action(erp, "merge_vendors_action"),
            lambda: vendor_merge.matches(warehouse, identities.ENTITY),
        ),
        "accrual": lambda: accrual.Accruals(
            identities.as_persona("proposer"),
            identities.as_persona("approver"),
            identities.action(erp, "draft_entry"),
            identities.action(erp, "post_entries_action"),
        ),
    }
    return {kind: ledgers[kind]() for kind in actions.bound("odoo") if kind in ledgers}


def flagged(
    books: Path, month: str
) -> tuple[list[duplicates.Flag], list[over_award.Flag], list[missing_bill.Due]]:
    held = [f for f in duplicates.flags(books) if f.paid_on.startswith(month)]
    over = [f for f in over_award.flags(books) if f.paid_on.startswith(month)]
    return held, over, missing_bill.due(books, month)


def close(
    warehouse: Path,
    month: str,
    per_shape: int,
    ledgers: Mapping[str, Ledger],
    folder: Path,
    key: bytes,
) -> dict[str, Any]:
    started = time.monotonic()
    copy = folder / "planted.duckdb"
    shutil.copyfile(warehouse, copy)
    plants_by_rule = planted(copy, month, per_shape)
    held, over, due = flagged(copy, month)
    # What it proposes comes from the books themselves: a plant is no one's bill.
    real_held, real_over, real_due = flagged(warehouse, month)
    proposals = [duplicates.proposal(f, REQUESTER) for f in real_held]
    proposals += [over_award.proposal(f, REQUESTER) for f in real_over]
    proposals += [missing_bill.proposal(d, REQUESTER) for d in real_due]
    matches = vendor_merge.matches(warehouse, identities.ENTITY)
    proposals += [vendor_merge.proposal(m, REQUESTER) for m in matches]

    if "accrual" in ledgers:
        post.vendors(odoo.admin(), {d.vendor for d in real_due})
    log = folder / "audit.log"
    evidence = Evidence(FileLog(log, folder / "kept"), release())
    workflows = {k: Workflow(v, InMemorySaver(), {}, evidence, key) for k, v in ledgers.items()}
    refused: Counter[str] = Counter()
    for proposal in proposals:
        try:
            if proposal["kind"] not in workflows:
                raise LookupError(f"{proposal['kind']} is unbound")
            workflows[proposal["kind"]].propose(proposal)
        except (LookupError, PermissionError, RuntimeError) as why:  # RuntimeError: ERP refused
            refused[f"{proposal['kind']}: {type(why).__name__}"] += 1

    cited = [set(d.bills) for d in due]
    proposed = {"duplicates": {f.payment for f in held}, "over_award": {f.payment for f in over}}
    found = {
        rule: sum(
            any(keys & bills for bills in cited)
            if rule == "missing_bill"
            else keys <= proposed[rule]
            for keys in planted_keys
        )
        for rule, planted_keys in plants_by_rule.items()
    }
    rules = Counter(rule for f in held for rule in f.rules) | Counter(over_award=len(over))
    return {
        "month": month,
        "proposals": dict(Counter(p["kind"] for p in proposals)),
        "refused_drafts": dict(refused),
        "flags": dict(rules) | {"missing_bill": len(due)},
        "plants": {
            rule: {"planted": len(keys), "found": found[rule], "missed": len(keys) - found[rule]}
            for rule, keys in plants_by_rule.items()
        },
        "detections": {title: len(hits) for title, hits in detect(log).items()}
        if log.exists()
        else {},
        "seconds": round(time.monotonic() - started, 1),
    }


def main(argv: Sequence[str]) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("warehouse", type=Path)
    parser.add_argument("month", help="YYYY-MM")
    parser.add_argument("--per-shape", type=int, default=2, help="plants per shape")
    args = parser.parse_args(argv)
    if not MONTH.fullmatch(args.month):
        parser.error("the month is YYYY-MM")
    erp = odoo.admin()
    with tempfile.TemporaryDirectory() as folder:
        ledgers = drafts(erp, args.warehouse)
        row = close(args.warehouse, args.month, args.per_shape, ledgers, Path(folder), hash_key())
        print(json.dumps(row))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
