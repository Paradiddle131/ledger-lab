"""Re-derives golden expected results in Python from each question's definition, not its SQL."""

from collections import Counter
from collections.abc import Callable
from datetime import date
from decimal import Decimal
from typing import Any

import duckdb
import pytest

from agent.evals.score import Result, classify, load_cases

Rows = list[tuple[Any, ...]]


def fetch(connection: duckdb.DuckDBPyConnection, sql: str) -> Rows:
    cursor = connection.cursor()
    schemas = {
        schema
        for (schema,) in cursor.execute(
            "select distinct table_schema from information_schema.tables"
            " where table_catalog = system.main.current_database()"
        ).fetchall()
    }
    cursor.execute(f"set search_path = '{','.join(sorted(schemas))}'")
    return cursor.execute(sql).fetchall()


def ratio(top: Decimal | float | int, bottom: Decimal | float | int) -> float | None:
    return None if not bottom else float(top) / float(bottom)


def duplicate_rate(connection: duckdb.DuckDBPyConnection) -> Result:
    rows = [
        r
        for r in fetch(connection, "select entity_id, is_repeat from payments")
        if r[0] == "chicago"
    ]
    repeats = len([r for r in rows if r[1]])
    return Result(("duplicate_payment_rate",), ((ratio(repeats, len(rows)),),))


def duplicate_amount_rate(connection: duckdb.DuckDBPyConnection) -> Result:
    rows = [
        r
        for r in fetch(connection, "select entity_id, is_repeat, amount from payments")
        if r[0] == "chicago"
    ]
    total = sum((r[2] for r in rows), Decimal(0))
    repeated = sum((r[2] for r in rows if r[1]), Decimal(0))
    return Result(
        ("duplicate_payment_amount_rate",), ((ratio(repeated, total) if rows else None,),)
    )


CONTRACTS = (
    "select award_held_to, paid, difference, last_ends_on, break_class "
    "from chicago_contract_reconciliation"
)


def fixed(connection: duckdb.DuckDBPyConnection) -> Rows:
    """Contracts with a fixed award: one held to above zero."""
    return [r for r in fetch(connection, CONTRACTS) if r[0] is not None and r[0] > 0]


def spend_against_award(connection: duckdb.DuckDBPyConnection) -> Result:
    rows = fixed(connection)
    paid = sum((r[1] for r in rows), Decimal(0))
    awarded = sum((r[0] for r in rows), Decimal(0))
    return Result(("spend_against_award",), ((ratio(paid, awarded) if rows else None,),))


def unpaid(rows: Rows) -> Decimal | None:
    """Each fixed award less its payments, floored at zero."""
    return sum((max(r[0] - r[1], Decimal(0)) for r in rows), Decimal(0)) if rows else None


def remaining_commitment(connection: duckdb.DuckDBPyConnection) -> Result:
    return Result(("remaining_commitment",), ((unpaid(fixed(connection)),),))


def remaining_on_running(connection: duckdb.DuckDBPyConnection) -> Result:
    rows = [r for r in fixed(connection) if r[3] is not None and r[3] >= date(2026, 10, 31)]
    return Result(("remaining_commitment",), ((unpaid(rows),),))


def paid_over_award(connection: duckdb.DuckDBPyConnection) -> Result:
    every = fetch(connection, CONTRACTS)
    classes: dict[str, Decimal | None] = {r[4]: None for r in every}
    for award, _, difference, _, break_class in every:
        if award is not None and award > 0:
            classes[break_class] = (classes[break_class] or Decimal(0)) + max(
                difference, Decimal(0)
            )
    return Result(("contract__break_class", "paid_over_award"), tuple(classes.items()))


TOTALS = (
    "select entity_id, basis, fiscal_year, fiscal_period, amount_at_constant_rates "
    "from group_totals"
)


def constant_currency(
    grain: Callable[[tuple[Any, ...]], tuple[Any, ...]],
) -> Callable[[duckdb.DuckDBPyConnection], tuple[tuple[Any, ...], ...]]:
    """Constant-rate euros per `grain`; null where rows mix bases or period kinds."""

    def derive(connection: duckdb.DuckDBPyConnection) -> tuple[tuple[Any, ...], ...]:
        groups: dict[tuple[Any, ...], list[tuple[Any, ...]]] = {}
        for row in fetch(connection, TOTALS):
            groups.setdefault(grain(row), []).append(row)
        out = []
        for key, rows in groups.items():
            bases = {r[1] for r in rows}
            kinds = {r[3] is None for r in rows}
            one = len(bases) == 1 and len(kinds) == 1
            spend = sum((r[4] or Decimal(0) for r in rows), Decimal(0)) if one else None
            out.append((*key, spend))
        return tuple(out)

    return derive


