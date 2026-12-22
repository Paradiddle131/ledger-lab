"""Checks that `make test` and `make check` read the lab's cost around pytest, and only there."""

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from tests.make_recipes import dry_run, make
from tests.platform.test_cost_check import PARENT_MAKE

REPO = Path(__file__).resolve().parents[2]
PROJECT = "example-lab-project"

OWN = {"LEDGER_LAB_GCP_PROJECT": PROJECT}
FOREIGN_OVER_OWN = {"LEDGER_LAB_GCP_PROJECT": PROJECT, "GCP_PROJECT": "another-lab"}
ELSEWHERE = {
    "unset": {},
    "blank": {"LEDGER_LAB_GCP_PROJECT": "  "},
    "foreign": FOREIGN_OVER_OWN,
    "foreign-alone": {"GCP_PROJECT": "another-lab"},
}
INVOCATIONS = [["test"], ["-j8", "check"], ["-j8", "-k", "check"]]
INVOCATION_IDS = ["test", "j8-check", "j8-k-check"]
BRACKETED = ["cost", "pytest:own", "cost"]

# The stub `uv` logs its calls; the FAKE_* variables steer its answers.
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
elif line == "run --no-sync python models/dry_run.py":
    log("dry-run")
    sys.exit(int(os.environ.get("FAKE_DRY_RUN_CODE", "0")))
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
    env = environment(tmp_path, lab, **fake)
    guards = tmp_path / "loadout" / "cloud" / "githooks"
    guards.mkdir(parents=True, exist_ok=True)
    (guards / "check-process-ids.py").write_text("")
    (guards / "check-portable.sh").write_text("")
    (tmp_path / "loadout" / "bin").mkdir(exist_ok=True)
    (tmp_path / "loadout" / "bin" / "check-word-budgets").write_text("")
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


@pytest.mark.parametrize("lab", [OWN, *ELSEWHERE.values()], ids=["own", *ELSEWHERE.keys()])
def test_make_test_runs_pytest_with_n_auto(tmp_path: Path, lab: dict[str, str]) -> None:
    result, _ = run(tmp_path, lab, "test")
    assert result.returncode == 0, result.stdout + result.stderr
    assert (tmp_path / "uv.log.args").read_text() == "run pytest -n auto"


@pytest.mark.parametrize("target", INVOCATIONS, ids=INVOCATION_IDS)
def test_in_the_own_environment_the_reads_bracket_pytest(tmp_path: Path, target: list[str]) -> None:
    result, events = run(tmp_path, OWN, *target)
    assert result.returncode == 0, result.stdout + result.stderr
    assert events == BRACKETED


@pytest.mark.parametrize("target", INVOCATIONS, ids=INVOCATION_IDS)
@pytest.mark.parametrize("lab", ELSEWHERE.values(), ids=ELSEWHERE.keys())
def test_elsewhere_pytest_runs_alone(
    tmp_path: Path, lab: dict[str, str], target: list[str]
) -> None:
    result, events = run(tmp_path, lab, *target)
    assert result.returncode == 0, result.stdout + result.stderr
    assert events == ["pytest:elsewhere"]


PARENT_ROUTES = {
    "makeflags": ("MAKEFLAGS", f"LEDGER_LAB_GCP_PROJECT={PROJECT}"),
    "gnumakeflags": ("GNUMAKEFLAGS", f"LEDGER_LAB_GCP_PROJECT={PROJECT}"),
    "makefiles": ("MAKEFILES", "@FILE@"),
}


@pytest.mark.parametrize(("variable", "value"), PARENT_ROUTES.values(), ids=PARENT_ROUTES.keys())
def test_a_lab_variable_from_a_parent_make_does_not_reach_the_make_under_test(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, variable: str, value: str
) -> None:
    if value == "@FILE@":
        parent = tmp_path / "parent.mk"
        parent.write_text(f"export LEDGER_LAB_GCP_PROJECT = {PROJECT}\n")
        value = str(parent)
    monkeypatch.setenv(variable, value)
    result, events = run(tmp_path, {}, "test")
    assert result.returncode == 0, result.stdout + result.stderr
    assert events == ["pytest:elsewhere"]


