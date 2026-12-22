"""The repair desk from a request to the ERP (`workflow/repair.py`)."""

from collections.abc import Callable
from datetime import date
from pathlib import Path
from typing import Any

import duckdb
import pytest
from langgraph.checkpoint.memory import InMemorySaver

from agent.ask import Audit
from agent.audit import FileLog, verify_links
from tests.workflow.test_desk import Script
from tests.workflow.test_engine import KEY, RUN_KEY
from tests.workflow.test_fleet import erp  # noqa: F401 - the ERP fixture
from tests.workflow.test_repair import NOTHING, ORDER, SIGNERS, STARTER, TELL, TODAY, made
from workflow import repair
from workflow.desk import AGENT, Desk
from workflow.engine import Workflow
from workflow.erp import identities, odoo
from workflow.evidence import Evidence
from workflow.proposals.repair import Repairs

AsPersona = Callable[[str], duckdb.DuckDBPyConnection]


def test_a_recall_covers_the_car_it_names_and_no_other(as_persona: AsPersona) -> None:
    covers = repair.covering(as_persona)
    assert covers("25V900000", "NORTH-STAR", "E300", 2024)
    assert not covers("25V900000", "NORTH-STAR", "E300", 1999)
    assert not covers("25V900000", "O'NORTH", "E300", 2024)


@pytest.mark.stack
def test_a_request_is_asked_back_planned_signed_and_carried_out(
    erp: odoo.Odoo,  # noqa: F811
    as_persona: AsPersona,
    audit: Audit,
    tmp_path: Path,
) -> None:
    assert isinstance(audit.log, FileLog)
    evidence = Evidence(audit.log, "c" * 40, AGENT)
    approver = identities.as_persona(repair.SIGNER)
    ledger = Repairs(erp, approver, repair.covering(as_persona), lambda: TODAY)
    workflow = Workflow(ledger, InMemorySaver(), SIGNERS, evidence, RUN_KEY)
    planned: dict[str, Any] = {"answer": "A new starter motor.", "actions": [ORDER, STARTER, TELL]}
    desk = Desk(
        as_persona=as_persona,
        audit=audit,
        lists=repair.LISTS,
        model=Script(
            ("read_list", {"name": "cars"}),
            ("ask_person", {"question": "Which Camry?"}),
            ("finish_task", planned),
        ),
        database=f"sqlite+aiosqlite:///{tmp_path / 'desk.db'}",
        today=lambda: date(2026, 12, 22),
    )
    asked = repair.ask(desk, workflow, f"The Camry won't start. {tmp_path.name}")
    assert asked.startswith("Which Camry?")
    session = asked.rpartition(" ")[2].rstrip(")")
    waits = repair.ask(desk, workflow, "Ben's.", session)
    run = waits.partition("run ")[2].split()[0]
    assert 'told "Ben\'s."' in waits and "cost for CAR-10: 490" in waits
    assert made(erp, run) == NOTHING
    assert repair.signed(workflow, run, KEY) == "posted"
    after = made(erp, run)
    assert (after["fleet"], after["purchase"], len(after["mail"])) == (["new"], ["purchase"], 1)
    records = audit.log.records()
    verify_links(records)
    assert [r["kind"] for r in records] == ["answer", "answer", "proposal", "approval", "posting"]
    assert {r["agent"] for r in records if "agent" in r} == {AGENT}
