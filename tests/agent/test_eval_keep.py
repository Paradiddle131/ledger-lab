"""Keeping run folders in the eval runs bucket (`agent/evals/keep.py`), in memory."""

import io
import re
import tarfile
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fences import blocks, unquote
from fsspec.implementations.memory import MemoryFileSystem

from agent import anchor, audit_load
from agent.evals import keep, runs, score
from ingest.bucket import BucketError
from ingest.load import LoadError
from tests.agent.test_audit_load import Tables
from tests.agent.test_eval_runs import GOLDEN_CASE, Down

LAB = {"LEDGER_LAB_GCP_PROJECT": "the-lab-project"}
BUCKET = "the-lab-project-eval-runs"


class Refuses(MemoryFileSystem):
    def pipe_file(self, path: str, value: bytes, *args: object, **kwargs: object) -> None:
        raise PermissionError(f"403 on {path} for agent@the-lab-project")


class Unreadable(MemoryFileSystem):
    def cat_file(self, path: str, *args: object, **kwargs: object) -> bytes:
        raise PermissionError(f"403 on {path} for agent@the-lab-project")


def emptied(fs: MemoryFileSystem) -> None:
    fs.store.clear()
    fs.pseudo_dirs.clear()
    fs.pseudo_dirs.append("")


@pytest.fixture(autouse=True)
def tables(monkeypatch: pytest.MonkeyPatch) -> Tables:
    copy = Tables()
    monkeypatch.setattr(audit_load, "BigQuery", lambda env: copy)
    return copy


@pytest.fixture
def memory(monkeypatch: pytest.MonkeyPatch) -> Iterator[MemoryFileSystem]:
    fs = MemoryFileSystem()
    emptied(fs)
    monkeypatch.setattr(keep, "cloud_storage", lambda: fs)
    monkeypatch.setattr(anchor, "cloud_storage", lambda: fs)
    yield fs
    emptied(fs)


def folder(tmp_path: Path) -> Path:
    run = tmp_path / "runs" / "20260101T000000Z-abcdef"
    (run / "audit" / "golden").mkdir(parents=True)
    (run / "manifest.json").write_text("{}")
    (run / "audit" / "golden" / "log.jsonl").write_text("one\n")
    (run / "audit" / "golden" / "kept").mkdir()
    (run / "audit" / "golden" / "kept" / "0.json").write_text('{"question": ["salt", "asked"]}')
    return run


@pytest.mark.parametrize(
    "env", [{}, {"GCP_PROJECT": "another-lab"}, LAB | {"GCP_PROJECT": "another-lab"}]
)
def test_outside_the_labs_own_environment_nothing_is_called(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, env: dict[str, str]
) -> None:
    def no_call() -> None:
        raise AssertionError("a file system was made")

    monkeypatch.setattr(keep, "cloud_storage", no_call)
    assert keep.keep(folder(tmp_path), env) is None
    with pytest.raises(keep.KeepError, match="own environment"):
        keep.fetch("20260101T000000Z-abcdef", tmp_path / "back", env)


def test_a_run_folder_is_kept_as_one_object_and_read_back_whole(
    tmp_path: Path, memory: MemoryFileSystem
) -> None:
    run = folder(tmp_path)
    assert keep.keep(run, LAB) == f"{run.name}.tar.gz"
    assert [str(p).rsplit("/", 1)[-1] for p in memory.ls(BUCKET, detail=False)] == [
        f"{run.name}.tar.gz"
    ]
    (tmp_path / "back").mkdir()
    back = keep.fetch(run.name, tmp_path / "back", LAB)
    assert back == tmp_path / "back" / run.name
    kept = sorted(str(p.relative_to(back)) for p in back.rglob("*") if p.is_file())
    assert kept == ["audit/golden/log.jsonl", "manifest.json"]
    assert (back / "audit" / "golden" / "log.jsonl").read_text() == "one\n"
    assert {oct(p.stat().st_mode & 0o777) for p in [back, *back.rglob("*")] if p.is_dir()} == {
        "0o700"
    }
    assert {oct(p.stat().st_mode & 0o777) for p in back.rglob("*") if p.is_file()} == {"0o600"}
    assert [p.name for p in back.parent.iterdir()] == [run.name]


