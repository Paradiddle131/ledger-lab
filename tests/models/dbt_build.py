"""Builds the dbt project on the local engine, over the committed samples or the real landing.

The lab project variable is removed, so the build never reaches BigQuery.
"""

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import duckdb

from semantics.versions import again_after_clock_step

PROJECT = Path(__file__).resolve().parents[2] / "models"
DBT = Path(sys.executable).with_name("dbt")
SAMPLE = Path(__file__).with_name("vendor_sample.yaml")
SEEDS = PROJECT / "seeds" / "intermediate" / "vendors"
# A hashed vendor among the seeds: it must never match.
HASHED = "person:" + "0" * 64
KEPT_OUTPUT = "stdout.txt"


@dataclass(frozen=True)
class Build:
    stdout: str
    database: Path
    results: dict[str, str]
    env: dict[str, str]
    cwd: Path


SECOND_RUN = (
    "[dbt was run a second time: its first run failed while the wall clock stepped back;"
    " the output below is the second run's]\n"
)


def run_dbt(command: list[str], env: dict[str, str], cwd: Path) -> subprocess.CompletedProcess[str]:
    """Runs a dbt command again if it fails while the wall clock steps back."""

    def run() -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            command, capture_output=True, text=True, check=False, env=env, cwd=cwd
        )

    result, second = again_after_clock_step(run, lambda done: done.returncode != 0)
    if second and result.returncode != 0:
        result.stdout = SECOND_RUN + result.stdout
    return result


def dbt(env: dict[str, str], cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    project = ["--project-dir", str(PROJECT), "--profiles-dir", str(PROJECT)]
    return run_dbt([str(DBT), *args, *project, "--target", "local"], env, cwd)


def built(
    tmp_path: Path, source_rows: str, landing: Path | None = None, *select: str, **more: str
) -> Build:
    assert DBT.is_file(), "dbt is missing: run `uv sync`"
    env = environment(tmp_path)
    if landing is not None:
        env["LEDGER_LAB_LANDING"] = str(landing)
    variables = json.dumps({"source_rows": source_rows, **more})
    result = dbt(env, tmp_path, "build", "--vars", variables, *select)
    assert result.returncode == 0, result.stdout + result.stderr
    return finished(tmp_path, env, result.stdout)


def environment(folder: Path) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k != "LEDGER_LAB_GCP_PROJECT"}
    return env | {
        "LEDGER_LAB_DUCKDB_PATH": str(folder / "ledger_lab.duckdb"),
        "DBT_TARGET_PATH": str(folder / "target"),
        "DBT_LOG_PATH": str(folder / "logs"),
        "DBT_SEND_ANONYMOUS_USAGE_STATS": "false",
    }


def finished(folder: Path, env: dict[str, str], stdout: str) -> Build:
    run = json.loads((folder / "target" / "run_results.json").read_text())
    results = {
        r["unique_id"].split(".")[3 if r["unique_id"].startswith("unit_test.") else 2]: r["status"]
        for r in run["results"]
    }
    later = env | {"DBT_TARGET_PATH": str(folder / "later")}
    return Build(stdout, folder / "ledger_lab.duckdb", results, later, folder)


def keep(folder: Path) -> None:
    # The sample build `pytest --sample-build` copies.
    folder.mkdir(parents=True)
    (folder / KEPT_OUTPUT).write_text(built(folder, "sample").stdout)


def copied(kept: Path, folder: Path) -> Build:
    shutil.copytree(kept, folder, dirs_exist_ok=True)
    return finished(folder, environment(folder), (folder / KEPT_OUTPUT).read_text())


def query(build: Build, sql: str, *params: object) -> list[tuple[Any, ...]]:
    with duckdb.connect(str(build.database), read_only=True) as db:
        return db.execute(sql, list(params)).fetchall()


LANDED_FILE = re.compile(r"read_parquet\('([^']+)'\)")
SAMPLED_SOURCES = {
    "chicago-contracts": "models/seeds/staging/chicago/chicago_contracts_sample.csv",
    "chicago-payments": "models/seeds/staging/chicago/chicago_payments_sample.csv",
}


def git_out(*args: str) -> str:
    git = shutil.which("git") or "git"
    done = subprocess.run(
        [git, *args], cwd=PROJECT.parent, capture_output=True, text=True, check=True
    )
    return done.stdout.strip()


def record_time(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def landed_files(
    warehouse: Path, target: Path, run: dict[str, Any]
) -> dict[str, tuple[Path, datetime]]:
    """The files `run` read, refused unless it made every model `warehouse` holds."""
    manifest = json.loads((target / "manifest.json").read_text())
    if manifest["metadata"]["invocation_id"] != run["metadata"]["invocation_id"]:
        raise ValueError(f"another dbt command ran after the build in {target}: build again")
    made = {r["unique_id"] for r in run["results"] if r["status"] == "success"}
    nodes = manifest["nodes"].items()
    left = {n["name"] for k, n in nodes if n["resource_type"] == "model" and k not in made}
    with duckdb.connect(str(warehouse), read_only=True) as db:
        held = {name for (name,) in db.execute("show tables").fetchall()}
    if older := held & left:
        raise ValueError(f"the last build left out {min(older)}: build every model again")
    read = {p for _, n in nodes for p in LANDED_FILE.findall(n.get("compiled_code") or "")}
    started = datetime.fromisoformat(run["metadata"]["invocation_started_at"])
    found = {}
    for path in (PROJECT.parent / p for p in sorted(read)):
        landed = datetime.fromtimestamp(path.stat().st_mtime, UTC)
        # A file moved into place keeps its older modification time.
        if datetime.fromtimestamp(path.stat().st_ctime, UTC) > started:
            raise ValueError(f"{path.name} landed after the build that would name it: build again")
        found[path.name] = (path, landed)
    return found


def build_data(cwd: Path, warehouse: Path | None = None) -> dict[str, Any]:
    """Audit data for a build in `cwd`, which names HEAD whatever the working tree holds."""
    target = cwd / "target"
    run = json.loads((target / "run_results.json").read_text())
    if (which := run["args"]["which"]) not in ("build", "run"):
        raise ValueError(f"dbt ran {which} after the build in {target}: build again")
    metadata, rows = run["metadata"], run["args"].get("vars", {}).get("source_rows", "landed")
    head = git_out("rev-parse", "HEAD")
    if rows == "sample":
        committed = datetime.fromtimestamp(int(git_out("log", "-1", "--format=%ct")), UTC)
        files = {n: (PROJECT.parent / path, committed) for n, path in SAMPLED_SOURCES.items()}
    else:
        files = landed_files(warehouse or cwd / "ledger_lab.duckdb", target, run)
    return {
        "build": {
            "id": metadata["invocation_id"],
            "at": record_time(datetime.fromisoformat(metadata["generated_at"])),
            "commit": head,
            "target": "local",
            "vars": {"source_rows": rows},
        },
        "sources": [
            {
                "name": name,
                "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                "landed_at": record_time(landed),
            }
            for name, (path, landed) in files.items()
        ],
    }


def results_beside(warehouse: Path) -> Path:
    for folder in (warehouse.parent, warehouse.parent.parent):
        if (folder / "target" / "run_results.json").is_file():
            return folder
    raise SystemExit(f"no dbt results by {warehouse}: build it first")


def data_beside(warehouse: Path) -> dict[str, Any]:
    try:
        return build_data(results_beside(warehouse), warehouse)
    except (ValueError, FileNotFoundError) as why:
        raise SystemExit(str(why)) from None


if __name__ == "__main__":
    keep(Path(sys.argv[1]).resolve())
