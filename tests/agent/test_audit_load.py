"""Loading eval runs into `audit_log` (`agent/audit_load.py`), on a scripted run."""

import json
import shutil
from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import Any

import duckdb
import pytest
import sqlglot

from agent import anchor, audit_load
from agent.audit import GENESIS, ChainBroken, canonical, read_log, record_digest
from agent.evals import runs
from ingest.load import LoadError
from tests.agent.test_eval_runs import GOLDEN_CASE

ENV = {"LEDGER_LAB_GCP_PROJECT": "example-lab", "LEDGER_LAB_BQ_LOCATION": "us-central1"}


class Tables:
    def __init__(self) -> None:
        self.rows: dict[str, list[dict[str, Any]]] = {}

    def held(self, table: str, run_ids: Sequence[str]) -> set[tuple[Any, ...]]:
        keys = audit_load.KEYS[table]
        found = self.rows.get(table, [])
        return {tuple(r[k] for k in keys) for r in found if r["run"] in run_ids}

    def append(self, table: str, rows: Sequence[dict[str, Any]]) -> None:
        self.rows.setdefault(table, []).extend(rows)


@pytest.fixture(scope="module")
def made(warehouse: Path, tmp_path_factory: pytest.TempPathFactory) -> Path:
    root = tmp_path_factory.mktemp("runs")
    found, _, _ = runs.run_evals(root, warehouse, {}, GOLDEN_CASE, repeats=2)
    return found.path


@pytest.fixture
def run(made: Path, tmp_path: Path) -> Path:
    return Path(shutil.copytree(made, tmp_path / made.name))


def leaves(value: Any) -> Iterator[str]:
    if isinstance(value, str):
        try:
            decoded = json.loads(value)
        except ValueError:
            yield value
            return
        if isinstance(decoded, dict | list):
            yield from leaves(decoded)
        else:
            yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from leaves(item)
    elif isinstance(value, list):
        for item in value:
            yield from leaves(item)
    elif value is not None:
        yield str(value)


def leaked(folder: Path, rows: Any) -> list[str]:
    """Kept values found as a row cell or a leaf of one; short ones occur anywhere."""
    kept = {
        leaf
        for path in folder.rglob("kept/*.json")
        for _, value in json.loads(path.read_text()).values()
        # A result's column names are its metric's, named in clear.
        for leaf in leaves(value["rows"] if isinstance(value, dict) and "rows" in value else value)
        if len(leaf) > 3
    }
    assert kept
    return sorted(kept & set(leaves(rows)))


def test_a_run_loads_one_row_per_record_and_verdict_and_no_kept_value(run: Path) -> None:
    tables = Tables()
    added = audit_load.load([run], tables)
    assert added[audit_load.RECORDS] == runs.verified_logs(run / "audit") == 2
    verdicts = (run / "verdicts.jsonl").read_text().splitlines()
    assert added[audit_load.SCORES] == len(verdicts) == 2
    assert leaked(run, tables.rows) == []


def test_a_kept_result_planted_in_a_row_is_found(run: Path) -> None:
    tables = Tables()
    audit_load.load([run], tables)
    kept = json.loads(next(run.rglob("kept/0.json")).read_text())
    _, result = kept["runs/0/result"]
    tables.rows[audit_load.RECORDS][0]["reason"] = json.dumps(result)
    assert leaked(run, tables.rows) != []


def test_loading_a_run_twice_adds_no_row(run: Path) -> None:
    tables = Tables()
    audit_load.load([run], tables)
    assert audit_load.load([run, run], tables) == {audit_load.RECORDS: 0, audit_load.SCORES: 0}


def test_a_reload_after_a_resume_adds_only_the_new_records(run: Path) -> None:
    tables = Tables()
    audit_load.load([run], tables)
    cut = run / "audit/golden/repeat-1"
    cut.rename(cut.with_name("repeat-1-stopped-1"))
    (run / "audit/golden/repeat-2").rename(cut)
    assert audit_load.load([run], tables)[audit_load.RECORDS] == 0
    digests = {r["digest"] for r in tables.rows[audit_load.RECORDS]}
    folder = {r["digest"] for log in run.rglob("log.jsonl") for r in read_log(log.read_bytes())}
    assert digests == folder


def test_a_broken_chain_loads_nothing(run: Path) -> None:
    log = next((run / "audit").rglob("log.jsonl"))
    log.write_text(log.read_text().replace('"seq":0', '"seq":5', 1))
    tables = Tables()
    with pytest.raises(ChainBroken):
        audit_load.load([run], tables)
    assert tables.rows == {}