def test_a_refused_upload_names_the_object_and_neither_the_bucket_nor_the_account(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(keep, "cloud_storage", Refuses)
    with pytest.raises(keep.KeepError) as refused:
        keep.keep(folder(tmp_path), LAB)
    assert str(refused.value) == "cannot upload 20260101T000000Z-abcdef.tar.gz (PermissionError)"
    assert refused.value.__suppress_context__ and refused.value.__cause__ is None
    monkeypatch.setattr(keep, "cloud_storage", Unreadable)
    with pytest.raises(keep.KeepError) as unread:
        keep.fetch("20260101T000000Z-abcdef", tmp_path / "back", LAB)
    assert str(unread.value) == "cannot read 20260101T000000Z-abcdef.tar.gz (PermissionError)"
    assert unread.value.__suppress_context__ and unread.value.__cause__ is None


def test_reading_back_refuses_an_existing_folder_and_an_archive_reaching_outside_its_run(
    tmp_path: Path, memory: MemoryFileSystem
) -> None:
    run = folder(tmp_path)
    keep.keep(run, LAB)
    with pytest.raises(keep.KeepError, match="exists"):
        keep.fetch(run.name, run.parent, LAB)
    data = io.BytesIO()
    with tarfile.open(fileobj=data, mode="w:gz") as tar:
        info = tarfile.TarInfo("elsewhere/file")
        tar.addfile(info, io.BytesIO(b""))
    memory.pipe_file(f"{BUCKET}/planted.tar.gz", data.getvalue())
    with pytest.raises(keep.KeepError, match="outside planted/"):
        keep.fetch("planted", tmp_path / "back", LAB)
    assert not (tmp_path / "back" / "elsewhere").exists()


@pytest.mark.parametrize(
    "members",
    [
        [("climbs/ok", b"fine"), ("climbs/../../escape", b"out")],
        [("climbs/ok", b"fine"), ("climbs/../climbs-twin", b"out")],
    ],
)
def test_an_archive_that_cannot_be_unpacked_whole_leaves_nothing(
    tmp_path: Path, memory: MemoryFileSystem, members: list[tuple[str, bytes]]
) -> None:
    data = io.BytesIO()
    with tarfile.open(fileobj=data, mode="w:gz") as tar:
        for name, body in members:
            info = tarfile.TarInfo(name)
            info.size = len(body)
            tar.addfile(info, io.BytesIO(body))
    memory.pipe_file(f"{BUCKET}/climbs.tar.gz", data.getvalue())
    memory.pipe_file(f"{BUCKET}/torn.tar.gz", data.getvalue()[:40])
    with pytest.raises(keep.KeepError, match="climbs.tar.gz holds files outside climbs/"):
        keep.fetch("climbs", tmp_path / "back", LAB)
    with pytest.raises(keep.KeepError, match="cannot unpack torn.tar.gz"):
        keep.fetch("torn", tmp_path / "back", LAB)
    assert list((tmp_path / "back").iterdir()) == []
    assert not (tmp_path / "escape").exists()


def test_a_client_that_cannot_be_made_is_reported_as_a_refused_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken() -> None:
        raise RuntimeError("no client for agent@the-lab-project")

    monkeypatch.setattr(keep, "cloud_storage", broken)
    with pytest.raises(keep.KeepError, match=r"^cannot upload .*\(RuntimeError\)$"):
        keep.keep(folder(tmp_path), LAB)
    with pytest.raises(keep.KeepError, match=r"^cannot read .*\(RuntimeError\)$"):
        keep.fetch("20260101T000000Z-abcdef", tmp_path / "back", LAB)


def test_a_client_refused_for_want_of_credentials_says_so(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    refused = "cannot make the Cloud Storage client (DefaultCredentialsError)"

    def no_credentials() -> None:
        raise BucketError(refused)

    monkeypatch.setattr(keep, "cloud_storage", no_credentials)
    with pytest.raises(keep.KeepError, match=rf"^cannot upload .*\({re.escape(refused)}\)$"):
        keep.keep(folder(tmp_path), LAB)
    with pytest.raises(keep.KeepError, match=rf"^cannot read .*\({re.escape(refused)}\)$"):
        keep.fetch("20260101T000000Z-abcdef", tmp_path / "back", LAB)


@pytest.mark.parametrize("env", [{}, {"GCP_PROJECT": "another-lab"}, LAB | {"GCP_PROJECT": "x"}])
def test_a_run_outside_the_labs_own_environment_makes_no_client(
    warehouse: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, env: dict[str, str]
) -> None:
    def no_call() -> None:
        raise AssertionError("a file system was made")

    monkeypatch.setattr(keep, "cloud_storage", no_call)
    _, text, code = runs.run_evals(tmp_path, warehouse, env, GOLDEN_CASE)
    assert code == 0
    assert "eval runs bucket" not in text


def test_a_run_in_the_labs_own_environment_is_kept_and_says_so(
    warehouse: Path, tmp_path: Path, memory: MemoryFileSystem, tables: Tables
) -> None:
    run, text, code = runs.run_evals(tmp_path, warehouse, LAB, GOLDEN_CASE)
    assert code == 0
    assert f"kept in the eval runs bucket as {run.id}.tar.gz" in text
    assert f"audit heads anchored as {run.id}/" in text
    assert anchor.verify(run.path, LAB)
    copied = [{**r, "at": audit_load.micros(r["at"])} for r in tables.rows[audit_load.RECORDS]]
    assert copied, "an anchored run is copied to audit_log"
    assert audit_load.tampered(copied, anchor.heads(run.path)) == []
    back = keep.fetch(run.id, tmp_path / "back", LAB)
    assert keep.verdicts(back) == run.verdicts() != []


def test_a_refused_copy_is_reported_and_exits_two(
    warehouse: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(keep, "cloud_storage", Refuses)
    monkeypatch.setattr(anchor, "cloud_storage", MemoryFileSystem)
    _, text, code = runs.run_evals(tmp_path, warehouse, LAB, GOLDEN_CASE)
    assert code == 2
    assert "not kept in the eval runs bucket: cannot upload" in text


def test_a_refused_copy_to_audit_log_is_reported_and_exits_two(
    warehouse: Path, tmp_path: Path, memory: MemoryFileSystem, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Refused(Tables):
        def append(self, table: str, rows: object) -> None:
            raise LoadError("load audit_log.records failed")

    monkeypatch.setattr(audit_load, "BigQuery", lambda env: Refused())
    _, text, code = runs.run_evals(tmp_path, warehouse, LAB, GOLDEN_CASE)
    assert code == 2
    assert "not copied to audit_log: load audit_log.records failed" in text


def test_a_spent_query_cap_stops_only_a_resumed_runs_copy(
    warehouse: Path, tmp_path: Path, memory: MemoryFileSystem, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Spent(Tables):
        def held(self, table: str, run_ids: object) -> set[tuple[Any, ...]]:
            raise LoadError("the query cap is spent")

    copy = Spent()
    monkeypatch.setattr(audit_load, "BigQuery", lambda env: copy)
    run, text, code = runs.run_evals(tmp_path, warehouse, LAB, GOLDEN_CASE)
    assert code == 0 and "records added" in text
    assert set(copy.rows) == {audit_load.RECORDS, audit_load.SCORES}
    _, text, code = runs.run_evals(tmp_path, warehouse, LAB, resume=run.id)
    assert code == 2 and "the query cap is spent" in text, "it may hold rows already copied"


def test_a_run_stopped_at_a_spent_quota_is_kept_and_still_exits_three(
    warehouse: Path, tmp_path: Path, memory: MemoryFileSystem, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(score, "model_from_config", lambda environ, queries: Down())
    run, text, code = runs.run_evals(tmp_path, warehouse, LAB, GOLDEN_CASE)
    assert code == 3
    assert f"kept in the eval runs bucket as {run.id}.tar.gz" in text
    assert f"audit heads anchored as {run.id}/" in text
    assert anchor.verify(run.path, LAB)
    monkeypatch.setattr(keep, "cloud_storage", Refuses)
    resumed, text, code = runs.run_evals(tmp_path, warehouse, LAB, resume=run.id)
    assert code == 3
    assert "not kept in the eval runs bucket: cannot upload" in text


def test_the_bucket_keep_writes_is_the_one_platform_gcp_declares() -> None:
    declared = unquote(blocks("resource")[("google_storage_bucket", "eval_runs")]["name"])
    assert declared == "${var.project}-eval-runs"
    assert keep.bucket({"LEDGER_LAB_GCP_PROJECT": "p"}) == declared.replace("${var.project}", "p")


def test_a_stopped_run_is_read_back_from_the_bucket_and_resumed_in_a_fresh_session(
    warehouse: Path, tmp_path: Path, memory: MemoryFileSystem, monkeypatch: pytest.MonkeyPatch
) -> None:
    played = score.model_from_config
    monkeypatch.setattr(score, "model_from_config", lambda environ, queries: Down())
    run, _, code = runs.run_evals(tmp_path / "yesterday", warehouse, LAB, GOLDEN_CASE)
    assert code == 3
    monkeypatch.setattr(score, "model_from_config", played)
    fresh = tmp_path / "today"
    resumed, _, code = runs.run_evals(fresh, warehouse, LAB, resume=run.id)
    assert (resumed.path, code) == (fresh / run.id, 0)
    (verdict,) = resumed.verdicts()
    assert (verdict["case"], verdict["outcome"]) == (GOLDEN_CASE, "right")
    assert runs.verified_logs(resumed.path / "audit") == 2
    with pytest.raises(keep.KeepError, match="cannot read no-such-run.tar.gz"):
        runs.run_evals(fresh, warehouse, LAB, resume="no-such-run")


@pytest.mark.parametrize(
    "env",
    [{}, {"GCP_PROJECT": "another-lab"}, LAB | {"GCP_PROJECT": "another-lab"}],
    ids=["no project", "another lab's", "both set"],
)
def test_a_resume_outside_the_labs_environment_makes_no_bucket_call(
    warehouse: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, env: dict[str, str]
) -> None:
    def no_call(*args: object, **kwargs: object) -> None:
        raise AssertionError("a bucket call outside the lab's own environment")

    monkeypatch.setattr(keep, "cloud_storage", no_call)
    with pytest.raises(FileNotFoundError):
        runs.run_evals(tmp_path, warehouse, env, resume="20261214T000000Z-abcdef")
