"""Duplicate payments (`workflow/proposals/duplicates.py`) on the committed real Chicago rows
and on small built tables."""

from pathlib import Path

import duckdb
from langgraph.checkpoint.memory import InMemorySaver

from tests.workflow.test_engine import ACCRUAL, APPROVERS, KEY, Ledger, evidence
from workflow.approval import Decision, sign
from workflow.engine import Workflow
from workflow.proposals.duplicates import flags, proposal


def payments(tmp_path: Path, *rows: tuple[str, str, float, str, str]) -> Path:
    """A warehouse of (key, vendor, amount, date, voucher) rows, none a repeat."""
    warehouse = tmp_path / "payments.duckdb"
    with duckdb.connect(str(warehouse)) as db:
        db.execute(
            "create table int_chicago__payments (payment_key varchar, vendor_name varchar,"
            " amount decimal(18, 2), payment_date date, document_number varchar,"
            " is_repeat boolean default false)"
        )
        db.executemany("insert into int_chicago__payments values (?, ?, ?, ?, ?, false)", rows)
    return warehouse


def test_the_sample_vendors_short_history_flags_each_close_repeat(warehouse: Path) -> None:
    assert [(f.paid_on, f.rules) for f in flags(warehouse)] == [
        (day, ("same_amount_close_dates",)) for day in ("2026-06-30", "2026-07-30", "2026-08-24")
    ]


def test_a_burst_a_short_history_or_a_latest_extra_payment_still_flags(tmp_path: Path) -> None:
    burst = [
        (f"b{n}", "B", 500.0, day, f"B{n}") for n, day in enumerate(("01-01", "01-10", "01-20"))
    ]
    short = [
        (f"s{n}", "S", 70.0, day, f"S{n}") for n, day in enumerate(("01-05", "02-05", "02-20"))
    ]
    monthly = [(f"m{n}", "M", 40.0, f"{n:02}-05", f"M{n}") for n in range(1, 7)]
    rows = [(k, v, a, f"2026-{day}", d) for k, v, a, day, d in [*burst, *short, *monthly]]
    warehouse = payments(tmp_path, *rows, ("tail", "M", 40.0, "2026-06-25", "T"))
    assert sorted(f.payment for f in flags(warehouse)) == ["b1", "b2", "s2", "tail"]


def test_a_payment_matching_several_earlier_ones_is_flagged_once(tmp_path: Path) -> None:
    warehouse = payments(
        tmp_path,
        ("a", "V", 100.0, "2026-01-01", "D1"),
        ("b", "V", 100.0, "2026-01-10", "D2"),
        ("c", "V", 100.0, "2026-01-10", "D2"),
    )
    assert [(f.payment, f.earlier, f.rules) for f in flags(warehouse)] == [
        ("b", ("a",), ("same_amount_close_dates",)),
        ("c", ("a", "b"), ("same_reference", "same_amount_close_dates")),
    ]
    assert proposal(flags(warehouse)[0], ACCRUAL["requester"]) == {
        "kind": "hold_duplicate_payment",
        "requester": ACCRUAL["requester"],
        "payment": "b",
        "earlier": ["a"],
        "vendor": "V",
        "amount": "100",
        "paid_on": "2026-01-10",
        "rules": ["same_amount_close_dates"],
    }


def test_a_voucher_flags_only_a_line_that_repeats_its_amount(tmp_path: Path) -> None:
    warehouse = payments(
        tmp_path,
        ("a", "V", 100.00, "2026-01-01", "D1"),
        ("b", "V", 250.00, "2026-01-01", "D1"),
        ("c", "V", 101.00, "2026-03-01", "D1"),
        ("d", "V", 102.00, "2026-05-01", "D1"),
        ("e", "V", 103.60, "2026-07-01", "D1"),
        ("f", "W", 1.59, "2026-01-01", "D2"),
        ("g", "W", 1.61, "2026-01-01", "D2"),
    )
    assert [(f.payment, f.earlier, f.rules) for f in flags(warehouse)] == [
        ("g", ("f",), ("same_reference",)),
        ("c", ("a",), ("same_reference",)),
        ("d", ("c",), ("same_reference",)),
    ]


def test_a_charge_paid_on_a_cadence_flags_only_when_paid_twice_in_one_period(
    tmp_path: Path,
) -> None:
    monthly = [(f"m{n}", "V", 500.0, f"2026-{n:02}-05", f"M{n}") for n in range(1, 7)]
    warehouse = payments(
        tmp_path,
        *monthly,
        ("again", "V", 500.0, "2026-03-08", "X"),
        ("o1", "W", 75.0, "2026-02-01", "O1"),
        ("o2", "W", 75.0, "2026-02-01", "O2"),
    )
    assert [(f.payment, f.earlier) for f in flags(warehouse)] == [
        ("o2", ("o1",)),
        ("again", ("m3",)),
    ]


