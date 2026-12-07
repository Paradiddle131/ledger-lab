"""A test whose marker calls GCP (`bucket`, `warehouse`, `fences`, `bigquery_persona`) runs only
with `LEDGER_LAB_LIVE_GCP_TESTS=1`: a child pytest given a widened `-m` and a project, with no
opt-in, reports each such test skipped by the opt-in, and runs no `gcloud`, `bq` or `gsutil`.

Each live make target, run by `make -s` over a stub `uv` that logs each call, runs the cost check,
its pytest (the one LIVE_PYTEST pins) with the opt-in, and the cost check again; a failed read
before stops the pytest, and a failed pytest or read fails make. No GCP call is made: the stub
stands in for every `uv` command the recipes run. `make warehouse-parity`, run the same way, reads
the cost before and after its two GCP steps, and a failed step or read fails make. Make runs with
an invented lab project, and every read, pytest and step must see it, so a read run with the
project emptied, unset or overridden by a foreign `GCP_PROJECT` (one that reads nothing) fails."""

import json
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from tests.conftest import LIVE_GCP_MARKERS, LIVE_GCP_OPT_IN
from tests.platform.test_cost_check import PARENT_MAKE

MARKERS = LIVE_GCP_MARKERS

REPO = Path(__file__).resolve().parents[1]

BUCKET = (
    "tests/ingest/test_bucket.py::test_the_landing_bucket_holds_the_local_landing_byte_for_byte"
)
WAREHOUSE = (
    "tests/ingest/test_load.py::test_each_landed_table_holds_the_same_rows_as_its_local_file"
)
PERSONA = (
    "tests/access/test_bigquery_personas.py"
    "::test_each_human_persona_queries_bigquery_as_its_own_identity"
)
FENCES = "tests/platform/test_cost_check.py::test_the_applied_fences_match_their_definitions[live]"
LIVE = {"bucket": BUCKET, "warehouse": WAREHOUSE, "fences": FENCES, "bigquery_persona": PERSONA}


def run_child(tmp_path: Path, marker: str, opt_in: str | None) -> tuple[str, bool]:
    """The child pytest's report, and whether it ran a GCP command, for `-m "<marker> or not
    <marker>"` on that marker's live test, with an invented project and landing set."""
    bin_dir, log = tmp_path / "bin", tmp_path / "ran"
    bin_dir.mkdir()
    for tool in ("gcloud", "bq", "gsutil"):
        stub = bin_dir / tool
        stub.write_text(f'#!/bin/sh\necho "{tool} $@" >> {shlex.quote(str(log))}\nexit 1\n')
        stub.chmod(0o755)
    (tmp_path / "landing").mkdir()
    env = {
        "PATH": f"{bin_dir}:/usr/bin:/bin",
        "HOME": str(tmp_path),
        "CLOUDSDK_CONFIG": str(tmp_path / "gcloud-config"),
        "LEDGER_LAB_GCP_PROJECT": "example-lab-project",
        "LEDGER_LAB_LANDING": str(tmp_path / "landing"),
        "LEDGER_LAB_AGENT_ACCOUNT": "the-agent",
        "LEDGER_LAB_HASH_KEY": "an-invented-key",
    }
    if opt_in is not None:
        env[LIVE_GCP_OPT_IN] = opt_in
    run = subprocess.run(  # noqa: S603
        [
            sys.executable,
            "-m",
            "pytest",
            "-m",
            f"{marker} or not {marker}",
            "-rs",
            "-p",
            "no:cacheprovider",
            LIVE[marker],
        ],
        capture_output=True,
        text=True,
        cwd=REPO,
        env=env,
        timeout=300,
        check=False,
    )
    return run.stdout + run.stderr, log.exists()


def test_every_live_marker_has_a_case() -> None:
    assert set(LIVE) == set(LIVE_GCP_MARKERS)


