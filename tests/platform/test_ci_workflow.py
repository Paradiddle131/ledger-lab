"""CI holds no GCP credential or lab project, runs `make check` on every pull request, and only
the release workflow, on main, may sign."""

import re
from pathlib import Path

import pytest
import yaml
from gcp_project import FOREIGN, VARIABLE

FOLDER = Path(__file__).resolve().parents[2] / ".github" / "workflows"
WORKFLOWS = sorted(FOLDER.glob("*.y*ml"))
# Raw text, so a `run:` export counts too.
REFUSED = re.compile(
    rf"{VARIABLE}|\b{FOREIGN}\b|GOOGLE_\w+|CLOUDSDK_\w+|\b(?:secrets|vars)\s*[.\[]"
    r"|google-github-actions/|id-token|pull_request_target|workflow_run"
)
READ_ONLY = ({"contents": "read"}, {})
SIGNS = {"contents": "read", "id-token": "write", "attestations": "write"}


def findings(text: str, signs: bool = False) -> list[str]:
    found = [f"names {m.group(0)!r}" for m in REFUSED.finditer(text)]
    if signs:
        found = [f for f in found if f != "names 'id-token'"]
    workflow = yaml.safe_load(text) or {}
    if workflow.get("permissions") not in READ_ONLY:
        found.append(f"top-level permissions are {workflow.get('permissions')!r}, not read-only")
    for name, job in (workflow.get("jobs") or {}).items():
        if "permissions" in job and job["permissions"] not in (*READ_ONLY, *[SIGNS] * signs):
            found.append(f"job {name} widens permissions to {job['permissions']!r}")
    return found


def test_there_is_a_workflow() -> None:
    assert WORKFLOWS, "no workflow under .github/workflows"


@pytest.mark.parametrize("workflow", WORKFLOWS, ids=lambda p: p.name)
def test_no_workflow_holds_a_gcp_credential(workflow: Path) -> None:
    assert findings(workflow.read_text(), signs=workflow.name == "release.yml") == []


def test_only_main_reaches_the_signing_workflow() -> None:
    workflow = yaml.safe_load((FOLDER / "release.yml").read_text())
    assert workflow.get("on", workflow.get(True)) == {"push": {"branches": ["main"]}}
    assert all(set(job["permissions"]) <= set(SIGNS) for job in workflow["jobs"].values())


def test_make_check_runs_on_every_pull_request_and_on_main() -> None:
    workflow = yaml.safe_load((FOLDER / "check.yml").read_text())
    triggers = workflow.get("on", workflow.get(True))
    assert "pull_request" in triggers and triggers["push"]["branches"] == ["main"]
    runs = [s.get("run") for job in workflow["jobs"].values() for s in job["steps"]]
    assert "make check" in runs, runs


SAFE = "permissions:\n  contents: read\njobs:\n  c:\n    steps:\n"


@pytest.mark.parametrize(
    "planted",
    [
        SAFE + f"      - env:\n          {VARIABLE}: p\n",
        SAFE + f"      - run: export {VARIABLE}=p; make check\n",
        SAFE + f"      - run: echo {FOREIGN}=p >> $GITHUB_ENV\n",
        SAFE + "      - run: make check GOOGLE_CLOUD_PROJECT=p\n",
        SAFE + "      - env:\n          GOOGLE_APPLICATION_CREDENTIALS: k.json\n",
        SAFE + "      - run: echo ${{ secrets['KEY'] }}\n",
        SAFE + "      - run: echo ${{ vars.PROJECT }}\n",
        SAFE + "      - uses: google-github-actions/auth@v2\n",
        "on:\n  pull_request_target:\n" + SAFE,
        "permissions:\n  id-token: write\njobs: {}\n",
        "jobs:\n  c:\n    steps: []\n",
        SAFE.replace("    steps:", "    permissions: write-all\n    steps:") + "      - run: x\n",
    ],
)
def test_a_planted_credential_or_grant_is_refused(planted: str) -> None:
    assert findings(planted) != []


def test_the_signing_workflow_holds_no_wider_grant() -> None:
    wider = SAFE.replace(
        "    steps:", "    permissions:\n      contents: write\n      id-token: write\n    steps:"
    )
    assert findings(wider + "      - run: x\n", signs=True) != []
