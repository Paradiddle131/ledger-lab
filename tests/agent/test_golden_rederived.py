"""Each expected result of the golden set (`agent/evals/golden.yaml`) derived again, apart from
its verified query's SQL.

For each case with a figure, the rows the case's query reads are fetched as they are, on the
asking persona's database over the sample build, and the metric is computed here in Python from
the definition its question states: no `sum`, `case` or `group by` of the verified SQL is reused.
The expected result must match what this computes, compared as the scorer compares
(`agent/evals/score.py`'s `classify`). A wrong expected answer, such as a filter or a null the SQL
and the frozen rows share but the definition does not, fails here.

What is not derived again: the served tables themselves (the payments mart's repeat flag, the
contract reconciliation's award held to and paid totals, the group totals' constant-rate amounts),
which the dbt project's own tests hold.
"""

from collections.abc import Callable
from datetime import date
from decimal import Decimal
from typing import Any

import duckdb
import pytest

from agent.evals.score import Result, classify, load_cases

Rows = list[tuple[Any, ...]]


def fetch(connection: duckdb.DuckDBPyConnection, sql: str) -> Rows:
    """`sql`'s rows, its tables found in whichever of the persona's schemas holds them."""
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
    """Of the City of Chicago's served payment rows, dated or not, the share flagged as repeats."""
    rows = [
        r
        for r in fetch(connection, "select entity_id, is_repeat from payments")
        if r[0] == "chicago"
    ]
    repeats = len([r for r in rows if r[1]])
    return Result(("duplicate_payment_rate",), ((ratio(repeats, len(rows)),),))


def duplicate_amount_rate(connection: duckdb.DuckDBPyConnection) -> Result:
    """Of the dollars on Chicago's served payment rows, the share on rows flagged as repeats."""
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
    """Chicago's contracts with a fixed award: one held to above zero."""
    return [r for r in fetch(connection, CONTRACTS) if r[0] is not None and r[0] > 0]


def spend_against_award(connection: duckdb.DuckDBPyConnection) -> Result:
    """Paid on the fixed-award contracts, over their awards."""
    rows = fixed(connection)
    paid = sum((r[1] for r in rows), Decimal(0))
    awarded = sum((r[0] for r in rows), Decimal(0))
    return Result(("spend_against_award",), ((ratio(paid, awarded) if rows else None,),))


def unpaid(rows: Rows) -> Decimal | None:
    """What is left of each fixed award once its payments are taken off, none below zero."""
    return sum((max(r[0] - r[1], Decimal(0)) for r in rows), Decimal(0)) if rows else None


def remaining_commitment(connection: duckdb.DuckDBPyConnection) -> Result:
    return Result(("remaining_commitment",), ((unpaid(fixed(connection)),),))


def remaining_on_running(connection: duckdb.DuckDBPyConnection) -> Result:
    """As `remaining_commitment`, on the contracts whose last end date is 31 October 2026 or
    later."""
    rows = [r for r in fixed(connection) if r[3] is not None and r[3] >= date(2026, 10, 31)]
    return Result(("remaining_commitment",), ((unpaid(rows),),))


def paid_over_award(connection: duckdb.DuckDBPyConnection) -> Result:
    """For each break class, what the fixed-award contracts were paid above their award; null for a
    class with no fixed-award contract."""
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
    """Per `grain` of the group totals, the constant-rate euros, or null where its figures span
    more than one basis or mix period and whole-year figures."""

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


DERIVED: dict[str, Callable[[duckdb.DuckDBPyConnection], Result]] = {
    "duplicate-payment-rate": duplicate_rate,
    "duplicate-payment-amount-rate": duplicate_amount_rate,
    "spend-against-award": spend_against_award,
    "remaining-commitment": remaining_commitment,
    "remaining-commitment-on-running-contracts": remaining_on_running,
    "paid-over-award-by-break-class": paid_over_award,
    "constant-currency-spend-by-basis": by_basis,
    "constant-currency-spend-by-entity": by_entity,
    "constant-currency-spend-by-basis-and-fiscal-year": by_basis_and_year,
}

WITH_FIGURES = [c for c in load_cases() if c.expected is not None]


def test_every_query_with_a_figure_has_a_derivation() -> None:
    assert {c.query for c in WITH_FIGURES} == set(DERIVED)


@pytest.mark.parametrize("case", WITH_FIGURES, ids=lambda c: c.id)
def test_the_expected_result_is_derived_again(
    case: Any, as_persona: Callable[[str], duckdb.DuckDBPyConnection]
) -> None:
    derived = DERIVED[case.query](as_persona(case.persona))
    verdict = classify(case.expected, [derived])
    assert verdict.right, (verdict.reason, derived.rows)
