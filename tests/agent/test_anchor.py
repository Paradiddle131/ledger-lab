"""Anchoring an eval run's audit heads (`agent/anchor.py`), in memory."""

import json
import os
import secrets
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fences import blocks, unquote
from fsspec.implementations.memory import MemoryFileSystem

from agent import anchor
from agent.audit import GENESIS, ChainBroken, canonical, record_digest
from tests.agent.test_eval_keep import LAB, emptied

HEADS = "the-lab-project-audit-heads"


class CreateOnly(MemoryFileSystem):
    """The bucket as the agent's grants leave it: an existing object is never replaced."""

    def pipe_file(self, path: str, value: bytes, *args: Any, **kwargs: Any) -> None:
        if self.exists(path):
            raise PermissionError(f"403 on {path} for agent@the-lab-project")
        super().pipe_file(path, value, *args, **kwargs)


@pytest.fixture
def memory(monkeypatch: pytest.MonkeyPatch) -> Iterator[MemoryFileSystem]:
    fs = CreateOnly()
    emptied(fs)
    monkeypatch.setattr(anchor, "cloud_storage", lambda: fs)
    yield fs
    emptied(fs)


def write(log: Path, notes: list[str]) -> None:
    log.parent.mkdir(parents=True, exist_ok=True)
    lines, prev = [], GENESIS
    for seq, note in enumerate(notes):
        record: dict[str, Any] = {
            "seq": seq,
            "prev": prev,
            "kind": "note",
            "at": "2026-01-01T00:00:00Z",
        }
        record["note"] = note
        record["digest"] = prev = record_digest(record)
        lines.append(canonical(record) + b"\n")
    log.write_bytes(b"".join(lines))


def run(tmp_path: Path) -> Path:
    folder = tmp_path / "20260101T000000Z-abcdef"
    write(folder / "audit" / "golden" / "log.jsonl", ["one", "two"])
    write(folder / "audit" / "adversarial" / "case" / "log.jsonl", ["three"])
    return folder


def test_outside_the_labs_own_environment_nothing_is_called(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(anchor, "cloud_storage", lambda: pytest.fail("a file system was made"))
    assert anchor.anchor(run(tmp_path), {"GCP_PROJECT": "another-lab"}) is None
    with pytest.raises(anchor.AnchorError, match="own environment"):
        anchor.verify(run(tmp_path), {})


def test_a_run_anchors_once_per_close_under_its_record_count(
    tmp_path: Path, memory: MemoryFileSystem
) -> None:
    folder = run(tmp_path)
    assert anchor.anchor(folder, LAB) == f"{folder.name}/000000003.json"
    # A resume that wrote nothing names the same anchor and leaves it as it was.
    assert anchor.anchor(folder, LAB) == f"{folder.name}/000000003.json"
    write(folder / "audit" / "golden" / "log.jsonl", ["one", "two", "four"])
    assert anchor.anchor(folder, LAB) == f"{folder.name}/000000004.json"
    held = json.loads(memory.cat_file(f"{HEADS}/{folder.name}/000000003.json"))
    assert held["audit/golden/log.jsonl"]["seq"] == 1
    assert anchor.verify(folder, LAB) == ["000000003.json", "000000004.json"]


def test_a_different_anchor_under_a_taken_name_is_refused(
    tmp_path: Path, memory: MemoryFileSystem
) -> None:
    folder = run(tmp_path)
    memory.pipe_file(f"{HEADS}/{folder.name}/000000003.json", b"{}")
    with pytest.raises(anchor.AnchorError, match="cannot anchor") as refused:
        anchor.anchor(folder, LAB)
    assert "the-lab-project" not in str(refused.value)


@pytest.mark.parametrize(
    "rewrite",
    [
        pytest.param(lambda log: write(log, ["one", "TWO"]), id="rechained-edit"),
        pytest.param(lambda log: write(log, ["one"]), id="cut-tail"),
        pytest.param(lambda log: log.unlink(), id="removed-log"),
        pytest.param(lambda log: write(log, ["one", "two", "forged"]), id="appended-tail"),
        pytest.param(
            lambda log: write(log.parent.parent / "forged" / "log.jsonl", ["forged"]), id="new-log"
        ),
    ],
)
def test_a_log_rewritten_after_its_anchor_fails_the_check(
    tmp_path: Path, memory: MemoryFileSystem, rewrite: Any
) -> None:
    folder = run(tmp_path)
    anchor.anchor(folder, LAB)
    log = folder / "audit" / "golden" / "log.jsonl"
    rewrite(log)
    with pytest.raises(ChainBroken, match="audit/golden/log.jsonl|after its newest anchor"):
        anchor.verify(folder, LAB)
    assert anchor.main([str(folder)]) == 1


def test_a_run_with_no_anchor_is_refused(tmp_path: Path, memory: MemoryFileSystem) -> None:
    with pytest.raises(anchor.AnchorError, match="no anchor"):
        anchor.verify(run(tmp_path), LAB)


def test_the_bucket_anchor_writes_is_the_one_platform_gcp_declares() -> None:
    declared = unquote(blocks("resource")[("google_storage_bucket", "audit_heads")]["name"])
    assert anchor.bucket({"LEDGER_LAB_GCP_PROJECT": "p"}) == declared.replace("${var.project}", "p")


@pytest.mark.heads
def test_an_anchor_in_the_labs_bucket_cannot_be_replaced(tmp_path: Path) -> None:
    folder = tmp_path / f"live-{secrets.token_hex(6)}"
    write(folder / "audit" / "log.jsonl", ["one"])
    name = anchor.anchor(folder, os.environ)
    assert name is not None, "runs only in the lab's own environment"
    write(folder / "audit" / "log.jsonl", ["ONE"])
    with pytest.raises(anchor.AnchorError, match="cannot anchor"):
        anchor.anchor(folder, os.environ)
    with pytest.raises(ChainBroken):
        anchor.verify(folder, os.environ)


def test_the_anchored_runs_are_the_folders_of_the_heads_bucket(
    tmp_path: Path, memory: MemoryFileSystem
) -> None:
    assert anchor.runs(LAB) == []
    folder = run(tmp_path)
    anchor.anchor(folder, LAB)
    assert anchor.runs(LAB) == [folder.name]
    assert list(anchor.anchors(folder.name, LAB)) == ["000000003.json"]
