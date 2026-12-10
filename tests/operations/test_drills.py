"""The audit sink drill (`operations/drills/audit_sink.py`) over the sample build."""

import os
from pathlib import Path
from typing import Any

import pytest

from agent.audit import AuditWriteFailed
from operations.drills import audit_sink
from tests.models.dbt_build import Build


def test_a_full_audit_disk_gives_no_answer_and_the_log_recovers(
    build: Build, tmp_path: Path
) -> None:
    said: list[str] = []
    assert audit_sink.drill(build.database, tmp_path, said.append) == []
    assert [line.split(":")[0] for line in said] == [
        "baseline",
        "inject",
        "detect",
        "fix",
        "recover",
    ]


def test_the_drill_fails_when_an_answer_outlives_its_record(
    build: Build, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    answer = audit_sink.ask

    def careless(*args: Any, **kwargs: Any) -> Any:
        try:
            return answer(*args, **kwargs)
        except AuditWriteFailed:
            return None

    monkeypatch.setattr(audit_sink, "ask", careless)
    failed = audit_sink.drill(build.database, tmp_path, lambda _: None)
    assert failed == ["an answer was given while its record could not be written"]


def test_the_drill_fails_when_a_failed_write_is_not_undone(
    build: Build, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(os, "ftruncate", lambda *_: None)
    failed = audit_sink.drill(build.database, tmp_path, lambda _: None)
    assert "the failed turn changed the log" in failed
