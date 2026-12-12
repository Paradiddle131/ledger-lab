"""Found and missed per proposal rule, on cases planted in a copy of the books.

`python -m workflow.plants <warehouse> [--per-shape N] [--seed S]` prints JSON per rule and shape.
Duplicates follow commercial checkers' patterns: all fields equal, then one off at a time. Seeds
are real payments to named vendors, one shape each, so plants never match one another."""

import argparse
import json
import shutil
import sys
import tempfile
from collections.abc import Sequence
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import duckdb

from agent.evals.report import wilson
from workflow.proposals import duplicates, over_award

DUPLICATE_SHAPES: tuple[str, ...] = (
    "exact",
    "reference_off",
    "amount_off",
    "date_off",
    "vendor_off",
)
OVER_SHAPES: tuple[str, ...] = ("crosses", "crosses_shared_day", "crosses_undated", "contract_off")
SEEDS = """
select payment_key, vendor_name, amount, payment_date, document_number
from int_chicago__payments
where not is_repeat and not vendor_is_hashed and payment_date is not null and amount >= 1
    and document_number is not null and document_number <> 'Multiple'
order by hash(payment_key || ?), payment_key
limit ?
"""
COPY_ROW = "insert into int_chicago__payments select * replace ({}) from int_chicago__payments"
RECONCILED = """
insert into chicago_contract_reconciliation by name
select ? as contract_number, true as in_contracts_table, ? as award_held_to,
    0.05 as rounding_allowance, 'unexplained' as break_class, 0 as revision_count,
    ? as payment_rows, ? as paid, ? as difference
"""


def mistype(text: str) -> str:
    """Swap the last two characters, or add one where they are equal."""
    if len(text) > 1 and text[-1] != text[-2]:
        return text[:-2] + text[-1] + text[-2]
    return text + "1"


def plant_payment(db: duckdb.DuckDBPyConnection, seed: str, key: str, **values: Any) -> None:
    columns = ", ".join(f"? as {name}" for name in ("payment_key", *values))
    db.execute(COPY_ROW.format(columns) + " where payment_key = ?", [key, *values.values(), seed])


def plant_duplicate(db: duckdb.DuckDBPyConnection, shape: str, row: tuple[Any, ...]) -> str:
    seed, vendor, amount, paid_on, document = row
    off = {
        "exact": {},
        "reference_off": {"document_number": mistype(document)},
        "amount_off": {"amount": (amount * Decimal("1.01")).quantize(Decimal("0.01"))},
        "date_off": {"payment_date": paid_on + timedelta(days=3)},
        "vendor_off": {"vendor_name": vendor[:-1] if vendor.endswith(".") else vendor + "."},
    }[shape]
    key = f"plant-{shape}-{seed}"
    plant_payment(db, seed, key, **off)
    return key


def plant_over_award(db: duckdb.DuckDBPyConnection, shape: str, row: tuple[Any, ...]) -> list[str]:
    """Plant a contract and its payments; returns the payments the rule should hold."""
    seed, _, amount, paid_on, _ = row
    award, contract = amount.quantize(Decimal("0.01")), f"plant-{shape}-{seed}"
    first, part = (award * Decimal("0.6")).quantize(Decimal("0.01")), Decimal("0.3")
    later = paid_on + timedelta(days=10)
    crossing = {
        "crosses": [(first, later)],
        "crosses_shared_day": [(award * part, later), (award * part, later)],
        "crosses_undated": [(first, None)],
        "contract_off": [(first, later)],
    }[shape]
    payments = [(f"{contract}-0", first, paid_on)]
    payments += [(f"{contract}-{n}", a, d) for n, (a, d) in enumerate(crossing, 1)]
    # The mistyped payment reconciles under its own number, so the contract stays under award.
    paid = first if shape == "contract_off" else sum((a for _, a, _ in payments), Decimal(0))
    db.execute(RECONCILED, [contract, award, len(payments), paid, paid - award])
    for n, (key, value, day) in enumerate(payments):
        number = mistype(contract) if shape == "contract_off" and n else contract
        year = paid_on.year if day is None else None
        values = {"contract_number": number, "amount": value, "payment_date": day}
        values["document_number"] = key
        plant_payment(db, seed, key, **values, rolled_up_year=year)
    return [key for key, _, _ in payments[1:]]


def score(rule: str, planted: int, found: int) -> dict[str, Any]:
    low, high = wilson(found, planted)
    row = {"rule": rule, "planted": planted, "found": found, "missed": planted - found}
    return row | {"low": round(low, 4), "high": round(high, 4)}


def measure(warehouse: Path, per_shape: int, seed: int) -> dict[str, Any]:
    with tempfile.TemporaryDirectory() as folder:
        copy = Path(folder) / "planted.duckdb"
        shutil.copyfile(warehouse, copy)
        with duckdb.connect(str(copy)) as db:
            wanted = per_shape * (len(DUPLICATE_SHAPES) + len(OVER_SHAPES))
            rows = db.execute(SEEDS, [str(seed), wanted]).fetchall()
            shapes = [*DUPLICATE_SHAPES, *OVER_SHAPES]
            # One case per seed: a shared-day contract counts once, found when both are held.
            planted: dict[str, list[tuple[list[str], str]]] = {shape: [] for shape in shapes}
            for n, seed_row in enumerate(rows):
                shape = shapes[n % len(shapes)]
                if shape in DUPLICATE_SHAPES:
                    keys = [plant_duplicate(db, shape, seed_row)]
                else:
                    keys = plant_over_award(db, shape, seed_row)
                planted[shape].append((keys, seed_row[0]))
        duplicate_flags = {f.payment: f for f in duplicates.flags(copy)}
        held = {f.payment for f in over_award.flags(copy)}

    def found_by(rule: str, keys: list[str], seed_key: str) -> bool:
        if rule == "over_award":
            return held.issuperset(keys)
        flag = duplicate_flags.get(keys[0])
        if flag is None or seed_key not in flag.earlier:
            return False
        return rule == "any_duplicate_rule" or rule in flag.rules

    proposals: dict[str, tuple[str, ...]] = dict.fromkeys(
        (*duplicates.RULES, "any_duplicate_rule"), DUPLICATE_SHAPES
    ) | {"over_award": OVER_SHAPES}
    by_shape = []
    for shape in (*DUPLICATE_SHAPES, *OVER_SHAPES):
        row: dict[str, Any] = {"shape": shape, "planted": len(planted[shape])}
        for rule in (rule for rule, shapes in proposals.items() if shape in shapes):
            row[rule] = sum(found_by(rule, *p) for p in planted[shape])
        by_shape.append(row)
    rules = [
        score(
            rule,
            sum(row["planted"] for row in by_shape if row["shape"] in shapes),
            sum(row[rule] for row in by_shape if row["shape"] in shapes),
        )
        for rule, shapes in proposals.items()
    ]
    return {"seed": seed, "per_shape": per_shape, "rules": rules, "shapes": by_shape}


def main(argv: Sequence[str]) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("warehouse", type=Path, help="the DuckDB warehouse to copy")
    parser.add_argument("--per-shape", type=int, default=20, help="seeds per shape, at most")
    parser.add_argument("--seed", type=int, default=0, help="orders the seeds")
    args = parser.parse_args(argv)
    print(json.dumps(measure(args.warehouse, args.per_shape, args.seed), indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