def test_a_charge_paid_again_mid_period_or_twice_a_day_still_flags(tmp_path: Path) -> None:
    mid = [(f"u{n}", "U", 500.0, f"2026-{n:02}-05", f"U{n}") for n in range(1, 7)]
    doubled = [(f"d{n}", "D", 80.0, f"2026-{n:02}-05", f"D{n}") for n in range(1, 7)]
    doubled += [(f"e{n}", "D", 80.0, f"2026-{n:02}-05", f"E{n}") for n in (2, 4, 6)]
    warehouse = payments(tmp_path, *mid, ("mid", "U", 500.0, "2026-03-20", "X"), *doubled)
    assert sorted(f.payment for f in flags(warehouse)) == ["e2", "e4", "e6", "mid"]


def test_a_late_payment_or_a_charge_paid_twice_in_a_few_months_is_judged_by_its_neighbours(
    tmp_path: Path,
) -> None:
    dates = ["2025-10-30", "2025-11-30", "2025-12-30", "2026-01-12", "2026-01-30", "2026-03-30"]
    late = [(f"l{n}", "L", 500.0, day, f"L{n}") for n, day in enumerate(dates)]
    twice = [(f"t{n}", "T", 90.0, f"2025-{n:02}-10", f"T{n}") for n in range(1, 13)]
    twice += [(f"x{n}", "T", 90.0, f"2025-{n:02}-10", f"X{n}") for n in (2, 5, 8, 11)]
    warehouse = payments(tmp_path, *late, *twice)
    # The payment between two a month apart is an extra one; the one after it is not.
    assert [(f.payment, f.earlier) for f in flags(warehouse)] == [
        ("x2", ("t2",)),
        ("x5", ("t5",)),
        ("x8", ("t8",)),
        ("x11", ("t11",)),
        ("l3", ("l2",)),
    ]


def test_a_unit_price_paid_twice_a_day_on_enough_other_days_is_skipped(tmp_path: Path) -> None:
    days = ("2026-01-03", "2026-02-09", "2026-03-02", "2026-04-20")
    rows = [(f"p{n}{k}", "P", 12.0, day, f"P{n}{k}") for n, day in enumerate(days) for k in "ab"]
    assert [f.payment for f in flags(payments(tmp_path, *rows))] == []
    (tmp_path / "fewer").mkdir()
    fewer = {f.payment for f in flags(payments(tmp_path / "fewer", *rows[2:]))}
    assert {"p1b", "p2b", "p3b"} <= fewer
    often = [(f"q{n}", "Q", 7.0, f"2026-03-{n:02}", f"Q{n}") for n in range(1, 29, 3)]
    often += [(f"r{n}", "Q", 7.0, f"2026-03-{n:02}", f"R{n}") for n in (4, 10, 16, 22)]
    (tmp_path / "often").mkdir()
    assert flags(payments(tmp_path / "often", *often)) == []


def test_only_an_approved_hold_reaches_the_erp(tmp_path: Path) -> None:
    warehouse = payments(
        tmp_path,
        ("a", "V", 100.0, "2026-01-01", "D1"),
        ("b", "V", 100.0, "2026-01-02", "D2"),
        ("c", "W", 40.0, "2026-01-01", "E1"),
        ("d", "W", 40.0, "2026-01-03", "E2"),
    )
    ledger = Ledger()
    workflow = Workflow(ledger, InMemorySaver(), APPROVERS, evidence(tmp_path))
    held, kept = (proposal(f, ACCRUAL["requester"]) for f in flags(warehouse))
    runs = [workflow.propose(held), workflow.propose(kept)]
    assert ledger.posted == []
    workflow.decide(runs[0], sign(KEY, "approver", held))
    workflow.decide(runs[1], Decision("approver", False))
    assert ledger.posted == [runs[0]]
    decisions = [r for r in workflow.evidence.log.records() if r["kind"] == "approval"]
    assert [r["decision"] for r in decisions] == ["approved", "rejected"]


def test_an_amount_paid_on_many_unsteady_dates_flags_only_a_same_day_repeat(
    tmp_path: Path,
) -> None:
    days = ("01-02", "01-09", "01-30", "02-03", "03-01", "03-04")
    rows = [(f"u{n}", "U", 90.0, f"2026-{day}", f"U{n}") for n, day in enumerate(days)]
    warehouse = payments(tmp_path, *rows, ("x", "U", 90.0, "2026-03-04", "X"))
    assert [f.payment for f in flags(warehouse)] == ["x"]
