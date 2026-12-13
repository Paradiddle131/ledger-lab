"""Live GCP targets read the cost around their tests, over a stub `uv` that makes no GCP call."""

import json
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from tests.conftest import LIVE_GCP_MARKERS, LIVE_GCP_OPT_IN
from tests.make_recipes import dry_run, make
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
HEADS = "tests/agent/test_anchor.py::test_an_anchor_in_the_labs_bucket_cannot_be_replaced"
CATALOG = "tests/semantics/test_catalog.py::test_the_published_glossary_reads_back_as_the_context"
LIVE = {
    "bucket": BUCKET,
    "warehouse": WAREHOUSE,
    "fences": FENCES,
    "bigquery_persona": PERSONA,
    "heads": HEADS,
    "catalog": CATALOG,
}


def run_child(tmp_path: Path, marker: str, opt_in: str | None) -> tuple[str, bool]:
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


def selects_a_live_marker(target: str) -> bool:
    words = shlex.split(dry_run(target))
    selected = [words[i + 1] for i, w in enumerate(words[:-1]) if w == "-m"]
    selected += [w.removeprefix("-m") for w in words if w.startswith("-m") and w != "-m"]
    return any(
        set(expr.replace("(", " ").replace(")", " ").split()) & set(MARKERS) for expr in selected
    )


def test_the_live_targets_are_the_targets_that_select_a_live_marker() -> None:
    (phony,) = [
        line
        for line in make("-pRrq", check=False).stdout.splitlines()
        if line.startswith(".PHONY:")
    ]
    live = {target for target in phony.split()[1:] if selects_a_live_marker(target)}
    assert live == set(LIVE_PYTEST)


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
        "tests/access/test_visibility.py::test_every_persona_sees_its_matrix "
        "tests/access/test_visibility.py::test_only_the_granted_personas_read_the_loaded_audit_log "
        "tests/access/test_visibility.py"
        "::test_the_auditor_lists_last_weeks_declines_and_an_accountant_is_refused"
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
    "heads-live": "run pytest -m heads -rA tests/agent/test_anchor.py",
    "catalog-publish": "run pytest -m catalog -rA tests/semantics/test_catalog.py",
    "fences-live": (
        "run pytest -m fences -rA --runxfail "
        "tests/platform/test_cost_check.py::test_the_applied_fences_match_their_definitions"
    ),
}

# The stub `uv` stands in for every uv call, so no recipe reaches GCP.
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

# Pytest options that would leave the live tests unrun; cleared.
PYTEST_FROM_ENVIRONMENT = {
    "PYTEST_ADDOPTS": "--collect-only",
    "PYTEST_PLUGINS": "an_invented_plugin",
}
MAKES_OWN = ("MAKEFLAGS", "MFLAGS", "MAKELEVEL")
# Failing stubs of the GCP tools, first on PATH.
GCP_TOOLS = ("gcloud", "bq", "gsutil", "curl")


PROJECT = "example-lab-project"


def differing(seen: dict[str, str], expected: dict[str, str]) -> list[str]:
    return sorted(k for k in set(seen) | set(expected) if seen.get(k) != expected.get(k))


def make_live(tmp_path: Path, target: str, **fake: str) -> tuple[int, str, list[str], Path]:
    """Run `make -s <target>` over the stub `uv`."""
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
    opt_in = {LIVE_GCP_OPT_IN: "1"} if target in LIVE_PYTEST else {}
    for call, record in zip(calls, map(json.loads, records), strict=True):
        assert record["cwd"] == str(REPO), (call, record["cwd"])
        expected = env | opt_in | {"PWD": str(REPO)}
        if call == "pytest":
            expected = {k: v for k, v in expected.items() if k not in PYTEST_FROM_ENVIRONMENT}
        received = {k: v for k, v in record["env"].items() if k not in MAKES_OWN}
        assert differing(received, expected) == [], call
    return run.returncode, output, calls, log