@pytest.mark.parametrize("marker", sorted(LIVE))
@pytest.mark.parametrize("opt_in", [None, "", "0", "yes"])
def test_a_widened_marker_selection_skips_the_live_test_without_the_opt_in(
    tmp_path: Path, marker: str, opt_in: str | None
) -> None:
    report, ran = run_child(tmp_path, marker, opt_in)
    assert not ran, report[-3000:]
    assert f"runs only with {LIVE_GCP_OPT_IN}=1" in report, report[-3000:]
    assert " passed" not in report and " failed" not in report, report[-3000:]


def test_with_the_opt_in_the_live_test_is_not_skipped_by_it(tmp_path: Path) -> None:
    report, _ = run_child(tmp_path, "warehouse", "1")
    assert f"runs only with {LIVE_GCP_OPT_IN}=1" not in report, report[-3000:]


def test_each_live_make_target_sets_the_opt_in() -> None:
    lines = (REPO / "Makefile").read_text().splitlines()
    exports = [line for line in lines if line.endswith(f"export {LIVE_GCP_OPT_IN} := 1")]
    assert len(exports) == 1, exports
    targets = set(exports[0].split(":")[0].split())
    live = {
        line.split(":")[0]
        for i, line in enumerate(lines)
        if line and not line.startswith(("\t", "#", " ", ".")) and ":" in line and ":=" not in line
        for recipe in [lines[i + 1 : i + 6]]
        if any(
            r.startswith("\t") and any(f"-m {m}" in r or f'"{m} ' in r for m in MARKERS)
            for r in recipe
        )
    }
    assert live, "no live target found"
    assert live <= targets, live - targets


def live_targets() -> list[str]:
    """The targets the Makefile's one opt-in line exports LEDGER_LAB_LIVE_GCP_TESTS for."""
    lines = (REPO / "Makefile").read_text().splitlines()
    (export,) = [line for line in lines if line.endswith(f"export {LIVE_GCP_OPT_IN} := 1")]
    return sorted(export.split(":")[0].split())


# Each live target's pytest command, as the stub `uv` logs it; every live target reads the month's
# cost before and after it, and a live target not listed here fails the tests below.
LIVE_PYTEST = {
    "ingest-live": "run pytest -m 'warehouse or bucket' tests/ingest",
    "bigquery-personas": "run pytest -m bigquery_persona tests/access/test_bigquery_personas.py",
    "bigquery-row-policies": (
        "run pytest -m bigquery_persona tests/access/test_row_policies.py "
        "tests/access/test_policy_tags.py"
    ),
    "bigquery-thresholds": "run pytest -m bigquery_persona tests/access/test_thresholds.py",
    "bigquery-purposes": "run pytest -m bigquery_persona tests/access/test_purpose_views.py",
    "bigquery-visibility": (
        "run pytest -m bigquery_persona -rP "
        "tests/access/test_visibility.py::test_every_persona_sees_its_matrix"
    ),
    "bigquery-agent": (
        "run pytest -m bigquery_persona -rA "
        "tests/agent/test_ask.py::test_two_personas_asking_the_same_question_get_different_rows "
        "tests/agent/test_ask.py::test_a_question_without_a_persona_gets_no_answer "
        "tests/agent/test_cost.py::test_runaway_join_stops_at_the_cap "
        "tests/agent/test_bigquery_mode.py::test_each_job_of_a_turn_carries_its_labels"
    ),
    "bigquery-native": (
        "run pytest -m bigquery_persona -rA tests/agent/test_native_mode.py"
        "::test_one_golden_question_is_answered_as_the_persona_with_the_verified_querys_rows"
    ),
    "fences-live": (
        "run pytest -m fences -rA --runxfail "
        "tests/platform/test_cost_check.py::test_the_applied_fences_match_their_definitions"
    ),
}

