"""Likely duplicate payments, each a proposal to hold the later one for review.

`flags` pairs a vendor's payments by `same_reference` (one voucher, amounts within
`REFERENCE_TOLERANCE` plus half a cent) or `same_amount_close_dates` (one amount within
`CLOSE_DAYS`, off its cadence: `CADENCE_DATES` dates, the pair `CADENCE_SHARE` of the usual gap
apart, or that many other days paid twice). Repeats are left out."""

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import duckdb

CLOSE_DAYS = 30
REFERENCE_TOLERANCE = 0.01
CADENCE_DATES = 3
CADENCE_SHARE = 0.75
RULES = ("same_reference", "same_amount_close_dates")
PAIRS = """
with payments as (
    select payment_key, vendor_name, amount, payment_date, document_number
    from int_chicago__payments
    where not is_repeat
),
days as (
    select vendor_name, amount, payment_date, count(*) as payments
    from payments
    group by vendor_name, amount, payment_date
),
gaps as (
    select *, date_diff('day', lag(payment_date) over (
        partition by vendor_name, amount order by payment_date
    ), payment_date) as gap
    from days
),
cadence as (
    select vendor_name, amount, count(*) as dates, median(gap) as usual_gap,
        count(*) filter (where payments > 1) as busy_days
    from gaps
    group by vendor_name, amount
),
pairs as (
    select
        first.payment_key as first_key,
        later.payment_key as later_key,
        later.vendor_name,
        later.amount,
        later.payment_date,
        coalesce(
            first.document_number = later.document_number
            and later.document_number <> 'Multiple'
            and abs(first.amount - later.amount)
                <= ? * greatest(abs(first.amount), abs(later.amount)) + 0.005,
            false
        ) as same_reference,
        coalesce(
            first.amount = later.amount
            and date_diff('day', first.payment_date, later.payment_date) <= ?
            and not coalesce(
                c.dates >= ?
                and date_diff('day', first.payment_date, later.payment_date)
                    >= c.usual_gap * ?,
                false
            )
            -- The pair's own day is left out, so repeats cannot hide themselves.
            and c.busy_days - (later_day.payments > 1)::int < ?, false
        ) as same_amount_close_dates
    from payments as first
    join payments as later
        on first.vendor_name = later.vendor_name
        and (first.payment_date, first.payment_key) < (later.payment_date, later.payment_key)
    left join cadence as c on c.vendor_name = later.vendor_name and c.amount = later.amount
    left join days as later_day
        on later_day.vendor_name = later.vendor_name and later_day.amount = later.amount
        and later_day.payment_date = later.payment_date
)
select * from pairs
where same_reference or same_amount_close_dates
order by payment_date, later_key, first_key
"""


@dataclass(frozen=True)
class Flag:
    payment: str
    earlier: tuple[str, ...]
    vendor: str
    amount: str
    paid_on: str
    rules: tuple[str, ...]


def flags(warehouse: Path) -> list[Flag]:
    """One flag per payment: every earlier payment it matches, and every rule that matched."""
    with duckdb.connect(str(warehouse), read_only=True) as db:
        rows = db.execute(
            PAIRS, [REFERENCE_TOLERANCE, CLOSE_DAYS, CADENCE_DATES, CADENCE_SHARE, CADENCE_DATES]
        ).fetchall()
    found: dict[str, Flag] = {}
    for first, later, vendor, amount, paid_on, *hits in rows:
        rules = {rule for rule, hit in zip(RULES, hits, strict=True) if hit}
        if flag := found.get(later):
            rules |= set(flag.rules)
            earlier = (*flag.earlier, first)
        else:
            earlier = (first,)
        found[later] = Flag(
            later,
            earlier,
            vendor,
            format(amount.normalize(), "f"),
            paid_on.isoformat(),
            tuple(rule for rule in RULES if rule in rules),
        )
    return list(found.values())


def proposal(flag: Flag, requester: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "kind": "hold_duplicate_payment",
        "requester": dict(requester),
        "payment": flag.payment,
        "earlier": list(flag.earlier),
        "vendor": flag.vendor,
        "amount": flag.amount,
        "paid_on": flag.paid_on,
        "rules": list(flag.rules),
    }
