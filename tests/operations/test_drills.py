"""The drills (`operations/drills/`): the audit sink over the sample build; the ledger loop's
guards (its run on the stack is quoted on its issue)."""

import os
import subprocess
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from agent.audit import AuditWriteFailed
from operations.drills import audit_sink, ledger_loop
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


def test_the_ledger_loop_never_lands_in_the_real_landing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = tmp_path / f"{ledger_loop.SCRATCH}real" / "landing"
    monkeypatch.setenv("LEDGER_LAB_LANDING", str(real))
    for place in (real, tmp_path / "landing"):
        with pytest.raises(SystemExit, match="never the real one"):
            ledger_loop.land(place, [])
    assert not real.exists()


def test_the_ledger_loop_never_loads_into_the_real_landed_dataset() -> None:
    def asked() -> Decimal:
        raise AssertionError("asked before the dataset was checked")

    with pytest.raises(SystemExit, match="never `landed`"):
        ledger_loop.ledger_on_bigquery([], "landed", asked)


LINE = ("chicago", "MISC/1", 7, date(2026, 6, 30), "600000", 1, 0, "USD", "accrual r")


def test_a_failed_bigquery_step_is_reported_after_ledger_is_restored(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ran: list[str] = []

    def run_tool(command: list[str]) -> str:
        ran.append(command[5])
        if command[5] == "cp":
            raise subprocess.CalledProcessError(1, command)
        return ""

    built = subprocess.CompletedProcess[str]([], 0)
    monkeypatch.setattr(ledger_loop.load, "lab", lambda env: ("the-lab", "us-west1"))
    monkeypatch.setattr(ledger_loop.load, "run_tool", run_tool)
    monkeypatch.setattr(ledger_loop, "run_dbt", lambda *args: built)
    monkeypatch.setattr(ledger_loop.row_policies, "main", lambda *args: 0)
    with pytest.raises(ledger_loop.load.LoadError, match="^cannot copy the landed lines"):
        ledger_loop.ledger_on_bigquery([LINE], "drill_run", lambda: Decimal(0))
    assert ran == ["mk", "cp", "rm"]


@pytest.mark.parametrize("kind", ledger_loop.KINDS)
def test_the_ledger_loop_fails_without_any_one_steps_record(kind: str) -> None:
    records = [{"kind": k} for k in ledger_loop.KINDS]
    assert ledger_loop.missing(records) == []
    assert ledger_loop.missing([r for r in records if r["kind"] != kind]) == [kind]


def test_a_failed_ledger_loop_step_exits_1_and_names_the_log(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert ledger_loop.main([str(tmp_path / "no-landing"), str(tmp_path)]) == 1
    out, err = capsys.readouterr()
    assert "audit log:" in out
    assert "FileNotFoundError" in err
    assert "no proposal record" in err