# The stub `uv`: it logs `sync` for the `sync` target's calls, `cost` for the cost read, `pytest`
# for a pytest run (keeping its arguments and the opt-in it sees), `step` for any other Python run
# (keeping its arguments), and anything else as `other`; the cost read exits with the next code of
# FAKE_COST_CODES and a step with the next of FAKE_STEP_CODES (0 once they run out), pytest with
# FAKE_PYTEST_CODE. At each cost read, pytest and step it also logs the lab project that
# `platform/gcp_project.py` sees in that call's environment (`<none>` for none, a blank one or a
# foreign session), so a call run with the project emptied, unset or overridden shows, and the
# call's whole environment and working directory, which make_live compares with make's own: with
# its arguments, they are every input a call's behaviour depends on but the repository's files, so
# a pytest the stub accepts runs as the reviewed recipe's does. It stands in for every `uv` call,
# so nothing the recipes start reaches GCP.
FAKE_UV = f"""#!{sys.executable}
import json, os, shlex, sys
args = sys.argv[1:]
line = shlex.join(args)
log = os.environ["FAKE_LOG"]
def note(event):
    with open(log, "a") as file:
        file.write(event + "\\n")
    if event != "sync":
        with open(log + ".env", "a") as file:
            file.write(json.dumps({{"cwd": os.getcwd(), "env": dict(os.environ)}}) + "\\n")
        sys.path.insert(0, {str(REPO / "platform")!r})
        from gcp_project import lab_project_or_none
        with open(log + ".seen", "a") as file:
            file.write((lab_project_or_none() or "<none>") + "\\n")
SYNC = (
    "run --no-sync python platform/installed_files.py ",
    "run --no-sync python platform/group_env.py ",
)
if args[:1] == ["sync"] or line.startswith(SYNC):
    note("sync")
elif line == "run --no-sync python -E platform/cost_check.py":
    note("cost")
    done = sum(1 for e in open(log).read().splitlines() if e == "cost") - 1
    codes = os.environ.get("FAKE_COST_CODES", "").split()
    sys.exit(int(codes[done]) if done < len(codes) else 0)
elif args[:2] == ["run", "pytest"]:
    note("pytest")
    with open(log + ".pytest", "a") as file:
        file.write(line + "\\n")
    with open(log + ".opt-in", "a") as file:
        file.write(os.environ.get("{LIVE_GCP_OPT_IN}", "<unset>") + "\\n")
    sys.exit(int(os.environ.get("FAKE_PYTEST_CODE", "0")))
elif args[:2] == ["run", "python"]:
    note("step")
    with open(log + ".steps", "a") as file:
        file.write(line + "\\n")
    done = sum(1 for e in open(log).read().splitlines() if e == "step") - 1
    codes = os.environ.get("FAKE_STEP_CODES", "").split()
    sys.exit(int(codes[done]) if done < len(codes) else 0)
else:
    note("other " + line)
"""

# The variables pytest reads its options and plugins from, set in make_live's make to options that
# would leave the tests unrun; each live target clears them for its pytest.
PYTEST_FROM_ENVIRONMENT = {
    "PYTEST_ADDOPTS": "--collect-only",
    "PYTEST_PLUGINS": "an_invented_plugin",
}
# What make itself adds to its recipes' environment, beside PWD, which the shell sets.
MAKES_OWN = ("MAKEFLAGS", "MFLAGS", "MAKELEVEL")
# The GCP tools a recipe could call directly: make_live puts failing stubs of them first on PATH,
# with no proxy variable, and fails if any ran.
GCP_TOOLS = ("gcloud", "bq", "gsutil", "curl")


# The lab project make_live's make runs with: invented, and seen only by the stub `uv`.
PROJECT = "example-lab-project"


def differing(seen: dict[str, str], expected: dict[str, str]) -> list[str]:
    """The names of the variables whose values differ between the two, unset counting as a value;
    names only, so no value of the environment reaches a report."""
    return sorted(k for k in set(seen) | set(expected) if seen.get(k) != expected.get(k))