@pytest.mark.parametrize("target", sorted(LIVE_PYTEST))
def test_a_live_make_target_reads_the_cost_before_and_after_its_tests(
    tmp_path: Path, target: str
) -> None:
    code, out, events, log = make_live(tmp_path, target)
    assert code == 0, out
    pytest_runs = Path(f"{log}.pytest").read_text().splitlines()
    assert Path(f"{log}.opt-in").read_text().splitlines() == ["1"]
    assert events == ["cost", "pytest", "cost"], out
    assert pytest_runs == [LIVE_PYTEST[target]]


@pytest.mark.parametrize("target", sorted(LIVE_PYTEST))
def test_a_failed_live_test_fails_its_make_target(tmp_path: Path, target: str) -> None:
    code, out, events, _ = make_live(tmp_path, target, FAKE_PYTEST_CODE="1")
    assert code != 0, out
    assert events == ["cost", "pytest", "cost"], out


@pytest.mark.parametrize("target", sorted(LIVE_PYTEST))
def test_a_failed_cost_read_before_stops_the_live_tests(tmp_path: Path, target: str) -> None:
    code, out, events, _ = make_live(tmp_path, target, FAKE_COST_CODES="1")
    assert code != 0, out
    assert events == ["cost"], out


@pytest.mark.parametrize("target", sorted(LIVE_PYTEST))
@pytest.mark.parametrize("pytest_code", ["0", "1"])
def test_a_failed_cost_read_after_fails_the_live_target(
    tmp_path: Path, target: str, pytest_code: str
) -> None:
    code, out, events, _ = make_live(
        tmp_path, target, FAKE_COST_CODES="0 1", FAKE_PYTEST_CODE=pytest_code
    )
    assert code != 0, out
    assert events == ["cost", "pytest", "cost"], out


PARITY_STEPS = [
    "run python models/contracts/warehouse.py",
    "run python -m tests.models.bigquery_parity models/target/ledger_lab.duckdb",
    "run python -m tests.models.bigquery_placement",
]


def test_warehouse_parity_reads_the_cost_before_and_after_its_steps(tmp_path: Path) -> None:
    code, out, events, log = make_live(tmp_path, "warehouse-parity")
    assert code == 0, out
    assert events == ["cost", "step", "step", "step", "cost"], out
    assert Path(f"{log}.steps").read_text().splitlines() == PARITY_STEPS


@pytest.mark.parametrize(
    ("codes", "steps"),
    [("1", ["step"]), ("0 1", ["step", "step"]), ("0 0 1", ["step", "step", "step"])],
    ids=["contract", "comparison", "placement"],
)
def test_a_failed_warehouse_parity_step_fails_make_and_is_still_read_after(
    tmp_path: Path, codes: str, steps: list[str]
) -> None:
    code, out, events, _ = make_live(tmp_path, "warehouse-parity", FAKE_STEP_CODES=codes)
    assert code != 0, out
    assert events == ["cost", *steps, "cost"], out


def test_a_failed_cost_read_before_stops_the_warehouse_parity_steps(tmp_path: Path) -> None:
    code, out, events, _ = make_live(tmp_path, "warehouse-parity", FAKE_COST_CODES="1")
    assert code != 0, out
    assert events == ["cost"], out


@pytest.mark.parametrize(
    ("step_codes", "steps"),
    [("", ["step", "step", "step"]), ("1", ["step"])],
    ids=["passed", "failed"],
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
    code, out, events, log = make_live(tmp_path, "warehouse-parity", LEDGER_LAB_DUCKDB_PATH=path)
    assert code == 0, out
    assert events == ["cost", "step", "step", "step", "cost"], out
    comparison = shlex.join(["run", "python", "-m", "tests.models.bigquery_parity", path])
    steps = Path(f"{log}.steps").read_text().splitlines()
    assert steps == [PARITY_STEPS[0], comparison, PARITY_STEPS[2]]
