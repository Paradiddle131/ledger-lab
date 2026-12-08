"""MetricFlow's `mf` command line over a dbt build, run offline.

Each build gets its own project folder beside its manifest. Every run goes through
`semantics/offline/offline_mf.py`, which refuses network calls."""

import csv
import json
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

from tests.models.dbt_build import PROJECT, Build

NO_NETWORK = PROJECT.parent / "semantics" / "offline"
RUNNER = NO_NETWORK / "offline_mf.py"
MF = Path(sys.executable).with_name("mf")


def manifest(build: Build) -> dict[str, Any]:
    return json.loads((build.cwd / "target" / "semantic_manifest.json").read_text())


def project(build: Build) -> Path:
    folder = build.cwd / "metricflow"
    if not folder.exists():
        (folder / "target").mkdir(parents=True)
        for name in ("dbt_project.yml", "profiles.yml"):
            shutil.copy(PROJECT / name, folder / name)
        shutil.copy(build.cwd / "target" / "semantic_manifest.json", folder / "target")
    return folder


def mf_env(build: Build) -> dict[str, str]:
    """Offline folder on the import path, and a temporary cache so no cached update check
    hides a request."""
    folder = project(build)
    temporary = folder / "tmp"
    temporary.mkdir(exist_ok=True)
    return build.env | {
        "DBT_PROJECT_DIR": str(folder),
        "DBT_PROFILES_DIR": str(folder),
        "PYTHONPATH": str(NO_NETWORK),
        "TMPDIR": str(temporary),
    }


def mf(build: Build, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        # Isolated (-I): nothing in the runner's folder can shadow a MetricFlow module.
        [sys.executable, "-I", str(RUNNER), *args],
        env=mf_env(build),
        capture_output=True,
        text=True,
        check=False,
        cwd=build.cwd,
    )


def mf_query(
    build: Build, metrics: list[str], group_by: list[str] | None = None, where: str | None = None
) -> list[dict[str, str]]:
    """The CSV is removed before each run, since `mf` writes none for an empty result."""
    out = build.cwd / "metricflow" / "query.csv"
    args = ["query", "--metrics", ",".join(metrics), "--csv", str(out)]
    if group_by:
        args += ["--group-by", ",".join(group_by), "--order", ",".join(group_by)]
    if where:
        args += ["--where", where]
    out.unlink(missing_ok=True)
    result = mf(build, *args)
    assert result.returncode == 0, result.stdout + result.stderr
    if not out.exists():
        assert "Query returned an empty result set" in result.stdout + result.stderr, result.stdout
        return []
    with out.open(newline="") as rows:
        return list(csv.DictReader(rows))