def make_live(tmp_path: Path, target: str, **fake: str) -> tuple[int, str, list[str], Path]:
    """`make -s <target>` over the stub `uv`, first on PATH beside failing stubs of the GCP tools,
    with an invented lab project and no other lab variable, no foreign one, no injected token, no
    proxy variable and nothing a parent make hands down, but with PYTEST_ADDOPTS and PYTEST_PLUGINS
    set: its exit code, output, the stub's events but `sync`, and the stub's log. Every cost read,
    pytest and step must see that same lab project, run in the repository with make's environment,
    changed only by make's own variables, the opt-in for a live target and, for pytest, those two
    variables cleared; and no GCP tool may run."""
    stubs = tmp_path / "bin"
    stubs.mkdir()
    (stubs / "uv").write_text(FAKE_UV)
    (stubs / "uv").chmod(0o755)
    gcp_log = tmp_path / "gcp.log"
    for tool in GCP_TOOLS:
        (stubs / tool).write_text(
            f'#!/bin/sh\necho "{tool} $*" >> {shlex.quote(str(gcp_log))}\nexit 1\n'
        )
        (stubs / tool).chmod(0o755)
    log = tmp_path / "uv.log"
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith("LEDGER_LAB_")
        and "proxy" not in k.lower()
        and k not in ("GCP_PROJECT", "CLOUDSDK_AUTH_ACCESS_TOKEN", *PARENT_MAKE)
    }
    env |= {
        "PATH": f"{stubs}{os.pathsep}{env['PATH']}",
        "FAKE_LOG": str(log),
        "LEDGER_LAB_GCP_PROJECT": PROJECT,
        **PYTEST_FROM_ENVIRONMENT,
        **fake,
    }
    tool = shutil.which("make")
    assert tool is not None
    run = subprocess.run(  # noqa: S603
        [tool, "-s", "--no-print-directory", target],
        capture_output=True,
        text=True,
        cwd=REPO,
        env=env,
        timeout=120,
        check=False,
    )
    output = run.stdout + run.stderr
    assert not gcp_log.exists(), gcp_log.read_text() + output
    events = log.read_text().splitlines() if log.exists() else []
    assert "sync" in events, output
    assert PROJECT not in output
    calls = [e for e in events if e != "sync"]
    seen = Path(f"{log}.seen").read_text().splitlines() if calls else []
    assert seen == [PROJECT] * len(calls), list(zip(calls, seen, strict=False))
    records = Path(f"{log}.env").read_text().splitlines() if calls else []
    opt_in = {LIVE_GCP_OPT_IN: "1"} if target in live_targets() else {}
    for call, record in zip(calls, map(json.loads, records), strict=True):
        assert record["cwd"] == str(REPO), (call, record["cwd"])
        expected = env | opt_in | {"PWD": str(REPO)}
        if call == "pytest":
            expected = {k: v for k, v in expected.items() if k not in PYTEST_FROM_ENVIRONMENT}
        received = {k: v for k, v in record["env"].items() if k not in MAKES_OWN}
        assert differing(received, expected) == [], call
    return run.returncode, output, calls, log


def test_every_live_target_has_its_pytest_command_pinned() -> None:
    assert set(LIVE_PYTEST) == set(live_targets())


@pytest.mark.parametrize("target", live_targets())
def test_a_live_make_target_reads_the_cost_before_and_after_its_tests(
    tmp_path: Path, target: str
) -> None:
    """The $0.00 guardrail reads the cost around a GCP step: a live target runs the cost check,
    then its live tests with the opt-in, then the cost check again."""
    code, out, events, log = make_live(tmp_path, target)
    assert code == 0, out
    pytest_runs = Path(f"{log}.pytest").read_text().splitlines()
    assert Path(f"{log}.opt-in").read_text().splitlines() == ["1"]
    assert events == ["cost", "pytest", "cost"], out
    assert pytest_runs == [LIVE_PYTEST[target]]


@pytest.mark.parametrize("target", live_targets())
def test_a_failed_live_test_fails_its_make_target(tmp_path: Path, target: str) -> None:
    """A failing live proof never lets make succeed, and the cost is still read after it."""
    code, out, events, _ = make_live(tmp_path, target, FAKE_PYTEST_CODE="1")
    assert code != 0, out
    assert events == ["cost", "pytest", "cost"], out


