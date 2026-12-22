"""The UK transparency records (`controls/uk-transparency-records.yaml`): every form field is
answered, and the fields code can prove (purpose, data, human review) match the code."""

import ast
import re
from pathlib import Path
from typing import Any

import pytest
import yaml

from semantics import export
from workflow.erp import identities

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
    queries = export.checked(REPO, export.VERIFIED)["verified_queries"]
    tables = {t for q in queries for t in re.findall(r"\b(?:from|join)\s+(\w+)", q["sql"])}
    owner = {t: p["id"] for p in personas["data_products"] for t in p.get("tables", [])}
    assert tables <= set(owner)
    assert named(records, "data-agent") == {owner[t] for t in tables}


def test_the_data_agent_changes_nothing(records: dict[str, Any]) -> None:
    imported = set()
    for path in (REPO / "agent").rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.ImportFrom):
                imported.add(node.module or "")
            elif isinstance(node, ast.Import):
                imported |= {alias.name for alias in node.names}
    assert not {m for m in imported if m.split(".")[0] == "workflow"}
    assert records["records"]["data-agent"]["2.2.1"].endswith("itself. It changes no data.")


def proposal_tables() -> set[str]:
    """Tables the proposals' SQL reads, its own `with` names left out."""
    found = set()
    for path in (REPO / "workflow/proposals").glob("*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Constant) and "select" in str(node.value).lower():
                sql = str(node.value)
                found |= set(re.findall(r"\b(?:from|join)\s+(\w+)", sql))
                found -= set(re.findall(r"(\w+)\s+as\s*\(", sql))
    return found


def test_the_proposer_names_its_data_and_every_kind_it_proposes(
    records: dict[str, Any], personas: dict[str, Any]
) -> None:
    record = records["records"]["proposer"]
    granted = {g["product"] for g in personas["grants"] if g["persona"] == "proposer"}
    sources = record["2.4.4.1"]
    assert granted == {"ledger"} and sources.startswith("The ledger in the ERP")
    assert set(re.findall(r"\b[a-z]+_\w+", sources)) == proposal_tables()
    code = "".join(p.read_text() for p in (REPO / "workflow/proposals").glob("*.py"))
    kinds = set(re.findall(r'"kind": "(\w+)"', code))
    assert kinds and kinds <= set(re.findall(r"\w+", record["2.2.1"]))
    assert "A person requests an accrual" in record["2.2.1"]


def test_the_human_review_named_is_the_only_human_who_posts(
    records: dict[str, Any], personas: dict[str, Any]
) -> None:
    kinds = {p["id"]: p["kind"] for p in personas["personas"]}
    held = {g["access"] for g in personas["grants"] if g["persona"] == "proposer"}
    entries = [g for g in personas["grants"] if g["product"] == "ledger"]
    posters = {g["persona"] for g in entries if g["access"] == "post"}
    assert held == {"draft"} and [kinds[p] for p in posters] == ["human"]
    review = records["records"]["proposer"]["2.3.2"]
    assert all(f"The {p}" in review for p in posters) and "can only draft" in review
    assert "m.create_uid == env.user" in identities.POST_CODE
    assert review.endswith("the ERP refuses an approver posting an entry they entered.")
