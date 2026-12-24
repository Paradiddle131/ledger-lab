"""The repair desk from a request to the ERP (`workflow/repair.py`)."""

import asyncio
import hashlib
import json
import os
import shutil
from collections.abc import Callable
from contextlib import nullcontext
from datetime import UTC, date, datetime, timedelta
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import anthropic
import duckdb
import httpx
import httpx2
import pytest
from google.adk.models.anthropic_llm import _AnthropicRateLimitError
from google.adk.sessions import DatabaseSessionService
from langgraph.checkpoint.memory import InMemorySaver

from agent.audit import FileLog, verify_links
from agent.bigquery import WrongIdentity
from agent.limits import load_limits
from tests.agent.test_bigquery_mode import Fake
from tests.ingest.test_quality import FIXTURES
from tests.models.dbt_build import Build, built, data_beside, dbt, query
from tests.stack import stack_database
from tests.workflow.test_desk import Script, verdict
from tests.workflow.test_engine import ACCRUAL, APPROVERS, KEY, RUN_KEY, Ledger, evidence
from tests.workflow.test_fleet import erp  # noqa: F401 - the ERP fixture
from tests.workflow.test_repair import CARS, NOTHING, ORDER, PARTS, STARTER, TELL, TODAY, made
from tests.workflow.test_repair import plan as planned
from workflow import repair
from workflow.approval import Refused, sign
from workflow.desk import AGENT, CAPPED, NAME, Desk, Handed
from workflow.engine import Workflow
from workflow.erp import identities, odoo
from workflow.proposals.repair import Repairs
from workflow.repair_plan import DRAFTED

UNTESTED = ("--exclude-resource-type", "test", "unit_test")
AsPersona = Callable[[str], duckdb.DuckDBPyConnection]


def test_a_recall_covers_the_car_it_names_and_no_other(as_persona: AsPersona) -> None:
    covers = repair.covering(as_persona)
    assert covers("25V900000", "NORTH-STAR", "E300", 2024)
    assert not covers("25V900000", "NORTH-STAR", "E300", 1999)
    assert not covers("25V900000", "NORTH-STAR", "E301", 2024)
    assert not covers("25V900000", "O'NORTH", "E300", 2024)


def test_recalls_that_cannot_be_read_or_span_too_many_kinds_of_car_are_refused(
    as_persona: AsPersona, monkeypatch: pytest.MonkeyPatch
) -> None:
    covers = repair.covering(as_persona)
    for year in range(load_limits().queries_per_turn):
        covers("25V900000", "NORTH-STAR", "E300", 2024 - year)
    assert covers("25V900000", "NORTH-STAR", "E300", 2024)
    with pytest.raises(Refused, match="over 20 kinds of car"):
        covers("25V900000", "NORTH-STAR", "E300", 1999)
    monkeypatch.setattr(repair, "ASKER", "auditor")
    with pytest.raises(Refused, match="could not be read"):
        repair.covering(as_persona)("25V900000", "NORTH-STAR", "E300", 2024)


def test_the_house_rules_read_bigquery_on_one_connection_checked_to_be_the_askers() -> None:
    fake = Fake(identity="someone-else")
    covers = repair.covering(fake.connect())
    for _ in range(2):
        with pytest.raises(WrongIdentity):
            covers("25V900000", "NORTH-STAR", "E300", 2024)
    assert not fake.queries
    fake = Fake()
    covers = repair.covering(fake.connect())
    for year in (2023, 2024):
        assert not covers("25V900000", "NORTH-STAR", "E300", year)
    assert len(fake.mints) == 1 and len(fake.queries) == 2
    assert "fleet_repair.recalled_vehicles" in fake.queries[0]["query"]
    assert {body["labels"]["agent"] for body in fake.bodies} == {AGENT}


