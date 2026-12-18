"""The CI workflows run with no GCP credential and no lab project, so CI never calls GCP."""

from pathlib import Path
from typing import Any

import pytest
import yaml
from gcp_project import FOREIGN, VARIABLE

WORKFLOWS = sorted((Path(__file__).resolve().parents[2] / ".github" / "workflows").glob("*.y*ml"))
CREDENTIAL_KEYS = {VARIABLE, FOREIGN, "GOOGLE_APPLICATION_CREDENTIALS", "CLOUDSDK_CORE_PROJECT"}


def walk(node: Any, path: str = "") -> list[tuple[str, Any]]:
    if isinstance(node, dict):
        return [item for key, value in node.items() for item in walk(value, f"{path}/{key}")]
    if isinstance(node, list):
        return [item for i, value in enumerate(node) for item in walk(value, f"{path}[{i}]")]
    return [(path, node)]


def credential_findings(workflow: dict[Any, Any]) -> list[str]:
    found = []
    for path, value in walk(workflow):
        if path.rsplit("/", 1)[-1] in CREDENTIAL_KEYS:
            found.append(f"{path} sets a GCP project or credential")
        if isinstance(value, str) and "secrets." in value.replace(" ", ""):
            found.append(f"{path} reads a secret")
        if isinstance(value, str) and "google-github-actions/" in value:
            found.append(f"{path} uses a Google auth or setup action")
    for path, value in walk(workflow.get("permissions", {})) + [
        (path, value) for path, value in walk(workflow.get("jobs", {})) if "/permissions" in path
    ]:
        if path.endswith("id-token") or value in ("write", "write-all"):
            found.append(f"{path} grants {value}")
    return found


def test_there_is_a_workflow() -> None:
    assert WORKFLOWS, "no workflow under .github/workflows"


@pytest.mark.parametrize("workflow", WORKFLOWS, ids=lambda p: p.name)
def test_no_workflow_holds_a_gcp_credential(workflow: Path) -> None:
    assert credential_findings(yaml.safe_load(workflow.read_text())) == []


@pytest.mark.parametrize(
    "planted",
    [
        {"env": {VARIABLE: "some-project"}},
        {"jobs": {"check": {"steps": [{"env": {FOREIGN: "x"}}]}}},
        {"jobs": {"check": {"steps": [{"run": "echo ${{ secrets.KEY }}"}]}}},
        {"jobs": {"check": {"steps": [{"uses": "google-github-actions/auth@v2"}]}}},
        {"permissions": {"id-token": "write"}},
        {"jobs": {"check": {"permissions": "write-all"}}},
    ],
)
def test_a_planted_credential_is_refused(planted: dict[str, Any]) -> None:
    assert credential_findings(planted) != []