def by_basis(connection: duckdb.DuckDBPyConnection) -> Result:
    rows = constant_currency(lambda r: (r[1],))(connection)
    return Result(("group_total__basis", "constant_currency_spend"), rows)


def by_entity(connection: duckdb.DuckDBPyConnection) -> Result:
    rows = constant_currency(lambda r: (r[0],))(connection)
    return Result(("group_total__entity_id", "constant_currency_spend"), rows)


def by_basis_and_year(connection: duckdb.DuckDBPyConnection) -> Result:
    rows = constant_currency(lambda r: (r[1], r[2]))(connection)
    columns = ("group_total__basis", "group_total__fiscal_year", "constant_currency_spend")
    return Result(columns, rows)


def posted_in_june(connection: duckdb.DuckDBPyConnection) -> Result:
    posted: dict[str, Decimal] = {}
    for account, posted_on, debit, credit in fetch(
        connection, "select account, posting_date, debit, credit from ledger"
    ):
        if date(2026, 6, 1) <= posted_on < date(2026, 7, 1):
            posted[account] = posted.get(account, Decimal(0)) + debit - credit
    return Result(("ledger_line__account", "posted_amount"), tuple(posted.items()))


def pay_by_account(connection: duckdb.DuckDBPyConnection) -> Result:
    lines: dict[tuple[str, int, str], Decimal] = {}
    for code, year, measure, amount in fetch(
        connection,
        "select appropriation_code, fiscal_year, measure, amount from pay_against_appropriations",
    ):
        lines[(code, year, measure)] = lines.get((code, year, measure), Decimal(0)) + amount
    columns = ("pay_line__appropriation_code", "pay_line__fiscal_year", "pay_line__measure")
    return Result((*columns, "pay_against_appropriation"), tuple((*k, v) for k, v in lines.items()))


def counted(sql: str, column: str, name: str) -> Callable[[duckdb.DuckDBPyConnection], Result]:
    def count(connection: duckdb.DuckDBPyConnection) -> Result:
        return Result((column, name), tuple(Counter(v for (v,) in fetch(connection, sql)).items()))

    return count


def extended(connection: duckdb.DuckDBPyConnection) -> Result:
    found = fetch(connection, "select extension_outcome from chicago_contract_reconciliation")
    counts = Counter(v for (v,) in found)
    rows = tuple((k, None if k is None else n) for k, n in counts.items())
    return Result(("contract__extension_outcome", "extended_contracts"), rows)


def recalls_preceded(connection: duckdb.DuckDBPyConnection) -> Result:
    before = [
        n
        for (n,) in fetch(connection, "select complaints_before from vehicle_recalls")
        if n is not None
    ]
    return Result(
        ("recalls_after_complaints_rate",), ((sum(n >= 5 for n in before) / len(before),),)
    )


DERIVED: dict[str, Callable[[duckdb.DuckDBPyConnection], Result]] = {
    "duplicate-payment-rate": duplicate_rate,
    "duplicate-payment-amount-rate": duplicate_amount_rate,
    "spend-against-award": spend_against_award,
    "remaining-commitment": remaining_commitment,
    "remaining-commitment-on-running-contracts": remaining_on_running,
    "paid-over-award-by-break-class": paid_over_award,
    "extended-contracts-past-their-options": extended,
    "constant-currency-spend-by-basis": by_basis,
    "constant-currency-spend-by-entity": by_entity,
    "constant-currency-spend-by-basis-and-fiscal-year": by_basis_and_year,
    "posted-amount-by-account-in-june": posted_in_june,
    "pay-against-appropriation-by-account": pay_by_account,
    "vehicle-complaints-by-make": counted(
        "select make from vehicle_complaints", "complaint__make", "vehicle_complaints"
    ),
    "vehicle-complaints-by-part": counted(
        "select part_group from complaint_parts",
        "complaint_part__part_group",
        "vehicle_complaints_by_part",
    ),
    "recalls-after-complaints-rate": recalls_preceded,
}

WITH_FIGURES = [c for c in load_cases() if c.expected is not None]


@pytest.mark.parametrize("case", WITH_FIGURES, ids=lambda c: c.id)
def test_the_expected_result_is_derived_again(
    case: Any, as_persona: Callable[[str], duckdb.DuckDBPyConnection]
) -> None:
    derived = DERIVED[case.query](as_persona(case.persona))
    verdict = classify(case.expected, [derived])
    assert verdict.right, (verdict.reason, derived.rows)
