"""`make evals` and `make eval-report` read the lab's cost before and after their run in the lab's
own environment, and run it alone elsewhere: make runs over a stub `uv`, first on PATH, that logs
each call and answers with a chosen exit code; only `platform/gcp_project.py`, which calls nothing,
runs for real."""

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
OWN = {"LEDGER_LAB_GCP_PROJECT": "example-lab-project"}

FAKE_UV = f"""#!{sys.executable}
import os, subprocess, sys
line = " ".join(sys.argv[1:])
def log(event):
    with open(os.environ["FAKE_LOG"], "a") as file:
        file.write(event + "\\n")
if line == "run --no-sync python -E platform/gcp_project.py":
    sys.exit(subprocess.run([sys.executable, "platform/gcp_project.py"]).returncode)
if line == "run --no-sync python -E platform/cost_check.py":
    log("cost")
    codes = os.environ.get("FAKE_COST_CODES", "").split()
    done = open(os.environ["FAKE_LOG"]).read().count("cost") - 1
    sys.exit(int(codes[done]) if done < len(codes) else 0)
if line in ("run python -m agent.evals.runs", "run python -m agent.evals.report"):
    log("evals")
    sys.exit(int(os.environ.get("FAKE_EVALS_CODE", "0")))
"""


TARGETS = ("evals", "eval-report")


@pytest.fixture(params=TARGETS)
def target(request: pytest.FixtureRequest) -> str:
    return request.param


def make_evals(
    tmp_path: Path, env: dict[str, str], target: str = "evals", **fake: str
) -> tuple[int, list[str]]:
    stub = tmp_path / "bin"
    stub.mkdir()
    (stub / "uv").write_text(FAKE_UV)
    (stub / "uv").chmod(0o755)
    log = tmp_path / "log"
    log.touch()
    base = {
        k: v
        for k, v in os.environ.items()
        if k not in {"LEDGER_LAB_GCP_PROJECT", "GCP_PROJECT", "MAKEFLAGS", "MAKEFILES"}
    }
    tool = shutil.which("make")
    assert tool is not None
    done = subprocess.run(
        [tool, "--no-print-directory", target],
        cwd=REPO,
        env=base | env | fake | {"PATH": f"{stub}:{base['PATH']}", "FAKE_LOG": str(log)},
        capture_output=True,
        text=True,
        check=False,
    )
    return done.returncode, log.read_text().split()


def test_in_the_own_environment_the_cost_is_read_before_and_after(
    tmp_path: Path, target: str
) -> None:
    assert make_evals(tmp_path, OWN, target) == (0, ["cost", "evals", "cost"])


def test_a_failed_run_is_still_read_after_and_fails_make(tmp_path: Path, target: str) -> None:
    assert make_evals(tmp_path, OWN, target, FAKE_EVALS_CODE="3") == (
        2,
        ["cost", "evals", "cost"],
    )


def test_a_failed_read_before_stops_the_run_and_a_failed_read_after_fails_make(
    tmp_path: Path, target: str
) -> None:
    before, after = tmp_path / "before", tmp_path / "after"
    before.mkdir()
    after.mkdir()
    assert make_evals(before, OWN, target, FAKE_COST_CODES="1") == (2, ["cost"])
    assert make_evals(after, OWN, target, FAKE_COST_CODES="0 1") == (
        2,
        ["cost", "evals", "cost"],
    )


@pytest.mark.parametrize(
    "env", [{}, {"GCP_PROJECT": "another-lab"}, OWN | {"GCP_PROJECT": "another-lab"}]
)
def test_elsewhere_the_run_goes_alone(tmp_path: Path, env: dict[str, str], target: str) -> None:
    assert make_evals(tmp_path, env, target) == (0, ["evals"])
