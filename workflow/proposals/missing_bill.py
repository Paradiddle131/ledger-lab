"""Month-end accruals, by rule, for monthly bills missing from a month.

`due(warehouse, month)` lists each vendor billed one amount on a monthly cadence (`duplicates`'
cadence test) with no bill within `REPRICED` of it in the month, and the bills it relied on.
Hashed payees and vendors whose last contract ended before the month are left out."""

from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any

import duckdb

from workflow.proposals import accrual
from workflow.proposals.duplicates import CADENCE_DATES, CADENCE_GAPS

MONTHLY = (25, 35)
LATE_GAPS = 1.5
REPRICED = 0.1
DUE = """
with history as (
    select payment_key, vendor_name, amount, payment_date, contract_number
    from int_chicago__payments
    where not is_repeat and not vendor_is_hashed and payment_date is not null and amount > 0
),
days as (
    select vendor_name, amount, payment_date, min(payment_key) as payment_key,
        max(contract_number) as contract_number
    from history
    where payment_date < $first
    group by vendor_name, amount, payment_date
),
gaps as (
    select *,
        date_diff('day', lag(payment_date) over series, payment_date) as gap,
        row_number() over (
            partition by vendor_name, amount order by payment_date desc
        ) as back
    from days
    window series as (partition by vendor_name, amount order by payment_date)
),
series as (
    select vendor_name, amount, median(gap) as usual_gap,
        min(payment_date) as first_on, max(payment_date) as last_on,
        list(payment_key order by payment_date) filter (where back <= $cited) as bills,
        max_by(contract_number, payment_date) as contract_number
    from gaps
    group by vendor_name, amount
    having count(*) >= $cited
)
select s.vendor_name, s.amount, s.bills
from series as s
left join int_chicago__contracts as c on c.contract_number = s.contract_number
where s.usual_gap between $shortest and $longest
    and date_diff('day', s.first_on, s.last_on) >= $gaps * s.usual_gap
    and date_diff('day', s.last_on, $first) <= $late * s.usual_gap
    and coalesce(c.last_ends_on >= $first, true) = not $ended
    and not exists (
        select 1 from history as h
        where h.vendor_name = s.vendor_name and abs(h.amount - s.amount) <= $repriced * s.amount
            and h.payment_date between $first and $last
    )
order by s.vendor_name, s.amount
"""


@dataclass(frozen=True)
class Due:
    vendor: str
    amount: str
    month: str
    bills: tuple[str, ...]


def due(warehouse: Path, month: str, ended: bool = False) -> list[Due]:
    """`ended` lists instead the vendors whose last contract ended before the month."""
    last = accrual.dates(month)[0]
    values = {"first": last.replace(day=1), "last": last, "cited": CADENCE_DATES}
    values |= {"shortest": MONTHLY[0], "longest": MONTHLY[1], "gaps": CADENCE_GAPS}
    with duckdb.connect(str(warehouse), read_only=True) as db:
        values |= {"late": LATE_GAPS, "repriced": REPRICED, "ended": ended}
        rows = db.execute(DUE, values).fetchall()
    return [Due(v, format(a.normalize(), "f"), month, tuple(b)) for v, a, b in rows]


def proposal(found: Due, requester: Mapping[str, Any]) -> dict[str, Any]:
    # The draft's line names the cited bills, so the approver's rebuild compares them too.
    cited = ", ".join(bill[:8] for bill in found.bills)
    description = f"monthly bill not received by {found.month} end; usual bills {cited}"
    return accrual.proposal(
        requester, found.month, Decimal(found.amount), description, found.vendor, found.bills
    )