def test_no_parent_make_variable_reaches_the_make_under_test(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for variable in PARENT_MAKE:
        monkeypatch.setenv(variable, "parent")
    assert not set(PARENT_MAKE) & set(environment(tmp_path, {}))


@pytest.mark.parametrize("target", INVOCATIONS, ids=INVOCATION_IDS)
def test_elsewhere_a_failed_pytest_fails_make(tmp_path: Path, target: list[str]) -> None:
    result, events = run(tmp_path, {}, *target, FAKE_PYTEST_CODE="1")
    assert result.returncode != 0
    assert events == ["pytest:elsewhere"]


@pytest.mark.parametrize("target", INVOCATIONS, ids=INVOCATION_IDS)
def test_a_failed_read_before_stops_pytest(tmp_path: Path, target: list[str]) -> None:
    result, events = run(tmp_path, OWN, *target, FAKE_COST_CODES="1")
    assert result.returncode != 0
    assert events == ["cost"]


@pytest.mark.parametrize("target", INVOCATIONS, ids=INVOCATION_IDS)
def test_a_failed_pytest_is_still_read_after_and_fails_make(
    tmp_path: Path, target: list[str]
) -> None:
    result, events = run(tmp_path, OWN, *target, FAKE_PYTEST_CODE="1")
    assert result.returncode != 0
    assert events == BRACKETED


@pytest.mark.parametrize("target", INVOCATIONS, ids=INVOCATION_IDS)
@pytest.mark.parametrize("pytest_code", ["0", "1"])
def test_a_failed_read_after_fails_make(
    tmp_path: Path, pytest_code: str, target: list[str]
) -> None:
    result, events = run(
        tmp_path, OWN, *target, FAKE_COST_CODES="0 1", FAKE_PYTEST_CODE=pytest_code
    )
    assert result.returncode != 0
    assert events == BRACKETED


@pytest.mark.parametrize("target", INVOCATIONS, ids=INVOCATION_IDS)
@pytest.mark.parametrize("answer", ["", "maybe", "own maybe", "elsewhere own", " own"])
def test_a_decider_answering_neither_word_stops_make(
    tmp_path: Path, answer: str, target: list[str]
) -> None:
    result, events = run(tmp_path, OWN, *target, FAKE_DECIDER=answer)
    assert result.returncode != 0
    assert "answered neither own nor elsewhere" in result.stderr
    assert events == []


COMMAND_LINE = {
    "lab-set-from-none": ({}, f"LEDGER_LAB_GCP_PROJECT={PROJECT}", "own"),
    "foreign-emptied": (FOREIGN_OVER_OWN, "GCP_PROJECT=", "own"),
    "foreign-set-over-own": (OWN, "GCP_PROJECT=another-lab", "elsewhere"),
    "lab-emptied-over-own": (OWN, "LEDGER_LAB_GCP_PROJECT=", "elsewhere"),
}


@pytest.mark.parametrize("target", INVOCATIONS, ids=INVOCATION_IDS)
@pytest.mark.parametrize(
    ("lab", "assignment", "seen"), COMMAND_LINE.values(), ids=COMMAND_LINE.keys()
)
def test_a_variable_on_makes_command_line_reaches_the_decider_as_it_reaches_pytest(
    tmp_path: Path, lab: dict[str, str], assignment: str, seen: str, target: list[str]
) -> None:
    result, events = run(tmp_path, lab, assignment, *target)
    assert result.returncode == 0, result.stdout + result.stderr
    assert events == (BRACKETED if seen == "own" else ["pytest:elsewhere"])


EXTRA_MK = "override COST_CHECK = :\nPYTEST = exit\n"
TARGET_MK = "test: override COST_CHECK = :\ntest: override PYTEST = exit\n"
BYPASSES = {
    "cost-command-line": (["COST_CHECK=:"], {}),
    "cost-makeflags": ([], {"MAKEFLAGS": "COST_CHECK=:"}),
    "cost-environment-e": (["-e"], {"COST_CHECK": ":"}),
    "pytest-command-line": (["PYTEST=exit"], {}),
    "pytest-makeflags": ([], {"MAKEFLAGS": "PYTEST=exit"}),
    "pytest-environment-e": (["-e"], {"PYTEST": "exit"}),
    "eval-target": (["--eval=test: override COST_CHECK = :"], {}),
    "makefiles-target": ([], {"MAKEFILES": "@TMP@/target.mk"}),
    "extra-makefile": (["-f", "Makefile", "-f", "@TMP@/extra.mk"], {}),
}


@pytest.mark.parametrize("target", INVOCATIONS, ids=INVOCATION_IDS)
@pytest.mark.parametrize(("extra", "env"), BYPASSES.values(), ids=BYPASSES.keys())
def test_the_listed_routes_leave_both_reads_around_pytest(
    tmp_path: Path, extra: list[str], env: dict[str, str], target: list[str]
) -> None:
    (tmp_path / "extra.mk").write_text(EXTRA_MK)
    (tmp_path / "target.mk").write_text(TARGET_MK)
    swap = lambda text: text.replace("@TMP@", str(tmp_path))  # noqa: E731
    args = [swap(a) for a in extra]
    result, events = run(tmp_path, OWN | {k: swap(v) for k, v in env.items()}, *args, *target)
    assert result.returncode == 0, result.stdout + result.stderr
    assert events == BRACKETED


def test_a_loadout_holding_a_quote_reaches_pytest_as_given(tmp_path: Path) -> None:
    quoted = f"{tmp_path}/loadout'; exit 0; '"
    result, events = run(tmp_path, OWN, f"LOADOUT={quoted}", "test")
    assert result.returncode == 0, result.stdout + result.stderr
    assert events == BRACKETED
    assert (tmp_path / "uv.log.loadout").read_text() == quoted


def test_with_no_loadout_given_pytest_gets_the_makefiles_default(tmp_path: Path) -> None:
    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)
    (home / ".claude" / "CLAUDE.md").write_text(
        "The collection of rules is cloned at `/example/rules-clone` (stand-in).\n"
    )
    env = environment(tmp_path, OWN) | {"HOME": str(home)}
    env.pop("LOADOUT", None)
    tool = shutil.which("make")
    assert tool is not None
    result = subprocess.run(
        [tool, "--no-print-directory", "test"],
        capture_output=True,
        text=True,
        check=False,
        cwd=REPO,
        env=env,
        timeout=120,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert Path(env["FAKE_LOG"] + ".loadout").read_text() == "/example/rules-clone"


SHELL_ROUTES = {
    "eval-shell": ["--eval=test: SHELL = /bin/true"],
    "eval-shellflags": ["--eval=test: .SHELLFLAGS = -c true"],
    "makefiles-shell": ["@MK@"],
}


@pytest.mark.parametrize("extra", SHELL_ROUTES.values(), ids=SHELL_ROUTES.keys())
def test_a_shell_set_for_the_test_target_stops_make_before_any_read(
    tmp_path: Path, extra: list[str]
) -> None:
    (tmp_path / "shell.mk").write_text("test: SHELL = /bin/true\n")
    env: dict[str, str] = {}
    if extra == ["@MK@"]:
        extra, env = [], {"MAKEFILES": str(tmp_path / "shell.mk")}
    env_all = environment(tmp_path, OWN | env)
    tool = shutil.which("make")
    assert tool is not None
    result = subprocess.run(
        [tool, "--no-print-directory", f"LOADOUT={tmp_path / 'loadout'}", *extra, "test"],
        capture_output=True,
        text=True,
        check=False,
        cwd=REPO,
        env=env_all,
        timeout=120,
    )
    log = Path(env_all["FAKE_LOG"])
    events = log.read_text().splitlines() if log.exists() else []
    assert result.returncode != 0
    assert "SHELL or .SHELLFLAGS" in result.stderr
    assert not [e for e in events if e != "sync"]


def test_under_posix_a_failed_pytest_is_still_read_after(tmp_path: Path) -> None:
    result, events = run(tmp_path, OWN, "--eval=.POSIX:", "test", FAKE_PYTEST_CODE="1")
    assert result.returncode != 0
    assert events == BRACKETED


MAKES_OWN = {"MAKEFLAGS", "CURDIR", "MAKEFILE_LIST", "SHELL", ".DEFAULT_GOAL"}


def defined_variables() -> list[str]:
    """The Makefile's own variables, from make's database."""
    database = make("-pRrq", check=False).stdout.splitlines()
    return sorted(
        words[0]
        for origin, line in zip(database, database[1:], strict=False)
        if origin.startswith("# makefile")
        and len(words := line.split()) > 1
        and words[1] in ("=", ":=")
        and words[0] not in MAKES_OWN
    )


BARE = {"PATH": os.environ["PATH"], "HOME": os.environ["HOME"]}
MAKE_FLAGS = {"MAKEFLAGS", "MFLAGS", "GNUMAKEFLAGS"}


def undefined_warnings(target: str) -> set[str]:
    run = make("-n", "--warn-undefined-variables", target, env=BARE)
    return {line for line in run.stderr.splitlines() if "undefined variable" in line}


def test_no_make_variable_rewrites_the_test_recipe_and_it_runs_python_with_e() -> None:
    plain = dry_run("test", env=BARE)
    names = defined_variables()
    assert names, "no Makefile variable found"
    assert dry_run("test", *(f"{name}=injected" for name in names)) == plain
    # make's own flags variables pass through: a junk value there is a usage error, not a rewrite.
    injected = {k: "injected" for k in os.environ if k not in MAKE_FLAGS} | {"PATH": BARE["PATH"]}
    assert dry_run("test", env=injected | {"HOME": "/injected"}) == plain
    assert undefined_warnings("test") == undefined_warnings("sync")
    for override in ("SHELL=/bin/bash", ".SHELLFLAGS=-xc"):
        assert make("-n", "test", override, check=False).returncode != 0, override
    assert plain.count("python -E platform/") == 3
    assert "python platform/" not in plain
