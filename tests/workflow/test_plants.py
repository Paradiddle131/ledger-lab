"""Planted cases (`workflow/plants.py`) on the sample rows."""

from pathlib import Path

import duckdb
import pytest

from workflow.plants import main, measure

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
    assert '"rule": "over_award"' in capsys.readouterr().out
    assert payments() == before
