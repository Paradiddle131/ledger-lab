"""CI holds no GCP credential or lab project, runs every gate of `make check` on every pull request,
only the release workflow, on main, may sign, and only a job running no code from the checkout may
write on the PR."""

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
    r"|google-github-actions/|googleapis|id-token|ACTIONS_ID_TOKEN|pull_request_target|workflow_run"
)
READ_ONLY = ({"contents": "read"}, {})
SIGNS = {"contents": "read", "id-token": "write", "attestations": "write"}
SIGNER = ("actions/download-artifact@", "actions/attest@")
GRANT = re.compile(r"^ +id-token: write$", re.MULTILINE)
REPORTS = {"contents": "read", "actions": "read", "pull-requests": "write"}
# Commands that run nothing from the checkout: a clone, the API, and the rules collection's scripts;
# no second command and no shell substitution, only the expressions Actions fills in.
OUTSIDE = re.compile(r"(git clone|gh |python3 \.\./loadout/)(?:[^;&|`$\n]|\$\{\{[^}]*\}\})*")


def signer_only(job: dict) -> bool:
    return all(set(s) <= {"uses", "with"} and s["uses"].startswith(SIGNER) for s in job["steps"])


def runs_nothing_checked_out(job: dict) -> bool:
    return all(
        OUTSIDE.fullmatch(s["run"].strip()) if "run" in s else s["uses"].startswith(READERS)
        for s in job["steps"]
    )


READERS = ("actions/checkout@", "actions/download-artifact@")


def findings(text: str, signs: bool = False) -> list[str]:
    found = [
        f"names {m.group(0)!r}" for m in REFUSED.finditer(GRANT.sub("", text) if signs else text)
    ]
    workflow = yaml.safe_load(text) or {}
    if workflow.get("permissions") not in READ_ONLY:
        found.append(f"top-level permissions are {workflow.get('permissions')!r}, not read-only")
    for name, job in (workflow.get("jobs") or {}).items():
        grant = job.get("permissions", {})
        if grant == REPORTS and runs_nothing_checked_out(job):
            continue
        if grant not in READ_ONLY and not (signs and grant == SIGNS and signer_only(job)):
            found.append(f"job {name} widens permissions to {grant!r}")
    return found


def test_there_is_a_workflow() -> None:
    assert WORKFLOWS, "no workflow under .github/workflows"


@pytest.mark.parametrize("workflow", WORKFLOWS, ids=lambda p: p.name)
def test_no_workflow_holds_a_gcp_credential(workflow: Path) -> None:
    assert findings(workflow.read_text(), signs=workflow.name == "release.yml") == []


def test_only_main_reaches_the_signing_workflow() -> None:
    workflow = yaml.safe_load((FOLDER / "release.yml").read_text())
    assert workflow.get("on", workflow.get(True)) == {"push": {"branches": ["main"]}}


def test_every_gate_of_make_check_runs_on_every_pull_request_and_on_main() -> None:
    workflow = yaml.safe_load((FOLDER / "check.yml").read_text())
    triggers = workflow.get("on", workflow.get(True))
    assert "pull_request" in triggers and triggers["push"]["branches"] == ["main"]
    makefile = (FOLDER.parents[1] / "Makefile").read_text()
    gates = set(re.search(r"^check: (.*)$", makefile, re.MULTILINE)[1].split())
    runs = " ".join(s.get("run", "") for job in workflow["jobs"].values() for s in job["steps"])
    ran = {t for line in re.findall(r"\bmake ([\w -]+)", runs) for t in line.split()}
    assert gates <= ran, f"no job runs {sorted(gates - ran)}"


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


SIGNING = (
    "permissions:\n  contents: read\njobs:\n  a:\n    permissions:\n      contents: read\n"
    "      id-token: write\n      attestations: write\n    steps:\n"
    "      - uses: actions/attest@abc\n"
)


REPORTER = (
    "permissions:\n  contents: read\njobs:\n  r:\n    permissions:\n      contents: read\n"
    "      actions: read\n      pull-requests: write\n    steps:\n"
    "      - uses: actions/checkout@abc\n"
    "      - run: python3 ../loadout/skills/review/scripts/ci_report.py --pr 1\n"
)


def test_only_a_job_that_runs_nothing_checked_out_may_write_on_the_pr() -> None:
    assert findings(REPORTER) == []
    for planted in (
        "make check",
        "uv run python -m x",
        "python3 tool.py",
        "gh api x; make check",
        "python3 ../loadout/x.py && ./run.sh",
        "gh api $(./leak.sh)x | sh",
    ):
        assert findings(REPORTER + f"      - run: {planted}\n") != [], planted
    assert findings(REPORTER + "      - uses: some/action@abc\n") != []


def test_only_a_job_that_runs_just_the_signer_may_hold_the_signing_grant() -> None:
    assert findings(SIGNING, signs=True) == []
    assert findings(SIGNING) != []
    assert findings(SIGNING + "      - run: uv run python -m x\n", signs=True) != []
    exchange = '      - run: curl "$ACTIONS_ID_TOKEN_REQUEST_URL" | curl -d @- sts.googleapis.com\n'
    assert findings(SIGNING + exchange, signs=True) != []
    hidden = SIGNING.replace("id-token: write", "id-token: write # ${{ secrets.KEY }}")
    assert findings(hidden, signs=True) != []
    wider = SIGNING.replace("contents: read\n      id-token", "contents: write\n      id-token")
    assert findings(wider, signs=True) != []
