"""The stack's Langfuse (`make stack-up PROFILE=tracing`, `make stack-test`): an ask's trace and an
eval run's golden score, read back over its API."""

import json
import os
import shutil
import subprocess
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import duckdb
import httpx
import pytest

from agent import tracing
from agent.ask import Audit, ask
from agent.audit import FileLog, read_log
from agent.evals import runs
from tests.stack import compose

QUESTION = (
    "Counting every row, dated or not, what share of the City of Chicago's served payment rows"
    " repeat another served row?"
)
PLANTED = "Jordan Example-Person"
GOLDEN_CASE = "duplicate-rows-as-the-uk-accountant"
DIGEST = "attributes.ledger_lab.audit.digest"


def read(url: str, path: str, query: dict[str, Any]) -> Any:
    auth = (os.environ[tracing.PUBLIC_KEY], os.environ[tracing.SECRET_KEY])
    params = {"query": json.dumps(query)} if path.endswith("metrics") else query
    done = httpx.get(f"{url}{path}", params=params, auth=auth, timeout=30)
    done.raise_for_status()
    return done.json()["data"]


def until(found: Callable[[], Any]) -> Any:
    """Langfuse writes events a moment after it accepts them."""
    for _ in range(60):
        if value := found():
            return value
        time.sleep(1)
    pytest.fail("Langfuse held nothing after a minute")


@pytest.mark.stack
def test_an_ask_and_an_eval_runs_golden_score_reach_langfuse_with_no_question_or_value(
    monkeypatch: pytest.MonkeyPatch,
    as_persona: Callable[[str], duckdb.DuckDBPyConnection],
    audit: Audit,
    warehouse: Path,
    tmp_path: Path,
) -> None:
    url = f"http://{compose('port', 'tracing', '3000')}"
    monkeypatch.setenv(tracing.URL, url)
    ask("accountant-chicago", f"{QUESTION} I am {PLANTED}.", as_persona=as_persona, audit=audit)
    answer = ask("accountant-chicago", QUESTION, as_persona=as_persona, audit=audit)
    # The run keeps nothing in the eval bucket: its environment names no lab project.
    env = {k: v for k, v in os.environ.items() if k != "LEDGER_LAB_GCP_PROJECT"}
    _, text, _ = runs.run_evals(tmp_path, warehouse, env, GOLDEN_CASE, suite=runs.GOLDEN)
    tracing.flush()
    trace = text.rpartition("golden score traced in trace ")[2].split()[0]

    assert isinstance(audit.log, FileLog)
    digests = {r["digest"] for r in read_log(audit.log.path.read_bytes())}

    def traced() -> list[dict[str, Any]] | None:
        found = read(url, "/api/public/v2/observations", {"fields": "core,metadata,io"})
        mine = [o for o in found if o["metadata"].get(DIGEST) in digests]
        return mine if len(mine) == len(digests) == 2 else None

    turns = until(traced)
    shown = json.dumps(turns)
    for value in (PLANTED, QUESTION, answer.text, *map(str, answer.citations[0].rows[0])):
        assert value not in shown
    scores = {
        "view": "scores-numeric",
        "metrics": [{"measure": "value", "aggregation": "max"}],
        "dimensions": [{"field": "name"}],
        "filters": [{"column": "traceId", "operator": "=", "value": trace, "type": "string"}],
        "fromTimestamp": "2026-01-01T00:00:00Z",
        "toTimestamp": "2100-01-01T00:00:00Z",
    }
    assert until(lambda: read(url, "/api/public/v2/metrics", scores)) == [
        {"name": tracing.GOLDEN, "max_value": 1}
    ]


@pytest.mark.stack
@pytest.mark.parametrize(
    ("database", "admitted"), [("tracing", True), ("erp", False), ("postgres", False)]
)
def test_the_tracing_role_logs_in_to_its_own_database_alone(database: str, admitted: bool) -> None:
    login = (
        'PGPASSWORD="$LEDGER_LAB_TRACING_DB_PASSWORD" psql -h db -U tracing -d "$0" -Atc "select 1"'
    )
    docker = shutil.which("docker")
    assert docker is not None
    done = subprocess.run(  # noqa: S603 (fixed arguments)
        [docker, "compose", "exec", "-T", "db", "sh", "-c", login, database],
        capture_output=True,
        text=True,
        check=False,
    )
    assert (done.returncode == 0) is admitted, done.stderr
