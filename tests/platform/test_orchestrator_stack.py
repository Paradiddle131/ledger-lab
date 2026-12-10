"""The stack's Airflow (`make stack-up PROFILE=orchestrator`, `make stack-test`): the Chicago DAG
run end to end on a planted copy of the repo whose Chicago sources a server in the container serves.
"""

import hashlib
import json
import os
import shutil
import socket
import subprocess
import uuid
from pathlib import Path

import duckdb
import pytest
import yaml

from ingest.chicago import contracts, payments
from ingest.entities import REGISTER
from ingest.gleif.legal_entities import CATEGORY, LEGAL_FORM, LEGAL_NAME
from ingest.individuals import KEY_VARIABLE
from tests.ingest.test_chicago_set import ORG, PAID, served

ROOT = Path(__file__).resolve().parents[2]
GIT = shutil.which("git") or "git"
AWARDED = {"approval_date": "2024-11-04T00:00:00.000", "award_amount": "45111.74"}
TASKS = ("fetch_register", "fetch", "quality", "build", "reconcile")


def docker(*args: str) -> subprocess.CompletedProcess[str]:
    if "COMPOSE_PROJECT_NAME" not in os.environ:
        pytest.fail("run the stack tests through `make stack-test`")
    found = shutil.which("docker")
    assert found is not None, "the stack tests need the Docker CLI"
    return subprocess.run(
        [found, "compose", *args], capture_output=True, text=True, check=False, env=os.environ
    )


def plant(tmp_path: Path, port: int) -> dict[str, bytes]:
    """The tracked files, the Chicago sources pinned to the served files, a landed register."""
    repo = tmp_path / "repo"
    listed = subprocess.run(
        [GIT, "ls-files", "-z"], cwd=ROOT, capture_output=True, check=True
    ).stdout
    for name in filter(None, listed.decode().split("\0")):
        if (ROOT / name).is_file():
            (repo / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(ROOT / name, repo / name)
    files = {
        "payments.csv": served(payments.COLUMNS, PAID),
        "contracts.csv": served(contracts.COLUMNS, ORG | AWARDED),
    }
    sources_path = repo / "ingest/sources.yaml"
    sources = yaml.safe_load(sources_path.read_text())
    for name, file in (
        ("chicago-payments", "payments.csv"),
        ("chicago-contracts", "contracts.csv"),
    ):
        entry = sources["sources"][name]
        entry["query"]["url"] = f"http://127.0.0.1:{port}/{file}"
        entry["sha256"] = hashlib.sha256(files[file]).hexdigest()
    sources_path.write_text(yaml.safe_dump(sources, sort_keys=False))
    for name in ("chicago-payments", "chicago-contracts"):  # the counts pinned to the real files go
        suite_path = repo / f"ingest/quality/{name}.json"
        suite = json.loads(suite_path.read_text())
        suite["expectations"] = [
            e for e in suite["expectations"] if "$PARAMETER" not in json.dumps(e)
        ]
        suite_path.write_text(json.dumps(suite))
    (tmp_path / "served").mkdir()
    for file, data in files.items():
        (tmp_path / "served" / file).write_bytes(data)
    (tmp_path / "landing").mkdir()
    duckdb.connect().execute(
        f"COPY (SELECT 'EXAMPLE HOLDINGS LIMITED' AS \"{LEGAL_NAME}\", 'GENERAL' AS \"{CATEGORY}\","
        f" 'H0PO' AS \"{LEGAL_FORM}\") TO '{tmp_path / 'landing' / REGISTER}' (FORMAT parquet)"
    )
    return files


@pytest.mark.stack
def test_the_chicago_dag_runs_every_task_and_a_changed_file_fails_its_fetch(tmp_path: Path) -> None:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    if not docker("ps", "-q", "orchestrator").stdout.strip():
        pytest.skip('Airflow is not up: make stack-test PROFILE="erp tracing orchestrator"')
    files = plant(tmp_path, port)
    home = f"/opt/airflow/lab/test-{uuid.uuid4().hex}"
    assert docker("cp", str(tmp_path), f"orchestrator:{home}").returncode == 0
    assert (
        docker("exec", "-T", "-u", "0", "orchestrator", "chown", "-R", "airflow", home).returncode
        == 0
    )
    run = [
        "exec",
        "-T",
        "-e",
        f"LEDGER_LAB_REPO={home}/repo",
        "-e",
        f"LEDGER_LAB_LANDING={home}/landing",
        "-e",
        f"LEDGER_LAB_DUCKDB_PATH={home}/ledger_lab.duckdb",
        "-e",
        f"{KEY_VARIABLE}={'k' * 32}",
        "-e",
        "NO_PROXY=127.0.0.1",
        "-e",
        "no_proxy=127.0.0.1",
        "orchestrator",
    ]
    server = [
        "exec",
        "-d",
        "orchestrator",
        "python",
        "-m",
        "http.server",
        str(port),
        "--bind",
        "127.0.0.1",
        "--directory",
        f"{home}/served",
    ]
    assert docker(*server).returncode == 0
    try:
        done = docker(*run, "airflow", "dags", "test", "chicago_payments")
        log = done.stdout + done.stderr
        assert done.returncode == 0, log[-4000:]
        for task in TASKS:
            assert f"end task task_id={task} " in log, task
        landed = docker(*run, "ls", f"{home}/landing").stdout.split()
        assert {"chicago-payments", "chicago-contracts"} <= set(landed), landed

        (tmp_path / "served" / "payments.csv").write_bytes(
            files["payments.csv"] + b'"PV1","1.00","","","",""\n'
        )
        assert (
            docker(
                "cp", str(tmp_path / "served" / "payments.csv"), f"orchestrator:{home}/served/"
            ).returncode
            == 0
        )
        refused = docker(*run, "airflow", "tasks", "test", "chicago_payments", "fetch")
        said = refused.stdout + refused.stderr  # `tasks test` exits 0 on a failed task
        assert "does not match the recorded" in said and "new_state=failed" in said, said[-4000:]
    finally:
        docker(
            "exec",
            "-T",
            "-u",
            "0",
            "orchestrator",
            "sh",
            "-c",
            f"pkill -f 'http.server {port}'; rm -rf {home}",
        )
