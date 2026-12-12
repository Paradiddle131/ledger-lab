"""The UK transparency records (`controls/uk-transparency-records.yaml`): every form field is
answered, and the fields code can prove (purpose, data, human review) match the code."""

import ast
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


def test_each_record_answers_every_field_of_the_v4_form(records: dict[str, Any]) -> None:
    fields = records["template"]["fields"]
    sections = {key.rsplit(".", 1)[0] for key in fields if key.count(".") == 3}
    assert {"2.4.4", "2.4.3"} <= sections and "2.2.5" not in fields and len(fields) == 56
    for record in records["records"]:
        given = answers(records, record)
        assert set(given) == set(fields) and all(str(v).strip() for v in given.values())


def named(records: dict[str, Any], record: str) -> set[str]:
    return set(answers(records, record)["2.4.4.1"].split(", "))


def test_the_data_agent_names_the_products_its_verified_queries_read(
    records: dict[str, Any], personas: dict[str, Any]
) -> None:
    queries = (REPO / "semantics/verified_queries.yaml").read_text()
    tables = set(re.findall(r"\b(?:from|join)\s+(\w+)", queries))
    owner = {t: p["id"] for p in personas["data_products"] for t in p.get("tables", [])}
    assert tables <= set(owner)
    assert named(records, "data-agent") == {owner[t] for t in tables} | {"metric-definitions"}


def test_the_data_agent_changes_nothing(records: dict[str, Any]) -> None:
    imported = {
        node.module or ""
        for path in (REPO / "agent").rglob("*.py")
        for node in ast.walk(ast.parse(path.read_text()))
        if isinstance(node, ast.ImportFrom)
    }
    assert not {m for m in imported if m.startswith("workflow")}
    assert "changes no data" in records["records"]["data-agent"]["2.2.1"]


def test_the_proposer_names_its_data_and_every_kind_it_proposes(
    records: dict[str, Any], personas: dict[str, Any]
) -> None:
    granted = {g["product"] for g in personas["grants"] if g["persona"] == "proposer"}
    assert granted <= named(records, "proposer") <= {p["id"] for p in personas["data_products"]}
    code = "".join(p.read_text() for p in (REPO / "workflow/proposals").glob("*.py"))
    kinds = set(re.findall(r'"kind": "(\w+)"', code))
    purpose = set(re.findall(r"\w+", records["records"]["proposer"]["2.2.1"]))
    assert kinds and kinds <= purpose


def test_the_human_review_named_is_the_only_human_who_posts(
    records: dict[str, Any], personas: dict[str, Any]
) -> None:
    kinds = {p["id"]: p["kind"] for p in personas["personas"]}
    held = {g["access"] for g in personas["grants"] if g["persona"] == "proposer"}
    posters = {g["persona"] for g in personas["grants"] if g.get("access") == "post"}
    assert held == {"draft"} and [kinds[p] for p in posters] == ["human"]
    review = records["records"]["proposer"]["2.3.2"]
    assert all(f"The {p}" in review for p in posters) and "can only draft" in review