def test_a_folder_that_is_no_run_is_refused(tmp_path: Path) -> None:
    with pytest.raises(LoadError, match="not a run folder"):
        audit_load.load([tmp_path / "20261213T000000Z-000000"], Tables())


class Bq:
    """`bq` as BigQuery answers: INT64 values as text."""

    def __init__(self) -> None:
        self.stored: dict[str, list[dict[str, Any]]] = {}
        self.sent: list[list[str]] = []

    def __call__(self, command: Sequence[str]) -> str:
        self.sent.append(list(command))
        if "ls" in command:
            return json.dumps([{"tableReference": {"tableId": t}} for t in self.stored])
        if "--dry_run" in command:
            return json.dumps({"statistics": {"totalBytesProcessed": "0"}})
        if "query" in command:
            table = next(t for t in self.stored if f".{t}`" in command[-1])
            keys = audit_load.KEYS[table]
            return json.dumps([{k: str(r[k]) for k in keys} for r in self.stored[table]])
        if "load" in command:
            table = command[-3].rsplit(".", 1)[-1]
            lines = Path(command[-2]).read_text().splitlines()
            self.stored.setdefault(table, []).extend(json.loads(line) for line in lines)
        return ""


def test_bigquery_loads_by_batch_job_once_and_never_by_streaming_insert(run: Path) -> None:
    bq = Bq()
    first = audit_load.load([run], audit_load.BigQuery(ENV, bq))
    loads = [c for c in bq.sent if "load" in c]
    assert {c[-3].rsplit(".", 1)[-1] for c in loads} == set(first)
    assert all("--source_format=NEWLINE_DELIMITED_JSON" in c for c in loads)
    assert not [c for c in bq.sent if "insert" in c]
    bq.sent.clear()
    assert audit_load.load([run], audit_load.BigQuery(ENV, bq)) == dict.fromkeys(first, 0)
    assert not [c for c in bq.sent if "load" in c]


def copied(run: Path) -> list[dict[str, Any]]:
    """The run's rows as `BigQuery.copy` reads them back."""
    keys = (*audit_load.REPEATED, "record")
    return [
        {k: audit_load.micros(r[k]) if k == "at" else r[k] for k in keys}
        for r in audit_load.record_rows(run)
    ]


def forged(row: dict[str, Any]) -> dict[str, Any]:
    record = json.loads(row["record"])
    return {**row, "reason": "forged", "record": json.dumps({**record, "reason": "forged"})}


TAMPERING = {
    "a repeated column": lambda rows: [{**rows[0], "reason": "forged"}, *rows[1:]],
    "a record body": lambda rows: [forged(rows[0]), *rows[1:]],
    "a digest": lambda rows: [{**rows[0], "digest": "f" * 64}, *rows[1:]],
    "a deleted row": lambda rows: rows[1:],
    "a copied row": lambda rows: [*rows, rows[-1]],
    "an inserted row": lambda rows: [*rows, {**rows[-1], "digest": "e" * 64}],
}


@pytest.mark.parametrize("change", sorted(TAMPERING))
def test_a_row_changed_in_the_table_no_longer_rebuilds_the_anchored_heads(
    run: Path, change: str
) -> None:
    heads = anchor.heads(run)
    rows = copied(run)
    assert audit_load.tampered(rows, heads) == []
    assert audit_load.tampered(TAMPERING[change](rows), heads) != []


class Copies:
    def __init__(self, rows: dict[str, list[dict[str, Any]]]) -> None:
        self.rows = rows

    def runs(self) -> list[str]:
        return sorted(self.rows)

    def copy(self, run: str) -> list[dict[str, Any]]:
        return self.rows.get(run, [])


def anchored(
    monkeypatch: pytest.MonkeyPatch, by_run: dict[str, dict[str, Any]], listed: Sequence[str] = ()
) -> None:
    def anchors(run: str, env: Any) -> dict[str, Any]:
        if run not in by_run:
            raise anchor.AnchorError(f"{run} has no anchor")
        return by_run[run]

    monkeypatch.setattr(anchor, "anchors", anchors)
    monkeypatch.setattr(anchor, "runs", lambda env: sorted({*by_run, *listed}))


def rechained(run: Path) -> None:
    """Record 0 of the first log rewritten, the log re-chained and one record added."""
    log = sorted((run / "audit").rglob("log.jsonl"))[0]
    records = read_log(log.read_bytes())
    records = [{**records[0], "reason": "forged"}, *records[1:], records[-1]]
    prev = GENESIS
    for seq, r in enumerate(records):
        r.update(seq=seq, prev=prev)
        r["digest"] = prev = record_digest(r)
    log.write_bytes(b"".join(canonical(r) + b"\n" for r in records))


