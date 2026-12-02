"""A test whose marker calls GCP (`bucket`, `warehouse`, `fences`, `bigquery_persona`) runs only
with `LEDGER_LAB_LIVE_GCP_TESTS=1`: a child pytest given a widened `-m` and a project, with no
opt-in, reports each such test skipped by the opt-in, and runs no `gcloud`, `bq` or `gsutil`."""

import shlex
import subprocess
import sys
from pathlib import Path

import pytest

from tests.conftest import LIVE_GCP_MARKERS, LIVE_GCP_OPT_IN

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


@pytest.mark.parametrize(
    ("target", "tests"),
    [
        ("ingest-live", 'uv run pytest -m "warehouse or bucket" tests/ingest'),
        (
            "fences-live",
            "uv run pytest -m fences -rA "
            "tests/platform/test_cost_check.py::test_the_applied_fences_match_their_definitions",
        ),
    ],
)
def test_a_live_make_target_reads_the_cost_before_and_after_its_tests(
    target: str, tests: str
) -> None:
    """The $0.00 guardrail reads the cost around a GCP step: the recipe runs the cost check, then
    the live tests, then the cost check again, and a failed read stops it."""
    lines = (REPO / "Makefile").read_text().splitlines()
    start = lines.index(f"{target}: sync")
    recipe = " ".join(line for line in lines[start + 1 : start + 5] if line.startswith("\t"))
    check = "python -E platform/cost_check.py || exit 1"
    assert recipe.count(check) == 2, recipe
    first = recipe.index(check)
    assert first < recipe.index(tests) < recipe.index(check, first + 1), recipe
