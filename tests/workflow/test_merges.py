"""Hand-graded vendor merges (`workflow/merges.py`) beside a stand-in for GLEIF's matcher."""

from pathlib import Path

import pytest

from ingest.fetch import landing_path
from tests.models.dbt_build import built
from workflow.merges import compare, names, read, verdict


def test_every_merge_has_a_label_and_a_reason() -> None:
    rows = read()
    assert len(rows) >= 30 and set(rows.values()) <= {"right", "wrong"}


def test_gleif_backs_a_merge_only_when_it_finds_every_name_under_that_lei() -> None:
    lookup = {"a": "L1", "b": "L1", "c": "L2"}
    assert verdict("L1", ["a", "b"], lookup.get) == "right"
    assert verdict("L1", ["a", "c"], lookup.get) == "wrong"
    assert verdict("L1", ["a", "z"], lookup.get) == "no answer"


def test_the_report_lists_where_the_hand_grade_and_gleif_differ() -> None:
    labels = {"L1": "right", "L2": "wrong", "L3": "right"}
    found = {"L1": ["a"], "L2": ["b"], "L3": ["z"]}
    report = compare(labels, found, {"a": "L1", "b": "L2"}.get)
    assert report["gleif"] == {"right": 2, "wrong": 0, "no answer": 1}
    assert report["disagree"] == ["L2", "L3"]
    assert (report["right"], report["low"], report["high"]) == (2, 0.2077, 0.9385)


@pytest.mark.landed
def test_every_graded_merge_is_still_proposed(tmp_path: Path) -> None:
    landing = landing_path().resolve()
    for name in ("chicago-payments", "gleif-legal-entities"):
        if not (landing / name).exists():
            pytest.skip(f"{name} is not landed")
    assert set(read()) == set(names(built(tmp_path, "landed", landing).database))
