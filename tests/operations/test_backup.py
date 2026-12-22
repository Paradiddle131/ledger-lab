"""Backup and restore (`operations/backup.py`) on the stack: the audit log, the sessions database
and the ERP come back whole after a wipe (`make stack-test`)."""

import os
import stat
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import psycopg
import pytest
from langgraph.checkpoint.memory import InMemorySaver

from agent.audit import FileLog
from agent.model import Exchange
from agent.sessions import Sessions
from operations import backup
from tests.stack import compose, stack_database
from tests.workflow.test_engine import ACCRUAL, APPROVERS, RUN_KEY, Ledger, evidence
from workflow.engine import Workflow
from workflow.erp import fleet, identities, odoo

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
    workflow = Workflow(Ledger(), InMemorySaver(), APPROVERS, evidence(tmp_path), RUN_KEY)
    workflow.propose(ACCRUAL)
    log = workflow.evidence.log
    store = Sessions.connect()
    store.create()
    session = store.start(PERSONA)
    store.add(session, PERSONA, Exchange(1, "asked", "answered"), datetime.now(UTC))
    store.connection.close()
    vendor = f"Backup drill {uuid.uuid4().hex[:8]}"
    odoo.admin().execute("res.partner", "create", {"name": vendor})
    records, kept = log.records(), sorted(os.listdir(log.kept))

    backup.save(tmp_path / "backup", log)
    log.path.unlink()
    for path in log.kept.iterdir():
        path.unlink()
    backup.in_db(f'dropdb --force --username="$POSTGRES_USER" {backup.SESSIONS}')
    for database in backup.ERP:
        odoo.rpc("db", "drop", os.environ["LEDGER_LAB_ERP_MASTER_PASSWORD"], database)
    backup.restore(tmp_path / "backup", log)

    assert log.records() == records
    assert sorted(os.listdir(log.kept)) == kept
    assert stat.S_IMODE(log.kept.stat().st_mode) == 0o700
    store = Sessions.connect()
    assert store.history(session, PERSONA) == (Exchange(1, "asked", "answered"),)
    store.connection.close()
    found = odoo.admin().execute("res.partner", "search", [("name", "=", vendor)])
    assert len(found) == 1
    assert len(fleet.cars(identities.as_persona("fleet-manager"))) == 10
    with psycopg.connect(dbname="postgres", options="") as admin:
        (allowed,) = admin.execute(
            "select has_database_privilege('public', %s, 'connect')", [backup.SESSIONS]
        ).fetchone() or (None,)
    assert allowed is False


@pytest.mark.stack
def test_a_backup_that_is_not_whole_is_refused_before_anything_is_wiped(
    libpq: str, tmp_path: Path
) -> None:
    folder = tmp_path / "backup"
    folder.mkdir()
    (folder / "log.jsonl").write_text("")
    log = FileLog(tmp_path / "audit.log", tmp_path / "kept")
    with pytest.raises(FileNotFoundError, match="erp.zip"):
        backup.restore(folder, log)
    assert odoo.DATABASE in odoo.rpc("db", "list")