@pytest.mark.parametrize("target", live_targets())
def test_a_failed_cost_read_before_stops_the_live_tests(tmp_path: Path, target: str) -> None:
    code, out, events, _ = make_live(tmp_path, target, FAKE_COST_CODES="1")
    assert code != 0, out
    assert events == ["cost"], out


@pytest.mark.parametrize("target", live_targets())
@pytest.mark.parametrize("pytest_code", ["0", "1"])
def test_a_failed_cost_read_after_fails_the_live_target(
    tmp_path: Path, target: str, pytest_code: str
) -> None:
    code, out, events, _ = make_live(
        tmp_path, target, FAKE_COST_CODES="0 1", FAKE_PYTEST_CODE=pytest_code
    )
    assert code != 0, out
    assert events == ["cost", "pytest", "cost"], out


# `make warehouse-parity`'s two GCP steps, the payments mart's contract test on BigQuery and the
# comparison with the local build, as the stub `uv` logs them, the DuckDB path at its default.
PARITY_STEPS = [
    "run python models/contracts/warehouse.py",
    "run python -m tests.models.bigquery_parity models/target/ledger_lab.duckdb",
]


def test_warehouse_parity_reads_the_cost_before_and_after_its_steps(tmp_path: Path) -> None:
    code, out, events, log = make_live(tmp_path, "warehouse-parity")
    assert code == 0, out
    assert events == ["cost", "step", "step", "cost"], out
    assert Path(f"{log}.steps").read_text().splitlines() == PARITY_STEPS


@pytest.mark.parametrize(
    ("codes", "steps"), [("1", ["step"]), ("0 1", ["step", "step"])], ids=["contract", "comparison"]
)
def test_a_failed_warehouse_parity_step_fails_make_and_is_still_read_after(
    tmp_path: Path, codes: str, steps: list[str]
) -> None:
    """A failed contract test skips the comparison; either failure fails make after the read."""
    code, out, events, _ = make_live(tmp_path, "warehouse-parity", FAKE_STEP_CODES=codes)
    assert code != 0, out
    assert events == ["cost", *steps, "cost"], out


def test_a_failed_cost_read_before_stops_the_warehouse_parity_steps(tmp_path: Path) -> None:
    code, out, events, _ = make_live(tmp_path, "warehouse-parity", FAKE_COST_CODES="1")
    assert code != 0, out
    assert events == ["cost"], out


@pytest.mark.parametrize(
    ("step_codes", "steps"), [("", ["step", "step"]), ("1", ["step"])], ids=["passed", "failed"]
)
def test_a_failed_cost_read_after_fails_warehouse_parity(
    tmp_path: Path, step_codes: str, steps: list[str]
) -> None:
    code, out, events, _ = make_live(
        tmp_path, "warehouse-parity", FAKE_COST_CODES="0 1", FAKE_STEP_CODES=step_codes
    )
    assert code != 0, out
    assert events == ["cost", *steps, "cost"], out


@pytest.mark.parametrize(
    "path", ["x; exit 0; true", "a folder/the build #a.duckdb"], ids=["commands", "space-and-hash"]
)
def test_warehouse_parity_hands_the_comparison_its_duckdb_path_as_one_argument(
    tmp_path: Path, path: str
) -> None:
    """A path that would end the shell line, or comment out its rest, is one argument of the
    comparison, and the read after still runs."""
    code, out, events, log = make_live(tmp_path, "warehouse-parity", LEDGER_LAB_DUCKDB_PATH=path)
    assert code == 0, out
    assert events == ["cost", "step", "step", "cost"], out
    comparison = shlex.join(["run", "python", "-m", "tests.models.bigquery_parity", path])
    assert Path(f"{log}.steps").read_text().splitlines() == [PARITY_STEPS[0], comparison]
