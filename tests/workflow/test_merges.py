"""Hand-graded vendor merges (`workflow/merges.py`) beside a stand-in for GLEIF's matcher."""

from pathlib import Path

import pytest

from ingest.fetch import landing_path
from tests.models.dbt_build import built
from workflow.merges import compare, names, read, verdict


def test_every_merge_has_a_label_and_a_reason() -> None:
    rows = read()
    assert len(rows) >= 30 and set(rows.values()) <= {"right", "wrong"}


def test_gleif_backs_a_merge_only_when_it_finds_every_name_under_one_lei() -> None:
    lookup = {"a": "L1", "b": "L1", "c": "L2"}
    assert verdict(["a", "b"], lookup.get) == "right"
    assert verdict(["a", "c"], lookup.get) == "wrong"
    assert verdict(["a", "z"], lookup.get) == "no answer"


def test_the_report_lists_where_the_hand_grade_and_gleif_differ() -> None:
    labels = {"L1": "right", "L2": "wrong", "L3": "right", "L4": "wrong"}
    found = {"L1": ["a", "b"], "L2": ["a", "b"], "L3": ["z"], "L4": ["a", "z"]}
    report = compare(labels | {"L5": "wrong"}, found, {"a": "L7", "b": "L7"}.get)
    assert report["gleif"] == {"right": 2, "wrong": 0, "no answer": 2}
    assert (report["disagree"], report["unresolved"]) == (["L2"], ["L3", "L4"])
    assert (report["right"], report["low"], report["high"]) == (2, 0.15, 0.85)
    assert report["dropped"] == {"L5": "wrong"}


@pytest.mark.landed
def test_every_proposed_merge_is_graded(tmp_path: Path) -> None:
    landing = landing_path().resolve()
    for name in ("chicago-payments", "gleif-legal-entities"):
        if not (landing / name).exists():
            pytest.skip(f"{name} is not landed")
    proposed = set(names(built(tmp_path, "landed", landing).database))
    assert proposed and proposed <= set(read())
