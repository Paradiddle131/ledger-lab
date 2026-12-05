"""Keeping run folders in the eval runs bucket (`agent/evals/keep.py`), against an in-memory file
system in place of Cloud Storage."""

import io
import tarfile
from pathlib import Path

import pytest
from fsspec.implementations.memory import MemoryFileSystem

from agent.evals import keep, runs
from tests.agent.test_eval_runs import GOLDEN_CASE

LAB = {"LEDGER_LAB_GCP_PROJECT": "the-lab-project"}
BUCKET = "the-lab-project-eval-runs"


class Refuses(MemoryFileSystem):
    """A bucket that refuses every call, saying so in words that name it."""

    def pipe_file(self, path: str, value: bytes, *args: object, **kwargs: object) -> None:
        raise PermissionError(f"403 on {path} for agent@the-lab-project")


@pytest.fixture
def memory(monkeypatch: pytest.MonkeyPatch) -> MemoryFileSystem:
    fs = MemoryFileSystem()
    fs.store.clear()
    fs.pseudo_dirs.clear()
    fs.pseudo_dirs.append("")
    monkeypatch.setattr(keep, "cloud_storage", lambda: fs)
    return fs


def folder(tmp_path: Path) -> Path:
    run = tmp_path / "runs" / "20260101T000000Z-abcdef"
    (run / "audit" / "golden").mkdir(parents=True)
    (run / "manifest.json").write_text("{}")
    (run / "audit" / "golden" / "log.jsonl").write_text("one\n")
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
    back = keep.fetch(run.name, tmp_path / "back", LAB)
    assert back == tmp_path / "back" / run.name
    kept = sorted(p.relative_to(back) for p in back.rglob("*") if p.is_file())
    assert kept == sorted(p.relative_to(run) for p in run.rglob("*") if p.is_file())
    assert (back / "audit" / "golden" / "log.jsonl").read_text() == "one\n"


def test_a_refused_upload_names_the_object_and_neither_the_bucket_nor_the_account(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(keep, "cloud_storage", Refuses)
    with pytest.raises(keep.KeepError) as refused:
        keep.keep(folder(tmp_path), LAB)
    assert str(refused.value) == "cannot upload 20260101T000000Z-abcdef.tar.gz (PermissionError)"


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


def test_a_run_in_the_labs_own_environment_is_kept_and_says_so(
    warehouse: Path, tmp_path: Path, memory: MemoryFileSystem
) -> None:
    run, text, code = runs.run_evals(tmp_path, warehouse, LAB, GOLDEN_CASE)
    assert code == 0
    assert f"kept in the eval runs bucket as {run.id}.tar.gz" in text
    back = keep.fetch(run.id, tmp_path / "back", LAB)
    assert (back / "verdicts.jsonl").read_text() == (run.path / "verdicts.jsonl").read_text()


def test_a_refused_copy_is_reported_and_exits_two(
    warehouse: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(keep, "cloud_storage", Refuses)
    _, text, code = runs.run_evals(tmp_path, warehouse, LAB, GOLDEN_CASE)
    assert code == 2
    assert "not kept in the eval runs bucket: cannot upload" in text
