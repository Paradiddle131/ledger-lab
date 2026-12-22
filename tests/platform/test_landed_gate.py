"""`make landed`: the dry run, bucket copy and tests between two cost reads, over stubs."""

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from tests.conftest import LANDED_GATE
from tests.platform.test_cost_read_around_tests import OWN, PROJECT, environment

REPO = Path(__file__).resolve().parents[2]
GCLOUD = '#!/bin/sh\necho gcloud >> "$FAKE_LOG"\nexit "${FAKE_GCLOUD_CODE:-0}"\n'
FULL = ["cost", "dry-run", "gcloud", "pytest:own", "cost"]

CASES = {
    "own": (OWN, {}, 0, FULL),
    "a-failed-read-before": (OWN, {"FAKE_COST_CODES": "1"}, 1, ["cost"]),
    "a-failed-copy": (OWN, {"FAKE_GCLOUD_CODE": "1"}, 1, ["cost", "dry-run", "gcloud", "cost"]),
    "sql-bigquery-refuses": (OWN, {"FAKE_DRY_RUN_CODE": "1"}, 1, ["cost", "dry-run", "cost"]),
    "failed-tests": (OWN, {"FAKE_PYTEST_CODE": "1"}, 1, FULL),
    "a-failed-read-after": (OWN, {"FAKE_COST_CODES": "0 1"}, 1, FULL),
    "a-landing-given": (OWN | {"LEDGER_LAB_LANDING": "/a-landing"}, {}, 0, ["pytest:own"]),
    "elsewhere": ({}, {}, 1, []),
}


@pytest.mark.parametrize(("lab", "fake", "failed", "events"), CASES.values(), ids=CASES.keys())
def test_make_landed_calls_gcp_and_tests_only_between_two_cost_reads(
    tmp_path: Path, lab: dict[str, str], fake: dict[str, str], failed: int, events: list[str]
) -> None:
    env = environment(tmp_path, lab, **fake)
    gcloud = tmp_path / "bin" / "gcloud"
    gcloud.write_text(GCLOUD)
    gcloud.chmod(0o755)
    make = shutil.which("make")
    assert make is not None
    result = subprocess.run(  # noqa: S603
        [make, "--no-print-directory", "landed"],
        capture_output=True,
        text=True,
        check=False,
        cwd=REPO,
        env=env,
        timeout=120,
    )
    assert PROJECT not in result.stdout + result.stderr
    assert bool(result.returncode) == bool(failed), result.stdout + result.stderr
    log = Path(env["FAKE_LOG"])
    seen = [e for e in log.read_text().splitlines() if e not in ("sync", "decider")]
    assert seen == events, result.stdout + result.stderr
    if "pytest:own" in events:
        args = (tmp_path / "uv.log.args").read_text()
        assert args == "run pytest -n auto -m landed and not pages"


def test_in_the_gate_a_landed_test_that_skips_fails(tmp_path: Path) -> None:
    env = {k: v for k, v in os.environ.items() if not k.startswith("LEDGER_LAB_")}
    env |= {"LEDGER_LAB_LANDING": str(tmp_path), LANDED_GATE: "1"}
    result = subprocess.run(  # noqa: S603
        [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "-m", "landed"]
        + ["tests/ingest/test_ecb_rates.py"],
        capture_output=True,
        text=True,
        check=False,
        cwd=REPO,
        env=env,
        timeout=300,
    )
    assert result.returncode == 1, result.stdout + result.stderr
    assert "skipped in the landed gate" in result.stdout
