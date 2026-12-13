"""Loading eval runs into `audit_log` (`agent/audit_load.py`), on a scripted run."""

import json
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

from agent import audit_load
from agent.audit import ChainBroken
from agent.evals import runs
from tests.agent.test_eval_runs import GOLDEN_CASE

ENV = {"LEDGER_LAB_GCP_PROJECT": "example-lab", "LEDGER_LAB_BQ_LOCATION": "us-central1"}


class Tables:
    """`audit_log` in memory, keyed as BigQuery's tables are."""

    def __init__(self) -> None:
        self.rows: dict[str, list[dict[str, Any]]] = {}

    def held(self, table: str, run_ids: Sequence[str]) -> set[tuple[Any, ...]]:
        keys = audit_load.KEYS[table]
        found = self.rows.get(table, [])
        return {tuple(r[k] for k in keys) for r in found if r["run"] in run_ids}

    def append(self, table: str, rows: Sequence[dict[str, Any]]) -> None:
        self.rows.setdefault(table, []).extend(rows)


@pytest.fixture(scope="module")
def run(warehouse: Path, tmp_path_factory: pytest.TempPathFactory) -> Path:
    root = tmp_path_factory.mktemp("runs")
    found, _, _ = runs.run_evals(root, warehouse, {}, GOLDEN_CASE, repeats=2)
    return found.path


def kept_values(folder: Path) -> list[str]:
    values = []
    for kept in folder.rglob("kept/*.json"):
        for _, value in json.loads(kept.read_text()).values():
            values.append(json.dumps(value) if not isinstance(value, str) else value)
    return values


def test_a_run_loads_one_row_per_record_and_verdict_and_no_kept_value(run: Path) -> None:
    tables = Tables()
    added = audit_load.load([run], tables)
    assert added[audit_load.RECORDS] == runs.verified_logs(run / "audit") > 1
    verdicts = (run / "verdicts.jsonl").read_text().splitlines()
    assert added[audit_load.SCORES] == len(verdicts) == 2
    values = kept_values(run)
    assert values
    text = json.dumps(tables.rows)
    assert [v for v in values if v in text] == []


def test_loading_a_run_twice_adds_no_row(run: Path) -> None:
    tables = Tables()
    audit_load.load([run], tables)
    assert audit_load.load([run], tables) == {audit_load.RECORDS: 0, audit_load.SCORES: 0}


def test_a_broken_chain_loads_nothing(run: Path, tmp_path: Path) -> None:
    copy = tmp_path / run.name
    copy.mkdir()
    log = next((run / "audit").rglob("log.jsonl"))
    target = copy / "audit" / log.relative_to(run / "audit")
    target.parent.mkdir(parents=True)
    target.write_text(log.read_text().replace('"seq":0', '"seq":5', 1))
    tables = Tables()
    with pytest.raises(ChainBroken):
        audit_load.load([copy], tables)
    assert tables.rows == {}


def test_bigquery_loads_by_batch_job_never_by_streaming_insert(run: Path) -> None:
    sent: list[list[str]] = []

    def bq(command: Sequence[str]) -> str:
        sent.append(list(command))
        return "[]"

    added = audit_load.load([run], audit_load.BigQuery(ENV, bq))
    loads = [c for c in sent if "load" in c]
    assert {c[-3].rsplit(".", 1)[-1] for c in loads} == set(added)
    assert all("--source_format=NEWLINE_DELIMITED_JSON" in c for c in loads)
    assert not [c for c in sent if "insert" in c]
