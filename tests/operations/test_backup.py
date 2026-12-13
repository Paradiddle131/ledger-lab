"""Backup and restore (`operations/backup.py`) on the stack: the audit log, the sessions database
and the ERP come back whole after a wipe (`make stack-test`)."""

import os
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import psycopg
import pytest
from langgraph.checkpoint.memory import InMemorySaver

from agent.model import Exchange
from agent.sessions import Sessions
from operations import backup
from tests.stack import compose, stack_database
from tests.workflow.test_engine import ACCRUAL, APPROVERS, Ledger, evidence
from workflow.engine import Workflow
from workflow.erp import odoo

PERSONA = "accountant-chicago"


@pytest.fixture
def libpq(monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    monkeypatch.setenv("LEDGER_LAB_ERP_URL", f"http://{compose('port', 'erp', '8069')}")
    with stack_database(monkeypatch, backup.SESSIONS) as schema:
        yield schema


@pytest.mark.stack
def test_a_wiped_audit_log_sessions_database_and_erp_come_back_from_their_backup(
    libpq: str, tmp_path: Path
) -> None:
    workflow = Workflow(Ledger(), InMemorySaver(), APPROVERS, evidence(tmp_path))
    workflow.propose(ACCRUAL)
    log = workflow.evidence.log
    store = Sessions.connect()
    store.create()
    session = store.start(PERSONA)
    store.add(session, PERSONA, Exchange(1, "asked", "answered"), datetime.now(UTC))
    store.connection.close()
    vendor = f"Backup drill {uuid.uuid4().hex[:8]}"
    odoo.admin().execute("res.partner", "create", {"name": vendor})
    records = log.records()

    backup.save(tmp_path / "backup", log)
    log.path.unlink()
    for path in log.kept.iterdir():
        path.unlink()
    backup.in_db(f'dropdb --force --username="$POSTGRES_USER" {backup.SESSIONS}')
    odoo.rpc("db", "drop", os.environ["LEDGER_LAB_ERP_MASTER_PASSWORD"], odoo.DATABASE)
    backup.restore(tmp_path / "backup", log)

    assert log.records() == records
    store = Sessions.connect()
    assert store.history(session, PERSONA) == (Exchange(1, "asked", "answered"),)
    store.connection.close()
    found = odoo.admin().execute("res.partner", "search", [("name", "=", vendor)])
    assert len(found) == 1
    with psycopg.connect(dbname="postgres", options="") as admin:
        (allowed,) = admin.execute(
            "select has_database_privilege('public', %s, 'connect')", [backup.SESSIONS]
        ).fetchone() or (None,)
    assert allowed is False
