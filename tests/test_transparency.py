"""The UK transparency records (`controls/uk-transparency-records.yaml`): every template field is
answered, and the fields code can prove (purpose, data, human review) match the code."""

import re
from pathlib import Path
from typing import Any

import pytest
import yaml

REPO = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module")
def records() -> dict[str, Any]:
    return yaml.safe_load((REPO / "controls/uk-transparency-records.yaml").read_text())


@pytest.fixture(scope="module")
def personas() -> dict[str, Any]:
    return yaml.safe_load((REPO / "access/personas.yaml").read_text())


def answers(records: dict[str, Any], record: str) -> dict[str, str]:
    return records["common"] | records["records"][record]


def test_each_record_answers_every_template_field(records: dict[str, Any]) -> None:
    fields = set(records["template"]["fields"])
    assert set(records["common"]) <= fields
    for record in records["records"]:
        given = answers(records, record)
        assert set(given) == fields and all(str(v).strip() for v in given.values())


def test_the_data_named_is_the_catalogues(
    records: dict[str, Any], personas: dict[str, Any]
) -> None:
    def named(record: str) -> set[str]:
        return set(answers(records, record)["2.4.3.1"].split(", "))

    products = {p["id"] for p in personas["data_products"]}
    # The data agent reads as the asking persona, so it can read any product but the audit log
    # it writes; the proposer's grants are its own.
    assert named("data-agent") == products - {"audit-log"}
    granted = {g["product"] for g in personas["grants"] if g["persona"] == "proposer"}
    assert granted <= named("proposer") <= products


def test_the_proposers_purpose_names_every_kind_it_proposes(records: dict[str, Any]) -> None:
    code = "".join(p.read_text() for p in (REPO / "workflow/proposals").glob("*.py"))
    kinds = set(re.findall(r'"kind": "(\w+)"', code))
    assert kinds and kinds == set(
        re.findall(r"\w+_\w+|accrual", records["records"]["proposer"]["2.2.2"])
    )


def test_the_human_review_named_is_the_only_human_who_posts(
    records: dict[str, Any], personas: dict[str, Any]
) -> None:
    kinds = {p["id"]: p["kind"] for p in personas["personas"]}
    posters = {g["persona"] for g in personas["grants"] if g.get("access") == "post"}
    assert [kinds[p] for p in posters] == ["human"] and "proposer" not in posters
    review = records["records"]["proposer"]["2.3.4"]
    assert all(f"The {p}" in review for p in posters)
