"""The drills (`operations/drills/`): the audit sink over the sample build; the ledger loop's
guards (its run on the stack is quoted on its issue)."""

import json
import os
import subprocess
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from fsspec.implementations.memory import MemoryFileSystem

from agent import anchor, audit_load
from agent.audit import AuditWriteFailed
from operations.drills import audit_sink, ledger_loop
from tests.agent.test_anchor import write
from tests.agent.test_audit_load import Tables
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


@pytest.mark.parametrize(
    ("fails", "said"),
    [
        ((), None),
        (("cp",), "^cannot copy the landed lines"),
        (("interrupt",), None),
        (("landed",), "^dbt could not build ledger from landed.*still holds the drill's lines$"),
        (("landed", "rm"), "still holds the drill's lines; cannot drop the scratch dataset"),
        (("cp", "landed"), "^cannot copy the landed lines.*; dbt .*still holds the drill's lines$"),
    ],
)
def test_ledger_is_rebuilt_from_landed_and_the_scratch_dropped_however_the_drill_ends(
    monkeypatch: pytest.MonkeyPatch, fails: tuple[str, ...], said: str | None
) -> None:
    ran: list[str] = []
    asks = iter([Decimal(0), Decimal(5)])

    def run_tool(command: list[str]) -> str:
        ran.append(command[5])
        if command[5] in fails:
            raise subprocess.CalledProcessError(1, command)
        return ""

    def run_dbt(command: list[str], *args: object) -> subprocess.CompletedProcess[str]:
        ran.append(source := json.loads(command[command.index("--vars") + 1])["landed_dataset"])
        return subprocess.CompletedProcess([], int(source in fails))

    def asked() -> Decimal:
        if "interrupt" in fails and len(ran) > 3:
            raise KeyboardInterrupt
        return next(asks)

    monkeypatch.setattr(ledger_loop.load, "lab", lambda env: ("the-lab", "us-west1"))
    monkeypatch.setattr(ledger_loop.load, "run_tool", run_tool)
    monkeypatch.setattr(ledger_loop, "run_dbt", run_dbt)
    monkeypatch.setattr(ledger_loop.row_policies, "main", lambda *args: 0)
    if not fails:
        assert ledger_loop.ledger_on_bigquery([LINE], "drill_run", asked) == Decimal(5)
    elif said is None:
        with pytest.raises(KeyboardInterrupt):
            ledger_loop.ledger_on_bigquery([LINE], "drill_run", asked)
    else:
        with pytest.raises(ledger_loop.load.LoadError, match=said):
            ledger_loop.ledger_on_bigquery([LINE], "drill_run", asked)
    assert ran[-2:] == ["landed", "rm"]


def test_the_drill_runs_between_two_cost_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    args = [str(tmp_path / "x"), str(tmp_path)]
    before = iter([False])
    assert ledger_loop.main(args, lambda: next(before)) == 1
    assert not any(tmp_path.iterdir())
    monkeypatch.setattr(ledger_loop, "drill", lambda *args: [])
    for reads, code in (([True, True], 0), ([True, False], 1)):
        answers = iter(reads)
        assert ledger_loop.main(args, answers.__next__) == code


@pytest.mark.parametrize(("code", "passed"), [(0, True), (1, False)])
def test_the_cost_read_is_the_cost_checks_exit_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, code: int, passed: bool
) -> None:
    (check := tmp_path / "cost_check.py").write_text(f"raise SystemExit({code})\n")
    monkeypatch.setattr(ledger_loop, "COST_CHECK", check)
    assert ledger_loop.cost_read() is passed


def test_the_drill_refuses_a_runs_folder_git_would_commit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ledger_loop, "drill", lambda *args: [])
    tracked = Path(ledger_loop.__file__).parent / "runs-not-ignored"
    with pytest.raises(SystemExit, match="git does not ignore it"):
        ledger_loop.main(["x", str(tracked)], lambda: True)
    assert ledger_loop.ignored(Path(ledger_loop.__file__).parents[2] / "eval-runs")


@pytest.mark.parametrize("kind", ledger_loop.KINDS)
def test_the_ledger_loop_fails_without_any_one_steps_record(kind: str) -> None:
    records = [{"kind": k} for k in ledger_loop.KINDS]
    assert ledger_loop.missing(records) == []
    assert ledger_loop.missing([r for r in records if r["kind"] != kind]) == [kind]


def test_a_failed_ledger_loop_step_exits_1_and_names_the_log(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert ledger_loop.main([str(tmp_path / "no-landing"), str(tmp_path)], lambda: True) == 1
    out, err = capsys.readouterr()
    assert "audit log:" in out
    assert "FileNotFoundError" in err
    assert "no proposal record" in err


def test_an_anchored_drill_run_is_copied_to_audit_log(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def one_record(landing: Path, folder: Path, name: str, log: Any, *rest: Any) -> list[str]:
        write(log.path, ["one"])
        return []

    copy, fs = Tables(), MemoryFileSystem()
    monkeypatch.setattr(ledger_loop, "steps", one_record)
    monkeypatch.setattr(anchor, "cloud_storage", lambda: fs)
    monkeypatch.setattr(audit_load, "BigQuery", lambda env: copy)
    monkeypatch.setenv("LEDGER_LAB_GCP_PROJECT", "the-lab-project")
    try:
        ledger_loop.drill(tmp_path / "landing", tmp_path, print)
    finally:
        fs.store.clear()
    (run,) = [p for p in tmp_path.iterdir() if p.name != "landing"]
    rows = [{**r, "at": audit_load.micros(r["at"])} for r in copy.rows[audit_load.RECORDS]]
    assert rows, "an anchored drill run is copied to audit_log"
    assert audit_load.tampered(rows, anchor.heads(run)) == []