def test_the_check_passes_only_runs_that_rebuild_every_anchor(
    run: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    rows, heads = copied(run), anchor.heads(run)
    anchored(monkeypatch, {run.name: {"000000001.json": heads}})
    assert audit_load.check([], Copies({run.name: rows}), {}) == 0
    assert f"{run.name}: rebuilds its 1 anchors" in capsys.readouterr().out
    assert audit_load.check([], Copies({run.name: rows[1:]}), {}) == 1
    inserted = [*rows, {**rows[-1], "digest": "e" * 64}]
    assert audit_load.check([], Copies({run.name: inserted}), {}) == 1
    other = "20261201T000000Z-abcdef"
    anchored(monkeypatch, {run.name: {"000000001.json": heads}, other: {"000000001.json": heads}})
    assert audit_load.check([], Copies({run.name: rows}), {}) == 1, "a run deleted from the table"
    anchored(monkeypatch, {})
    assert audit_load.check([], Copies({}), {}) == 1, "nothing was checked"
    assert audit_load.check([], Copies({run.name: rows}), {}) == 1, "a run with no anchor"
    rechained(run)
    anchored(
        monkeypatch, {run.name: {"000000001.json": heads, "000000002.json": anchor.heads(run)}}
    )
    assert audit_load.check([], Copies({run.name: copied(run)}), {}) == 1, "re-chained, re-anchored"


def test_a_run_without_an_anchor_fails_unless_it_predates_anchoring(
    run: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    rows = copied(run)
    anchored(monkeypatch, {run.name: {"000000001.json": anchor.heads(run)}})
    old, id_ = [{**r, "at": 946684800000000} for r in rows], "20000101T000000Z-abcdef"
    assert audit_load.check([], Copies({run.name: rows, "29991231T000000Z-abcdef": rows}), {}) == 1
    assert audit_load.check([], Copies({run.name: rows, id_: rows}), {}) == 1, "back-dated id"
    older = Copies({run.name: rows, id_: old})
    assert audit_load.check([], older, {}) == 0
    assert f"{id_}: before anchoring began" in capsys.readouterr().out
    assert audit_load.check([run.name, id_], older, {}) == 1, "a named run is never excused"
    anchored(monkeypatch, {run.name: {"000000001.json": anchor.heads(run)}}, listed=[id_])
    assert audit_load.check([], older, {}) == 1, "a listed run whose anchors cannot be read"
    assert audit_load.check([], Copies({run.name: rows}), {}) == 1, "and whose rows are gone"


def test_the_check_command_exits_with_the_checks_answer(
    run: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    anchored(monkeypatch, {run.name: {"000000001.json": anchor.heads(run)}})
    monkeypatch.setattr(audit_load, "BigQuery", lambda env: Copies({run.name: copied(run)[1:]}))
    assert audit_load.main(["--check"]) == 1
    monkeypatch.setattr(audit_load, "BigQuery", lambda env: Copies({run.name: copied(run)}))
    assert audit_load.main(["--check"]) == 0


def test_the_auditors_query_counts_the_declined_answers_in_its_window(run: Path) -> None:
    rows = audit_load.record_rows(run)
    answers = [r for r in rows if r["kind"] == "answer"]
    for r, outcome in zip(answers, ("abstained", "refused", "refused", "answered"), strict=False):
        r["outcome"] = outcome
    # One declined answer after the window, one declined record that is no answer.
    rows += [{**answers[0], "at": "2999-06-01T00:00:00Z"}, {**answers[1], "kind": "approval"}]
    db = duckdb.connect()
    db.execute("create schema audit_log")
    columns = 'kind text, "at" timestamptz, persona text, outcome text, reason text'
    db.execute(f"create table audit_log.records ({columns})")
    db.executemany(
        "insert into audit_log.records values (?, ?, ?, ?, ?)",
        [[r["kind"], r["at"], r["persona"], r["outcome"], r["reason"]] for r in rows],
    )
    since, until = min(r["at"] for r in rows), "2999-01-01T00:00:00Z"
    sql = audit_load.DECLINES.format(project="p").replace(
        "`p.audit_log.records`", "audit_log.records"
    )
    sql = sql.replace("@since", f"'{since}'").replace("@until", f"'{until}'")
    found = db.execute(sqlglot.transpile(sql, read="bigquery", write="duckdb")[0]).fetchall()
    want = [r for r in answers if r["outcome"] in ("abstained", "refused")]
    assert sum(n for *_, n in found) == len(want) > 0
    assert {o for _, o, _, _ in found} == {"abstained", "refused"}
