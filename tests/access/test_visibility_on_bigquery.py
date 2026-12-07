"""The visibility matrix on BigQuery (`tests/access/visibility_on_bigquery.py`), offline, over a
stand-in for BigQuery: the engine proves the local cells, and a planted leak turns its cell red."""

import json
import re
import shlex
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from tests.access.test_visibility import (
    PERSONAS,
    Catalogues,
    LocalEngine,
    act_out,
    verdict,
)
from tests.access.visibility_on_bigquery import where
from tests.conftest import REPO
from tests.make_recipes import live_pytest_arguments

PROJECT = "the-lab"
Doc = dict[str, Any]


def recipe_pytest_arguments() -> list[str]:
    """The pytest arguments `make bigquery-visibility` runs, read from its recipe's pytest step."""
    return live_pytest_arguments("bigquery-visibility")


@pytest.fixture(scope="module")
def sample_tally(
    access: Doc,
    columns: Doc,
    aggregates: Doc,
    purposes: Doc,
    visibility: Doc,
    warehouse: Path,
    tmp_path_factory: pytest.TempPathFactory,
) -> dict[str, dict[str, int]]:
    """Each persona's cells the local engine proves over the samples' build, by kind."""
    local = LocalEngine(
        warehouse,
        Catalogues(access, columns, aggregates, purposes),
        tmp_path_factory.mktemp("local"),
    )
    try:
        failures, tally = verdict(act_out(local, visibility, PERSONAS))
    finally:
        local.close()
    assert failures == []
    return {p: dict(sorted(t.items())) for p, t in tally.items()}


def run_over_stub(
    tmp_path: Path, warehouse: Path, proven: dict[str, dict[str, int]], fault: str = ""
) -> tuple[int, str, dict[str, int]]:
    """`make bigquery-visibility`'s pytest run over the stand-in, with the fault planted; its exit
    status, its report and the reads the stand-in served, by kind."""
    bin_dir, config, gcloud_log = tmp_path / "bin", tmp_path / "gcloud-config", tmp_path / "ran"
    bin_dir.mkdir()
    config.mkdir()
    (bin_dir / "gcloud").write_text(
        f'#!/bin/sh\necho "$@" >> {shlex.quote(str(gcloud_log))}\nexit 1\n'
    )
    (bin_dir / "gcloud").chmod(0o755)
    served = tmp_path / "served.json"
    env = {
        "PATH": str(bin_dir),
        "CLOUDSDK_CONFIG": str(config),
        "LEDGER_LAB_GCP_PROJECT": PROJECT,
        "LEDGER_LAB_LIVE_GCP_TESTS": "1",
        "LEDGER_LAB_AGENT_ACCOUNT": "the-agent",
        "STUB_WAREHOUSE": str(warehouse),
        "STUB_PROVEN": json.dumps(proven),
        "STUB_FAULT": fault,
        "STUB_LOG": str(served),
    }
    run = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            *recipe_pytest_arguments(),
            "-p",
            "tests.access.bigquery_stub",
            "-p",
            "no:cacheprovider",
        ],
        capture_output=True,
        text=True,
        cwd=REPO,
        env=env,
        timeout=600,
        check=False,
    )
    report = run.stdout + run.stderr
    assert not gcloud_log.exists(), "the child ran gcloud"
    for word in (PROJECT, "the-agent", "stub-token", "iam.gserviceaccount.com"):
        assert word not in report, word
    return run.returncode, report, json.loads(served.read_text()) if served.exists() else {}


def test_the_bigquery_engine_proves_the_local_engines_cells_and_leaves_its_invented_ones(
    tmp_path: Path, warehouse: Path, sample_tally: dict[str, dict[str, int]]
) -> None:
    code, report, served = run_over_stub(tmp_path, warehouse, sample_tally)
    assert code == pytest.ExitCode.OK, report[-3000:]
    assert "1 passed" in report, report[-3000:]
    proven = sum(n for t in sample_tally.values() for k, n in t.items() if "invented" not in k)
    left = sum(n for t in sample_tally.values() for k, n in t.items() if "invented" in k)
    assert f"{proven} cells proven on BigQuery, {left} left to the local engine:" in report
    for persona in PERSONAS:
        assert f"  {persona}: " in report, persona
    # Each of the engine's ways of reading a large table was taken, and no read billed past the
    # stand-in's cap.
    assert served.get("over the cap") and served.get("distinct in parts"), served
    assert served.get("aggregate views") and served.get("metadata reads"), served


# Each fault, and the cells of the one persona it touches, which alone go red.
FAULTS = {
    "leak": ("accountant-chicago", {"payments uk-transport"}),
}


@pytest.mark.parametrize("fault", ["leak"])
def test_a_persona_seeing_a_cell_it_should_not_turns_exactly_that_cell_red(
    tmp_path: Path, warehouse: Path, sample_tally: dict[str, dict[str, int]], fault: str
) -> None:
    code, report, _ = run_over_stub(tmp_path, warehouse, sample_tally, fault)
    assert code == pytest.ExitCode.TESTS_FAILED, report[-3000:]
    (line,) = [line for line in report.splitlines() if "observations unlike the matrix: " in line]
    failures = line.split("observations unlike the matrix: ", 1)[1].split("; ")
    persona, places = FAULTS[fault]
    found = {re.sub(r": expected .*", "", f) for f in failures}
    assert found == {f"{persona} {p}" for p in places}, failures
    assert all(": expected " in f and ", observed " in f for f in failures), failures


def test_an_entity_filter_outside_its_shape_is_refused() -> None:
    from access.bigquery import PersonaQueryError

    with pytest.raises(PersonaQueryError):
        where({"chi'cago"})
