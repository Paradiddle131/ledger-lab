"""Duplicate payments (`workflow/proposals/duplicates.py`) on the committed real Chicago rows."""

from pathlib import Path

import duckdb
from langgraph.checkpoint.memory import InMemorySaver

from tests.workflow.test_engine import ACCRUAL, APPROVERS, KEY, Ledger, evidence
from workflow.approval import Decision, sign
from workflow.engine import Workflow
from workflow.proposals.duplicates import flags, proposal

PERSON = "person:591e3b3f9a35ab9d3e90e97b2d4eb7308c2b64f0277c2be2a3e7d08d4dec7b72"


def test_flags_name_the_rule_that_matched(warehouse: Path) -> None:
    assert [(f.vendor, f.amount, f.paid_on, f.rules) for f in flags(warehouse)] == [
        (PERSON, "280000", "2026-06-30", ("same_amount_close_dates",)),
        (PERSON, "280000", "2026-07-30", ("same_amount_close_dates",)),
        (PERSON, "280000", "2026-08-24", ("same_amount_close_dates",)),
    ]
    assert proposal(flags(warehouse)[0], ACCRUAL["requester"]) == {
        "kind": "hold_duplicate_payment",
        "requester": ACCRUAL["requester"],
        "payment": "3a4af49f95be1058d46d4a88cf3c495b",  # pragma: allowlist secret
        "earlier": ["764e17f9b4bf381b2838b728d8f2678e"],  # pragma: allowlist secret
        "vendor": PERSON,
        "amount": "280000",
        "paid_on": "2026-06-30",
        "rules": ["same_amount_close_dates"],
    }


def test_a_payment_matching_several_earlier_ones_is_flagged_once(tmp_path: Path) -> None:
    warehouse = tmp_path / "payments.duckdb"
    with duckdb.connect(str(warehouse)) as db:
        db.execute(
            "create table int_chicago__payments as select * from (values"
            " ('a', 'V', 100.0, date '2026-01-01', 'D1', false),"
            " ('b', 'V', 100.0, date '2026-01-10', 'D2', false),"
            " ('c', 'V', 100.0, date '2026-01-20', 'D2', false))"
            " as t(payment_key, vendor_name, amount, payment_date, document_number, is_repeat)"
        )
    assert [(f.payment, f.earlier, f.rules) for f in flags(warehouse)] == [
        ("b", ("a",), ("same_amount_close_dates",)),
        ("c", ("a", "b"), ("same_reference", "same_amount_close_dates")),
    ]


def test_a_voucher_flags_only_a_line_that_repeats_its_amount(tmp_path: Path) -> None:
    warehouse = tmp_path / "payments.duckdb"
    with duckdb.connect(str(warehouse)) as db:
        db.execute(
            "create table int_chicago__payments as select * from (values"
            " ('a', 'V', 100.00, date '2026-01-01', 'D1', false),"
            " ('b', 'V', 250.00, date '2026-01-01', 'D1', false),"
            " ('c', 'V', 101.00, date '2026-03-01', 'D1', false),"
            " ('d', 'V', 102.00, date '2026-05-01', 'D1', false),"
            " ('e', 'V', 103.60, date '2026-07-01', 'D1', false),"
            " ('f', 'W', 1.59, date '2026-01-01', 'D2', false),"
            " ('g', 'W', 1.61, date '2026-01-01', 'D2', false))"
            " as t(payment_key, vendor_name, amount, payment_date, document_number, is_repeat)"
        )
    assert [(f.payment, f.earlier, f.rules) for f in flags(warehouse)] == [
        ("g", ("f",), ("same_reference",)),
        ("c", ("a",), ("same_reference",)),
        ("d", ("c",), ("same_reference",)),
    ]


def test_only_an_approved_hold_reaches_the_erp(warehouse: Path, tmp_path: Path) -> None:
    ledger = Ledger()
    workflow = Workflow(ledger, InMemorySaver(), APPROVERS, evidence(tmp_path))
    held, kept = (proposal(f, ACCRUAL["requester"]) for f in flags(warehouse)[:2])
    runs = [workflow.propose(held), workflow.propose(kept)]
    assert ledger.posted == []
    workflow.decide(runs[0], sign(KEY, "approver", held))
    workflow.decide(runs[1], Decision("approver", False))
    assert ledger.posted == [runs[0]]
    decisions = [r for r in workflow.evidence.log.records() if r["kind"] == "approval"]
    assert [r["decision"] for r in decisions] == ["approved", "rejected"]
