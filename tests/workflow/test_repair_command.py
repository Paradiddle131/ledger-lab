"""The repair desk from a request to the ERP (`workflow/repair.py`)."""

import json
import shutil
from collections.abc import Callable
from datetime import date
from functools import partial
from pathlib import Path
from typing import Any

import duckdb
import pytest
from cryptography.hazmat.primitives.serialization import (
    Encoding,
    NoEncryption,
    PrivateFormat,
    PublicFormat,
)

from agent.audit import FileLog, verify_links
from agent.limits import load_limits
from tests.models.dbt_build import Build
from tests.stack import stack_database
from tests.workflow.test_desk import Script, verdict
from tests.workflow.test_engine import KEY, RUN_KEY
from tests.workflow.test_fleet import erp  # noqa: F401 - the ERP fixture
from tests.workflow.test_repair import NOTHING, ORDER, STARTER, TELL, TODAY, made
from workflow import repair
from workflow.approval import Refused
from workflow.desk import AGENT, Desk
from workflow.erp import odoo
from workflow.proposals.repair import Repairs

AsPersona = Callable[[str], duckdb.DuckDBPyConnection]


def test_a_recall_covers_the_car_it_names_and_no_other(as_persona: AsPersona) -> None:
    covers = repair.covering(as_persona)
    assert covers("25V900000", "NORTH-STAR", "E300", 2024)
    assert not covers("25V900000", "NORTH-STAR", "E300", 1999)
    assert not covers("25V900000", "NORTH-STAR", "E301", 2024)
    assert not covers("25V900000", "O'NORTH", "E300", 2024)


def test_recalls_that_cannot_be_read_or_take_too_many_queries_are_refused(
    as_persona: AsPersona, monkeypatch: pytest.MonkeyPatch
) -> None:
    covers = repair.covering(as_persona)
    for _ in range(load_limits().queries_per_turn):
        covers("25V900000", "NORTH-STAR", "E300", 2024)
    with pytest.raises(Refused, match="over 20 queries"):
        covers("25V900000", "NORTH-STAR", "E300", 2024)
    monkeypatch.setattr(repair, "ASKER", "auditor")
    with pytest.raises(Refused, match="could not be read"):
        repair.covering(as_persona)("25V900000", "NORTH-STAR", "E300", 2024)


def test_a_build_of_other_rows_than_the_samples_is_refused(build: Build, tmp_path: Path) -> None:
    assert repair.sampled(build.database)["build"]["vars"] == {"source_rows": "sample"}
    results = json.loads((build.cwd / "target/run_results.json").read_text())
    results["args"]["vars"] = {"source_rows": "landed"}
    (tmp_path / "target").mkdir()
    (tmp_path / "target/run_results.json").write_text(json.dumps(results))
    with pytest.raises(SystemExit, match="not a build with source_rows: sample"):
        repair.sampled(tmp_path / "target/ledger_lab.duckdb")


@pytest.mark.stack
def test_a_request_is_asked_back_planned_signed_and_carried_out(
    erp: odoo.Odoo,  # noqa: F811
    build: Build,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    folder, target = tmp_path / "desk", tmp_path / "models/target"
    folder.mkdir()
    target.mkdir(parents=True)
    shutil.copy(build.database, target / "ledger_lab.duckdb")
    shutil.copy(build.cwd / "target/run_results.json", target)
    public = KEY.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw).hex()
    (folder / "approvers.json").write_text(json.dumps({repair.SIGNER: public}))
    pem = KEY.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption())
    (folder / "key.pem").write_bytes(pem)

    def plan(*actions: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        return "finish_task", {"answer": "A new starter motor.", "actions": list(actions)}

    model = Script(
        ("read_list", {"name": "cars"}),
        ("ask_person", {"question": "Which Camry?"}),
        plan(ORDER | {"quantity": 2}, STARTER, TELL),
        plan(ORDER, STARTER, TELL),
    )
    checks = Script(verdict(), verdict("It may be the battery."))
    sessions = f"sqlite+aiosqlite:///{tmp_path / 'desk.db'}"

    def day() -> date:
        return TODAY

    scripted = partial(Desk, model=model, checks=checks, database=sessions, today=day)
    monkeypatch.setattr(repair, "Desk", scripted)
    monkeypatch.setattr(repair, "Repairs", partial(Repairs, today=day))
    monkeypatch.setenv("LEDGER_LAB_HASH_KEY", RUN_KEY.decode())

    def command(*words: str) -> str:
        repair.main([str(folder), str(target / "ledger_lab.duckdb"), *words])
        return capsys.readouterr().out

    with stack_database(monkeypatch, "workflow_checkpoints"):
        asked = command("ask", f"The Camry won't start. {tmp_path.name}")
        assert asked.startswith("Which Camry?")
        session = asked.rpartition(" ")[2].strip().rstrip(")")
        refused = command("ask", "Ben's.", "--session", session)
        assert f"(session {session})" in refused and "2 ordered, 1 missing" in refused
        waits = command("ask", "Order one.", "--session", session)
        run = waits.partition("run ")[2].split()[0]
        assert "cost for CAR-10: 490" in waits and made(erp, run) == NOTHING
        assert 'The checker objects: "CAR-01: It may be the battery."' in waits
        assert command("show", run) in waits
        assert command("sign", run, str(folder / "key.pem")) == "posted\n"
    after = made(erp, run)
    assert (after["fleet"], after["purchase"], len(after["mail"])) == (["new"], ["purchase"], 1)
    records = FileLog(folder / "audit.log", folder / "kept").records()
    verify_links(records)
    assert [r["kind"] for r in records] == ["answer"] * 3 + ["proposal", "approval", "posting"]
    assert {r["agent"] for r in records if "agent" in r} == {AGENT}
