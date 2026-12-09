"""The release unit (`operations/release.py`): the tree is the release its manifest names."""

import shutil
from pathlib import Path

import pytest
import yaml
from conftest import REPO, load_checked

from agent import hosted
from operations import release

MANIFEST = REPO / "operations" / "release.yaml"
SCHEMA = REPO / "operations" / "release.schema.json"


@pytest.fixture
def manifest() -> dict:
    return load_checked(MANIFEST, SCHEMA)


@pytest.fixture
def tree(tmp_path: Path) -> Path:
    for part in ("semantics", "agent/policy"):
        shutil.copytree(REPO / part, tmp_path / part)
    return tmp_path


def edit(path: Path, old: str, new: str) -> None:
    text = path.read_text()
    assert old in text
    path.write_text(text.replace(old, new, 1))


def test_the_tree_is_the_release_its_manifest_names(manifest: dict) -> None:
    assert release.mismatches(manifest) == []


def test_a_changed_prompt_is_another_release(
    manifest: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(hosted, "SYSTEM", hosted.SYSTEM + " Be brief.")
    assert release.mismatches(manifest) == ["prompts"]


def test_a_changed_metric_is_another_release_and_its_prose_is_not(
    manifest: dict, tree: Path
) -> None:
    payments = tree / "semantics" / "metricflow" / "payments.yml"
    edit(payments, "The share of the City of Chicago's", "The fraction of the City of Chicago's")
    assert release.mismatches(manifest, tree) == []
    edit(payments, "role: headline, version: 1}", "role: headline, version: 2}")
    assert release.mismatches(manifest, tree) == ["metrics"]


def test_a_changed_policy_is_another_release_and_its_layout_is_not(
    manifest: dict, tree: Path
) -> None:
    policy = tree / "agent" / "policy" / "tools.cedar"
    policy.write_text("// a comment\n\n" + policy.read_text().replace("\n", "\n  "))
    assert release.mismatches(manifest, tree) == []
    edit(policy, "permit (", "forbid (")
    assert release.mismatches(manifest, tree) == ["tools"]


def test_a_paid_model_is_no_release(manifest: dict) -> None:
    assert release.mismatches(manifest | {"model": "example/paid-model"}) == ["model"]


def test_the_command_prints_the_manifest_the_tree_makes(
    manifest: dict, capsys: pytest.CaptureFixture[str]
) -> None:
    release.main()
    assert yaml.safe_load(capsys.readouterr().out) == manifest
