"""Over-award payments (`workflow/proposals/over_award.py`): the payment that crosses its
contract's award and every later one. The real rows are the landing's (`make landed`)."""

from decimal import Decimal
from pathlib import Path

import duckdb
import pytest
from langgraph.checkpoint.memory import InMemorySaver

from ingest.fetch import landing_path
from tests.models.dbt_build import built, query
from tests.workflow.test_engine import ACCRUAL, APPROVERS, KEY, Ledger, evidence
from workflow.approval import Decision, sign
from workflow.engine import Workflow
from workflow.proposals.over_award import flags, proposal


def test_the_payment_that_crosses_the_award_and_every_later_one_are_flagged(
    tmp_path: Path,
) -> None:
    warehouse = tmp_path / "over.duckdb"
    with duckdb.connect(str(warehouse)) as db:
        db.execute(
            "create table chicago_contract_reconciliation as select * from (values"
            " ('C', true, 100.0, 0.05, 'unexplained', 1, 4, 120.0, 20.0)) as t(contract_number,"
            " in_contracts_table, award_held_to, rounding_allowance, break_class, revision_count,"
            " payment_rows, paid, difference)"
        )
        db.execute(
            "create table int_chicago__payments as select * from (values"
            " ('a', 'C', 'V', 60.0, date '2024-01-01', null, false),"
            " ('b', 'C', 'V', 30.0, date '2024-02-01', null, false),"
            " ('r', 'C', 'V', 30.0, date '2024-02-01', null, true),"
            " ('c', 'C', 'V', 20.0, date '2024-03-01', null, false),"
            " ('d', 'C', 'V', 10.0, null, 2024, false))"
            " as t(payment_key, contract_number, vendor_name, amount, payment_date,"
            " rolled_up_year, is_repeat)"
        )
    found = [proposal(f, ACCRUAL["requester"]) for f in flags(warehouse)]
    assert [(p["payment"], p["paid_on"], p["remaining_award"]) for p in found] == [
        ("c", "2024-03-01", "10"),
        ("d", "2024-12-31", "0"),
    ]


@pytest.mark.landed
def test_real_over_award_payments_are_proposed_and_only_an_approval_holds_one(
    tmp_path: Path,
) -> None:
    landing = landing_path().resolve()
    for name in ("chicago-contracts", "chicago-payments"):
        if not (landing / name).exists():
            pytest.skip(f"{name} is not landed")
    build = built(tmp_path, "landed", landing)
    found = flags(build.database)
    over = query(
        build,
        "select contract_number, break_class from chicago_contract_reconciliation"
        " where in_contracts_table and award_held_to >= 0 and difference > rounding_allowance"
        " and break_class not in ('no_fixed_award', 'negative_award')",
    )
    assert {(f.contract, f.break_class) for f in found} == set(over)
    assert all(f.paid_before + f.amount > f.award >= Decimal(0) for f in found)
    ledger = Ledger()
    workflow = Workflow(ledger, InMemorySaver(), APPROVERS, evidence(tmp_path))
    held, kept = (proposal(f, ACCRUAL["requester"]) for f in found[:2])
    runs = [workflow.propose(held), workflow.propose(kept)]
    assert workflow.decide(runs[0], sign(KEY, "approver", held)) == "posted"
    assert workflow.decide(runs[1], Decision("approver", False)) == "rejected"
    assert ledger.posted == [runs[0]]
    records = [r for r in workflow.evidence.log.records() if r["kind"] == "approval"]
    assert [r["decision"] for r in records] == ["approved", "rejected"]
