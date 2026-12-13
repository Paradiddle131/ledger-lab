"""Hand labels of real flags (`workflow/labels.py`), checked against the landing when landed."""

import shutil
from pathlib import Path

import duckdb
import pytest
import yaml

from ingest.fetch import landing_path
from tests.models.dbt_build import built
from workflow.labels import RULES, SEED, agreement, draw, flagged, labelled, read, report
from workflow.plants import SEEDS, plant_duplicate


def test_every_rule_has_labels_each_with_a_reason_and_no_payee() -> None:
    rows = labelled()
    assert rows and all(set(r) == {"payment", "rule", "label", "by", "reason"} for r in rows)
    assert {r["rule"] for r in rows} == set(RULES)
    assert all(r["label"] in ("right", "wrong") and r["reason"] for r in rows)
    # A reason that says names share a payment tells who shares a voucher.
    said = ("person:", "id:", "name")
    assert not [r for r in rows if any(s in r["reason"] for s in said)]


def test_the_report_brackets_each_rules_share_right() -> None:
    rows = [
        {"payment": "a", "rule": "over_award", "label": "right", "reason": "x"},
        {"payment": "b", "rule": "over_award", "label": "wrong", "reason": "x"},
        {"payment": "c", "rule": "same_reference", "label": "wrong", "reason": "x"},
    ]
    by_rule = {r["rule"]: r for r in report(rows)}
    assert (by_rule["over_award"]["labelled"], by_rule["over_award"]["right"]) == (2, 1)
    assert (by_rule["over_award"]["low"], by_rule["over_award"]["high"]) == (0.0945, 0.9055)
    assert by_rule["same_reference"]["right"] == by_rule["same_amount_close_dates"]["labelled"] == 0


def test_a_flag_labelled_again_counts_once_and_is_scored_for_agreement(tmp_path: Path) -> None:
    rows = [
        {"payment": "a", "rule": "over_award", "label": "right", "by": "x", "reason": "r"},
        {"payment": "b", "rule": "over_award", "label": "wrong", "by": "x", "reason": "r"},
        {"payment": "a", "rule": "over_award", "label": "wrong", "by": "y", "reason": "r"},
        {"payment": "b", "rule": "over_award", "label": "wrong", "by": "y", "reason": "r"},
    ]
    path = tmp_path / "labels.yaml"
    path.write_text(yaml.safe_dump(rows))
    assert [r["by"] for r in read(path)] == ["x", "x"]
    assert agreement(rows) | {"low": 0, "high": 0} == {"flags": 2, "agree": 1, "low": 0, "high": 0}


def test_a_second_labeller_labelled_ten_flags_again() -> None:
    rows = labelled()
    first = read()
    again = rows[len(first) :]
    assert len(again) == 10
    by = {(r["payment"], r["rule"]): r["by"] for r in first}
    assert all(by[(r["payment"], r["rule"])] != r["by"] for r in again)


def test_a_draw_is_the_same_for_one_seed_and_only_holds_flags(
    warehouse: Path, tmp_path: Path
) -> None:
    copy = tmp_path / "planted.duckdb"
    shutil.copyfile(warehouse, copy)
    with duckdb.connect(str(copy)) as db:
        for row in db.execute(SEEDS, ["%", "0", 3]).fetchall():
            plant_duplicate(db, "exact", row)
    warehouse = copy
    found = flagged(warehouse)
    first = draw(warehouse, 3, 0)
    assert first == draw(warehouse, 3, 0)
    pairs = {(k[:8], rule) for k, rules in found.items() for rule in rules}
    assert first and all((r["payment"], r["rule"]) in pairs for r in first)


@pytest.mark.landed
def test_the_labels_are_the_seeded_draw_still_flagged_by_their_rules(
    tmp_path: Path,
) -> None:
    landing = landing_path().resolve()
    for name in ("chicago-contracts", "chicago-payments"):
        if not (landing / name).exists():
            pytest.skip(f"{name} is not landed")
    database = built(tmp_path, "landed", landing).database
    found = flagged(database)
    rows = read()
    for row in rows:
        keys = [k for k in found if k.startswith(row["payment"])]
        assert len(keys) == 1 and row["rule"] in found[keys[0]], row
    drawn = draw(database, 25, SEED)
    assert [(r["payment"], r["rule"]) for r in drawn] == [(r["payment"], r["rule"]) for r in rows]
