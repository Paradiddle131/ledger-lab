"""Payments that take a Chicago contract past its award, each a proposal to hold the payment.

`flags` reads the contract reconciliation: in a contract paid over its award, every positive
payment from the day that crossed it on is flagged, with the break class and history as evidence.
Undated rows count on their year's last day, as in the reconciliation."""

from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any

import duckdb

OVER = """
with over as (
    select contract_number, award_held_to, rounding_allowance, break_class, revision_count,
        payment_rows, paid
    from chicago_contract_reconciliation
    where in_contracts_table and award_held_to >= 0 and difference > rounding_allowance
        and break_class not in ('no_fixed_award', 'negative_award')
),
payments as (
    select
        payments.payment_key, payments.contract_number, payments.vendor_name, payments.amount,
        coalesce(payments.payment_date, make_date(payments.rolled_up_year, 12, 31)) as paid_by
    from int_chicago__payments as payments
    inner join over on payments.contract_number = over.contract_number
    where not payments.is_repeat
),
-- Totals by day: payments on one day share it, so none of them goes first.
running as (
    select
        *,
        sum(amount) over (partition by contract_number order by paid_by) as paid_through,
        sum(amount) over (partition by contract_number, paid_by) as paid_that_day
    from payments
)
select running.payment_key, running.contract_number, running.vendor_name, running.amount,
    running.paid_by, running.paid_through - running.paid_that_day, over.award_held_to,
    over.break_class, over.revision_count, over.payment_rows, over.paid
from running
inner join over on running.contract_number = over.contract_number
where running.amount > 0 and running.paid_through > over.award_held_to + over.rounding_allowance
order by running.contract_number, running.paid_by, running.payment_key
"""


@dataclass(frozen=True)
class Flag:
    payment: str
    contract: str
    vendor: str
    amount: Decimal
    paid_on: str
    paid_before: Decimal
    award: Decimal
    break_class: str
    revisions: int
    payments: int
    paid: Decimal


def flags(warehouse: Path) -> list[Flag]:
    with duckdb.connect(str(warehouse), read_only=True) as db:
        rows = db.execute(OVER).fetchall()
    return [Flag(k, c, v, a, d.isoformat(), *rest) for k, c, v, a, d, *rest in rows]


def text(amount: Decimal) -> str:
    return format(amount.normalize(), "f")


def proposal(flag: Flag, requester: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "kind": "hold_over_award_payment",
        "requester": dict(requester),
        "payment": flag.payment,
        "contract": flag.contract,
        "vendor": flag.vendor,
        "amount": text(flag.amount),
        "paid_on": flag.paid_on,
        "award": text(flag.award),
        "remaining_award": text(max(flag.award - flag.paid_before, Decimal(0))),
        "break_class": flag.break_class,
        "history": {
            "revisions": flag.revisions,
            "payments": flag.payments,
            "paid": text(flag.paid),
        },
    }
