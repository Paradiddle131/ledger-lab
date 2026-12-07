"""`make test`, and so `make check`, reads the lab's cost before and after pytest in the lab's own
environment, and runs pytest alone elsewhere.

Makes run over a stub `uv` that logs each call; the stub asks `platform/gcp_project.py` whether
pytest's environment holds the lab's project. No GCP call and no real test suite runs.
"""

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from tests.platform.test_cost_check import PARENT_MAKE

REPO = Path(__file__).resolve().parents[2]
PROJECT = "example-lab-project"

OWN = {"LEDGER_LAB_GCP_PROJECT": PROJECT}
FOREIGN_OVER_OWN = {"LEDGER_LAB_GCP_PROJECT": PROJECT, "GCP_PROJECT": "another-lab"}
INVOCATIONS = [["test"], ["-j8", "check"]]
INVOCATION_IDS = ["test", "j8-check"]
BRACKETED = ["cost", "pytest:own", "cost"]

# The stub `uv`. It logs `sync` for `uv sync`, `decider`, `cost` and `pytest:<own|elsewhere>` (what
# pytest's environment holds), and nothing for any other call; it keeps pytest's command line. The
# decider is the real script unless FAKE_DECIDER gives its output; the cost read exits with the
# next code of FAKE_COST_CODES (0 once they run out), pytest with FAKE_PYTEST_CODE.
FAKE_UV = f"""#!{sys.executable}
import os, subprocess, sys
args = sys.argv[1:]
line = " ".join(args)
def log(event):
    with open(os.environ["FAKE_LOG"], "a") as file:
        file.write(event + "\\n")
if args[:1] == ["sync"]:
    log("sync")
elif line == "run --no-sync python -E platform/gcp_project.py":
    log("decider")
    if "FAKE_DECIDER" in os.environ:
        print(os.environ["FAKE_DECIDER"])
        sys.exit(0)
    sys.exit(subprocess.run([sys.executable, "platform/gcp_project.py"]).returncode)
elif line == "run --no-sync python -E platform/cost_check.py":
    log("cost")
    counter = os.environ["FAKE_LOG"] + ".cost"
    done = int(open(counter).read()) if os.path.exists(counter) else 0
    open(counter, "w").write(str(done + 1))
    codes = os.environ.get("FAKE_COST_CODES", "").split()
    sys.exit(int(codes[done]) if done < len(codes) else 0)
elif args[:2] == ["run", "pytest"]:
    sys.path.insert(0, "platform")
    from gcp_project import lab_project_or_none
    log("pytest:" + ("own" if lab_project_or_none() is not None else "elsewhere"))
    with open(os.environ["FAKE_LOG"] + ".loadout", "w") as file:
        file.write(os.environ.get("LOADOUT", "<unset>"))
    with open(os.environ["FAKE_LOG"] + ".args", "w") as file:
        file.write(line)
    sys.exit(int(os.environ.get("FAKE_PYTEST_CODE", "0")))
sys.exit(0)
"""


def environment(tmp_path: Path, lab: dict[str, str], **fake: str) -> dict[str, str]:
    """This process's environment without the lab and foreign variables or make's own, plus `lab`
    and a stub `uv` first on PATH."""
    stubs = tmp_path / "bin"
    stubs.mkdir(exist_ok=True)
    uv = stubs / "uv"
    uv.write_text(FAKE_UV)
    uv.chmod(0o755)
    base = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith("LEDGER_LAB_") and k not in ("GCP_PROJECT", *PARENT_MAKE)
    }
    base["PATH"] = f"{stubs}{os.pathsep}{base['PATH']}"
    base["FAKE_LOG"] = str(tmp_path / "uv.log")
    return base | lab | fake


def run(
    tmp_path: Path, lab: dict[str, str], *args: str, **fake: str
) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    """make with `args` over the stub; its result and the stub's events, in order."""
    env = environment(tmp_path, lab, **fake)
    guards = tmp_path / "loadout" / "cloud" / "githooks"
    guards.mkdir(parents=True, exist_ok=True)
    (guards / "check-process-ids.py").write_text("")
    (guards / "check-portable.sh").write_text("")
    tool = shutil.which("make")
    assert tool is not None
    result = subprocess.run(
        [tool, "--no-print-directory", f"LOADOUT={tmp_path / 'loadout'}", *args],
        capture_output=True,
        text=True,
        check=False,
        cwd=REPO,
        env=env,
        timeout=120,
    )
    assert PROJECT not in result.stdout + result.stderr
    log = Path(env["FAKE_LOG"])
    events = log.read_text().splitlines() if log.exists() else []
    assert "decider" in events, result.stdout + result.stderr
    assert "sync" in events[: events.index("decider")]
    return result, [e for e in events if e not in ("sync", "decider")]


@pytest.mark.parametrize("target", INVOCATIONS, ids=INVOCATION_IDS)
def test_in_the_own_environment_the_reads_bracket_pytest(tmp_path: Path, target: list[str]) -> None:
    result, events = run(tmp_path, OWN, *target)
    assert result.returncode == 0, result.stdout + result.stderr
    assert events == BRACKETED


@pytest.mark.parametrize("lab", [{}, FOREIGN_OVER_OWN], ids=["unset", "foreign"])
def test_elsewhere_pytest_runs_alone(tmp_path: Path, lab: dict[str, str]) -> None:
    result, events = run(tmp_path, lab, "test")
    assert result.returncode == 0, result.stdout + result.stderr
    assert events == ["pytest:elsewhere"]


def test_elsewhere_a_failed_pytest_fails_make(tmp_path: Path) -> None:
    result, events = run(tmp_path, {}, "test", FAKE_PYTEST_CODE="1")
    assert result.returncode != 0
    assert events == ["pytest:elsewhere"]


def test_a_failed_read_before_stops_pytest(tmp_path: Path) -> None:
    result, events = run(tmp_path, OWN, "test", FAKE_COST_CODES="1")
    assert result.returncode != 0
    assert events == ["cost"]


def test_a_failed_pytest_is_still_read_after_and_fails_make(tmp_path: Path) -> None:
    result, events = run(tmp_path, OWN, "test", FAKE_PYTEST_CODE="1")
    assert result.returncode != 0
    assert events == BRACKETED


def test_a_failed_read_after_fails_make(tmp_path: Path) -> None:
    result, events = run(tmp_path, OWN, "test", FAKE_COST_CODES="0 1")
    assert result.returncode != 0
    assert events == BRACKETED


def test_a_decider_answering_neither_word_stops_make(tmp_path: Path) -> None:
    result, events = run(tmp_path, OWN, "test", FAKE_DECIDER="maybe")
    assert result.returncode != 0
    assert events == []


def test_a_lab_variable_emptied_on_makes_command_line_is_seen_by_the_decider(
    tmp_path: Path,
) -> None:
    result, events = run(tmp_path, OWN, "LEDGER_LAB_GCP_PROJECT=", "test")
    assert result.returncode == 0, result.stdout + result.stderr
    assert events == ["pytest:elsewhere"]
