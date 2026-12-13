"""Found and missed per proposal rule, on cases planted in a copy of the books.

`python -m workflow.plants <warehouse> [--per-shape N] [--seed S]` prints JSON per rule and shape.
Duplicates follow commercial checkers' patterns: all fields equal, then one off at a time. Seeds
are real payments to named vendors, one shape each. Accrual plants remove a monthly bill."""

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
from workflow.proposals import accrual, duplicates, missing_bill, over_award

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
    and strftime(payment_date, '%Y-%m') like ?
order by hash(payment_key || ?), payment_key
limit ?
"""
COPY_ROW = "insert into int_chicago__payments select * replace ({}) from int_chicago__payments"
ACCRUAL_SHAPES: tuple[str, ...] = ("missing", "ended", "drifting")
# A seed bill closes five months that each held one bill of its vendor and amount.
MONTHLY_SEEDS = """
with days as (
    select vendor_name, amount, payment_date, max(contract_number) as contract_number,
        year(payment_date) * 12 + month(payment_date) as month_number
    from int_chicago__payments
    where not is_repeat and not vendor_is_hashed and payment_date is not null and amount > 0
    group by vendor_name, amount, payment_date
),
steps as (
    select *, month_number - lag(month_number) over series as step,
        lag(contract_number) over series as contract_before
    from days
    window series as (partition by vendor_name, amount order by payment_date)
),
regular as (
    select *, count(*) filter (where step = 1) over (
        partition by vendor_name, amount order by payment_date
        rows between 4 preceding and current row
    ) = 5 as monthly
    from steps
)
select vendor_name, amount, payment_date, contract_before
from regular
where monthly and strftime(payment_date, '%Y-%m') like ?
qualify row_number() over (partition by vendor_name order by hash(payment_date::text || ?)) = 1
order by hash(vendor_name || ?), vendor_name
"""
REMOVE = """
delete from int_chicago__payments
where vendor_name = ? and amount = ? and payment_date >= ? and (? or payment_date <= ?)
"""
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


def plant_accrual(
    db: duckdb.DuckDBPyConnection, shape: str, row: tuple[Any, ...]
) -> tuple[str, set[str]]:
    """Remove a monthly bill (all later ones, for an ended contract); returns its month and the
    keys of the series' earlier bills."""
    vendor, amount, paid_on, contract = row
    month = paid_on.strftime("%Y-%m")
    first, last = paid_on.replace(day=1), accrual.dates(month)[0]
    earlier = "select payment_key from int_chicago__payments where vendor_name = ? and amount = ?"
    keys = {
        k
        for (k,) in db.execute(
            earlier + " and payment_date < ?", [vendor, amount, first]
        ).fetchall()
    }
    db.execute(REMOVE, [vendor, amount, first, shape == "ended", last])
    if shape == "ended":
        ends = "update int_chicago__contracts set last_ends_on = ? where contract_number = ?"
        db.execute(ends, [first - timedelta(days=1), contract])
    if shape == "drifting":
        # A price rising a little each month: the series no longer holds one amount.
        db.execute(
            """update int_chicago__payments set amount = amount + 0.01 * extract('month' from
            payment_date) + 0.12 * extract('year' from payment_date)
            where vendor_name = ? and amount = ? and payment_date < ?""",
            [vendor, amount, first],
        )
    return month, keys


def plant_accruals(
    db: duckdb.DuckDBPyConnection, per_shape: int, seed: int
) -> list[tuple[str, tuple[Any, ...], str, set[str]]]:
    """Each plant's shape, seed row (vendor, amount, date, contract), month and earlier keys."""
    rows = db.execute(MONTHLY_SEEDS, ["%", str(seed), str(seed)]).fetchall()
    # Only a contract can say a vendor ended, so ended plants take seeds with one first.
    ended = [r for r in rows if r[3] is not None][:per_shape]
    rest = [r for r in rows if r not in ended][: 2 * per_shape]
    shapes = [("ended", r) for r in ended]
    shapes += [(("missing", "drifting")[n % 2], r) for n, r in enumerate(rest)]
    return [(shape, r, *plant_accrual(db, shape, r)) for shape, r in shapes]


def accrual_scores(name: str, hits: list[tuple[str, bool]]) -> dict[str, Any]:
    """Found among removed bills, proposed among ended contracts, and the shape outside reach."""
    counts = {shape: [hit for s, hit in hits if s == shape] for shape in ACCRUAL_SHAPES}
    return {
        "found": score(name, len(counts["missing"]), sum(counts["missing"])),
        "false_proposals": score("ended_contract", len(counts["ended"]), sum(counts["ended"])),
        "outside_rule": score("drifting_amount", len(counts["drifting"]), sum(counts["drifting"])),
    }


def measure_accruals(warehouse: Path, per_shape: int, seed: int) -> dict[str, Any]:
    with tempfile.TemporaryDirectory() as folder:
        copy = Path(folder) / "planted.duckdb"
        shutil.copyfile(warehouse, copy)
        with duckdb.connect(str(copy)) as db:
            planted = plant_accruals(db, per_shape, seed)
        months = {month for _, _, month, _ in planted}
        due = [d for m in months for d in missing_bill.due(copy, m)]
    hits = [
        (shape, any(d.month == month and keys.intersection(d.bills) for d in due))
        for shape, _, month, keys in planted
    ]
    return accrual_scores("missing_bill", hits)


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
            rows = db.execute(SEEDS, ["%", str(seed), wanted]).fetchall()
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
    found = measure(args.warehouse, args.per_shape, args.seed)
    found["accrual"] = measure_accruals(args.warehouse, args.per_shape, args.seed)
    print(json.dumps(found, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