@pytest.mark.parametrize("flags", [[], ["--bigquery"]])
def test_the_recalls_are_read_on_bigquery_only_when_asked(
    flags: list[str], warehouse: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake, read = Fake(), []
    monkeypatch.setenv("LEDGER_LAB_HASH_KEY", RUN_KEY.decode())
    monkeypatch.setattr(repair.load, "lab", lambda _: ("the-lab", "EU"))
    live = {"the-lab": fake.connect()}
    monkeypatch.setattr(repair.bigquery, "connector", lambda project, _: live[project])
    monkeypatch.setattr(repair.identities, "as_persona", lambda _: None)
    monkeypatch.setattr(repair, "approvers_from", lambda _: APPROVERS)
    monkeypatch.setattr(repair, "data_beside", lambda _: {})
    monkeypatch.setattr(repair, "Desk", lambda as_persona, **_: as_persona)
    monkeypatch.setattr(repair, "forget", lambda *_: read.append("forgot"))
    monkeypatch.setattr(repair, "ask", lambda desk, *_: read.append(desk is live["the-lab"]))

    def connect(ledger: Repairs, *_: object) -> nullcontext[None]:
        read.append(ledger.covers("25V900000", "NORTH-STAR", "E300", 2024))
        return nullcontext()

    monkeypatch.setattr(repair.Workflow, "connect", connect)
    repair.main([str(tmp_path), str(warehouse), *flags, "ask", "Fix it."])
    assert (read, len(fake.queries)) == (
        ([False, "forgot", True], 1) if flags else ([True, "forgot", False], 0)
    )


def test_a_landed_build_is_recorded_only_with_every_file_it_read(tmp_path: Path) -> None:
    landing = tmp_path / "landing"
    landing.mkdir()
    recalls = FIXTURES["nhtsa-recalls"](landing)
    FIXTURES["nhtsa-complaints"](landing)
    build = built(tmp_path, "landed", landing, "--select", "+recalled_vehicles", *UNTESTED)
    record = data_beside(build.database)
    assert record["build"]["vars"] == {"source_rows": "landed"}
    assert [s["name"] for s in record["sources"]] == ["nhtsa-complaints", "nhtsa-recalls"]
    landed_at = datetime.fromtimestamp(recalls.stat().st_mtime, UTC)
    assert record["sources"][1] == {
        "name": "nhtsa-recalls",
        "sha256": hashlib.sha256(recalls.read_bytes()).hexdigest(),
        "landed_at": landed_at.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
    }
    assert dbt(build.env, tmp_path, "compile").returncode == 0
    assert data_beside(build.database) == record

    def refusal() -> str:
        with pytest.raises(SystemExit) as refused:
            data_beside(build.database)
        return str(refused.value)

    older = tmp_path / "older"
    shutil.copy(recalls, older)
    os.utime(older, (0, 0))
    older.replace(recalls)
    assert "nhtsa-recalls landed after the build" in refusal()
    over = build.env | {"DBT_TARGET_PATH": str(tmp_path / "target")}
    for command, why in (
        (
            ["run", "--select", "recalled_vehicles"],
            "the last build left out int_nhtsa__vehicle_names",
        ),
        (["parse"], "another dbt command ran"),
        (["compile"], "dbt ran compile"),
    ):
        assert dbt(over, tmp_path, *command).returncode == 0
        assert why in refusal()


def test_the_desk_takes_back_every_waiting_plan_of_its_conversation(tmp_path: Path) -> None:
    ledger = Ledger()
    workflow = Workflow(ledger, InMemorySaver(), APPROVERS, evidence(tmp_path), RUN_KEY)
    made = [workflow.propose(ACCRUAL | {"actions": [n]}) for n in range(3)]
    workflow.decide(made[0], sign(KEY, "approver", *workflow.asked(made[0])))
    plans = repair.Kept(workflow, cast(Repairs, ledger))
    assert "withdrawn" in plans.withdraw("example-session")
    assert [workflow.status(run) for run in made] == ["posted", "rejected", "rejected"]
    assert plans.told("example-session")[0] == "- [0]: signed and carried out, its drivers told"
    assert plans.withdraw("example-session").startswith("no plan")


def test_what_nobody_used_for_the_retention_is_forgotten(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    log = evidence(tmp_path)
    workflow = Workflow(Ledger(), InMemorySaver(), APPROVERS, log, RUN_KEY)
    database = f"sqlite+aiosqlite:///{tmp_path / 'desk.db'}"
    desk = cast(Desk, SimpleNamespace(database=database))
    repair.forget(desk, workflow, log.log)  # before the first request
    run = workflow.propose(ACCRUAL)

    async def sessions(start: bool = False) -> int:
        async with DatabaseSessionService(database) as store:
            if start:
                await store.create_session(app_name=NAME, user_id=repair.ASKER)
            return len((await store.list_sessions(app_name=NAME)).sessions)

    def left() -> tuple[int, int, int]:
        words = len(list(log.log.kept.glob("*.json")))
        return asyncio.run(sessions()), len(workflow.proposed_in("example-session")), words

    asyncio.run(sessions(start=True))
    repair.forget(desk, workflow, log.log)
    assert left() == (1, 1, 1) and workflow.status(run) == "waiting"
    monkeypatch.setattr(repair, "RETENTION", timedelta(hours=-1))
    repair.forget(desk, workflow, log.log)
    assert left() == (0, 0, 0)


def test_a_reply_at_the_daily_cap_names_no_session_to_answer_in() -> None:
    capped = SimpleNamespace(ask=lambda *_: Handed("never kept", 1, "stopped", CAPPED))
    assert repair.ask(cast(Desk, capped), cast(Workflow, None), "Fix it.") == CAPPED


def test_a_plan_is_signed_with_the_prices_its_check_read() -> None:
    checked: list[Any] = []
    plans = repair.Kept(cast(Workflow, None), cast(Repairs, SimpleNamespace(check=checked.append)))
    lists = {"cars": CARS, "parts": [part | {"unit_cost": 77} for part in PARTS]}
    drafted = {
        key: v for key, v in planned([STARTER, TELL]).items() if key not in ("quote", "read")
    }
    quote = plans.check(drafted, lists.__getitem__)
    assert checked == [drafted | quote]
    assert quote["quote"] == {"starter motor": {"unit_cost": 77, "labour_hours": 2}}


def test_a_new_plan_replaces_the_unsigned_ones_past_one_whose_signature_was_cut_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workflow = Workflow(Ledger(), InMemorySaver(), APPROVERS, evidence(tmp_path), RUN_KEY)
    monkeypatch.setattr(repair, "LISTS", {"cars": lambda _: CARS, "parts": lambda _: PARTS})
    session = ACCRUAL["requester"]["session"]

    # Not today's price: what the desk handed in is what gets signed.
    dear = {"starter motor": {"unit_cost": 999, "labour_hours": 2}}

    def hand_in(day: str) -> str:
        made = planned([STARTER | {"date": day}, TELL]) | {"quote": dear}
        desk = SimpleNamespace(ask=lambda *_: Handed(session, 1, "answered", "Planned.", made))
        repair.ask(cast(Desk, desk), workflow, "Fix it.", session)
        run = workflow.proposed_in(session)[-1]
        assert workflow.asked(run)[0] == made
        return run

    cut = hand_in("2026-12-25")
    with monkeypatch.context() as down:
        down.setattr(workflow, "graph", SimpleNamespace(get_state=workflow.graph.get_state))
        with pytest.raises(AttributeError, match="invoke"):
            workflow.decide(cut, sign(KEY, "approver", *workflow.asked(cut)))
    replaced, last = hand_in("2026-12-28"), hand_in("2026-12-29")
    assert [workflow.status(r) for r in (cut, replaced, last)] == ["waiting", "rejected", "waiting"]
    assert workflow.decide(cut, sign(KEY, "approver", *workflow.asked(cut))) == "posted"


def landed(build: Build, folder: Path) -> Build:
    """A build of files landed as the real ones are, with the rows of the samples."""
    landing = folder / "landing"
    landing.mkdir()
    for fixture in FIXTURES.values():
        fixture(landing)
    query(
        build,
        f"copy erp_journal_lines_sample to '{landing / 'erp-journal-lines'}' (format parquet)",
    )
    return built(folder, "landed", landing, *UNTESTED)


MANAGER = "LEDGER_LAB_ERP_PASSWORD_FLEET_MANAGER"


def test_a_missing_setting_or_stack_ends_the_command_in_one_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def said() -> str:
        with pytest.raises(SystemExit) as ended, repair.plainly():
            repair.main([str(tmp_path), str(tmp_path / "lab.duckdb"), "show", "abc"])
        return str(ended.value)

    for name in (
        "LEDGER_LAB_HASH_KEY",
        MANAGER,
        "LEDGER_LAB_ERP_ADMIN_PASSWORD",
        "LEDGER_LAB_ERP_URL",
    ):
        monkeypatch.delenv(name, raising=False)
    assert said().startswith("LEDGER_LAB_HASH_KEY is unset") and "make desk" in said()
    monkeypatch.setenv("LEDGER_LAB_HASH_KEY", RUN_KEY.decode())
    assert said().startswith(f"{MANAGER} is unset")
    monkeypatch.setenv(MANAGER, "example")
    monkeypatch.setenv("LEDGER_LAB_ERP_URL", "http://127.0.0.1:9")

    def down(*_: Any, **__: Any) -> None:
        raise httpx.ConnectError("connection refused")

    monkeypatch.setattr(odoo.httpx, "post", down)
    assert said() == "the stack does not answer, run `make desk` again: connection refused"
    page = httpx.Response(502, text="<html>", request=httpx.Request("POST", "http://127.0.0.1:9"))
    monkeypatch.setattr(odoo.httpx, "post", lambda *_, **__: page)
    assert "502 Bad Gateway" in said()


def test_a_failed_model_call_ends_in_one_line_without_the_key() -> None:
    request = httpx2.Request("POST", "https://api.example")
    limited = anthropic.RateLimitError(
        "429 slow down", response=httpx2.Response(429, request=request), body=None
    )
    for error, line in (
        (anthropic.APIConnectionError(request=request), "did not complete"),
        (
            anthropic.BadRequestError(
                "no credit\nleft", response=httpx2.Response(400, request=request), body=None
            ),
            "^no credit$",
        ),
        (_AnthropicRateLimitError(limited), "^429 slow down$"),
        (duckdb.IOException("locked"), "^locked$"),
    ):
        with pytest.raises(SystemExit, match=line) as ended, repair.plainly():
            raise error from ValueError("Bearer sk-example")
        assert "sk-example" not in str(ended.value)
        assert ended.value.__suppress_context__ and ended.value.__cause__ is None


@pytest.mark.stack
def test_a_request_is_asked_back_planned_signed_and_carried_out(
    erp: odoo.Odoo,  # noqa: F811
    build: Build,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    folder, target = tmp_path / "desk", tmp_path / "models/target"
    shutil.copytree(landed(build, tmp_path).cwd / "target", target)
    shutil.copy(tmp_path / "ledger_lab.duckdb", target)

    def plan(*actions: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        return "finish_task", {"answer": "A new starter motor.", "actions": list(actions)}

    model = Script(
        ("read_list", {"name": "cars"}),
        ("ask_person", {"question": "Which Camry?"}),
        plan(ORDER | {"quantity": 2}, STARTER, TELL),
        plan(ORDER, STARTER, TELL | {"text": "Come at noon."}),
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

    logins: list[str] = []
    logged_in = odoo.Odoo.__init__

    def login(self: odoo.Odoo, name: str, *rest: str) -> None:
        logins.append(name)
        logged_in(self, name, *rest)

    monkeypatch.setattr(odoo.Odoo, "__init__", login)

    def command(*words: str) -> str:
        """With no ERP password but its own user's."""
        user = repair.SIGNER if words[0] == "sign" else repair.ASKER
        with monkeypatch.context() as own:
            for name in [n for n in os.environ if n.startswith("LEDGER_LAB_ERP_")]:
                if "PASSWORD" in name and name != identities.variable(user):
                    own.delenv(name)
            repair.main([str(folder), str(target / "ledger_lab.duckdb"), *words])
        return capsys.readouterr().out

    made_once = command("keys"), (folder / "key.pem").read_bytes()
    assert command("keys") != made_once[0] and (folder / "key.pem").read_bytes() == made_once[1]
    assert (folder / "key.pem").stat().st_mode & 0o777 == 0o600
    with stack_database(monkeypatch, "workflow_checkpoints"):
        asked = command("ask", f"The Camry won't start. {tmp_path.name}")
        assert asked.startswith("Which Camry?")
        session = asked.rpartition(" ")[2].strip().rstrip(")")
        dropped = command("ask", "Ben's.", "--session", session).partition("run ")[2].split()[0]
        assert command("reject", dropped) == "rejected\n"
        assert any("2 ordered, 1 missing" in answer for answer in model.answers())
        waits = command("ask", "No, any time.", "--session", session)
        run = waits.partition("run ")[2].split()[0]
        assert "Come at noon." in str(model._shown[-1].contents[-1])
        assert waits.startswith(f"{DRAFTED}\n(to answer, add --session {session})\nrun ")
        assert "cost for CAR-10: 490" in waits and made(erp, run) == NOTHING
        assert 'The checker objects: "CAR-01: It may be the battery."' in waits
        assert command("show", run) in waits
        assert set(logins) == {repair.ASKER}
        with pytest.raises(SystemExit, match="holds no Ed25519 key"):
            command("sign", run, str(folder / "approvers.json"))
        capsys.readouterr()
        shown = command("show", run)
        assert command("sign", run, str(folder / "key.pem")) == f"{shown}posted\n"
        for name, why in ((dropped, "is rejected"), (run, "is posted"), ("abc", "no run abc")):
            with pytest.raises(SystemExit, match=why):
                command("sign", name, str(folder / "key.pem"))
    assert made(erp, dropped) == NOTHING
    after = made(erp, run)
    assert (after["fleet"], after["purchase"], len(after["mail"])) == (["new"], ["purchase"], 1)
    records = FileLog(folder / "audit.log", folder / "kept").records()
    verify_links(records)
    decided = ["answer", "proposal", "approval"]
    assert [r["kind"] for r in records] == ["answer", *decided, *decided, "posting"]
    decisions = [(r["decision"], r["approver"]) for r in records if "decision" in r]
    assert decisions == [("withdrawn", repair.ASKER), ("approved", repair.SIGNER)]
    assert {r["agent"] for r in records if "agent" in r} == {AGENT}
    [data] = {json.dumps(r["data"]) for r in records if "data" in r}
    assert json.loads(data) == data_beside(target / "ledger_lab.duckdb")
    assert "nhtsa-recalls" in data and '"landed"' in data
