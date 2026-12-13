"""Planted cases (`workflow/plants.py`) on the sample rows."""

from pathlib import Path

import duckdb
import pytest

from tests.workflow.test_missing_bill import books, monthly
from workflow.plants import main, measure, measure_accruals

EXPECTED = {
    "exact": {"same_reference": True, "same_amount_close_dates": True, "any_duplicate_rule": True},
    "reference_off": {"same_reference": False, "same_amount_close_dates": True},
    "amount_off": {"same_reference": True, "same_amount_close_dates": False},
    "date_off": {"same_reference": True, "same_amount_close_dates": True},
    "vendor_off": {"same_reference": False, "any_duplicate_rule": False},
    "crosses": {"over_award": True},
    "crosses_shared_day": {"over_award": True},
    "crosses_undated": {"over_award": True},
    "contract_off": {"over_award": False},
}


def test_each_shape_is_found_or_missed_by_the_rules_that_should(warehouse: Path) -> None:
    report = measure(warehouse, 2, 0)
    for row in report["shapes"]:
        assert row["planted"] >= 2
        for rule, found in EXPECTED[row["shape"]].items():
            assert row[rule] == (row["planted"] if found else 0), (row["shape"], rule)
    missed = {r["rule"]: r["missed"] for r in report["rules"]}
    shapes = {r["shape"]: r for r in report["shapes"]}
    assert missed["any_duplicate_rule"] == shapes["vendor_off"]["planted"]
    assert missed["over_award"] == shapes["contract_off"]["planted"]
    assert all(
        0 <= r["low"] <= r["found"] / r["planted"] <= r["high"] <= 1 for r in report["rules"]
    )


def test_the_command_leaves_the_warehouse_unwritten(
    warehouse: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    def payments() -> int:
        with duckdb.connect(str(warehouse), read_only=True) as db:
            return len(db.execute("select payment_key from int_chicago__payments").fetchall())

    before = payments()
    assert main([str(warehouse), "--per-shape", "1"]) == 0
    out = capsys.readouterr().out
    assert '"rule": "over_award"' in out and '"rule": "missing_bill"' in out
    assert payments() == before


def test_a_removed_monthly_bill_is_found_and_an_ended_or_drifting_one_is_not(
    tmp_path: Path,
) -> None:
    vendors = [r for n in range(6) for r in monthly(f"V{n}", 9, contract=f"c{n}")]
    report = measure_accruals(books(tmp_path, *vendors), 2, 0)
    assert {name: (r["planted"], r["found"]) for name, r in report.items()} == {
        "found": (2, 2),
        "false_proposals": (2, 0),
        "outside_rule": (2, 0),
    }
