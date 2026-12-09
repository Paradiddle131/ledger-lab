"""The approval workflow (`workflow/engine.py`): nothing posts before an approval, and a run
is keyed by its inputs. The restart tests run on the stack (`make stack-test`)."""

import os
import signal
import subprocess
import sys
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

import psycopg
import pytest
from langgraph.checkpoint.memory import InMemorySaver

from tests.stack import stack_database
from workflow.engine import Decision, Workflow

REPO = Path(__file__).resolve().parents[2]
ACCRUAL = {"kind": "accrual", "requester": "agent", "amount": "1250.00", "account": "2100"}


class Ledger:
    def __init__(self, fail_posts: int = 0) -> None:
        self.drafts: dict[str, Mapping[str, Any]] = {}
        self.posted: list[str] = []
        self.fail_posts = fail_posts

    def draft(self, run: str, proposal: Mapping[str, Any]) -> str:
        self.drafts.setdefault(run, proposal)
        return run

    def post(self, draft: str) -> None:
        if self.fail_posts:
            self.fail_posts -= 1
            raise ConnectionError("the ERP is down")
        self.posted.append(draft)


@pytest.fixture
def ledger() -> Ledger:
    return Ledger()


@pytest.fixture
def workflow(ledger: Ledger) -> Workflow:
    return Workflow(ledger, InMemorySaver())


def test_a_proposal_drafts_once_and_waits(workflow: Workflow, ledger: Ledger) -> None:
    run = workflow.propose(ACCRUAL)
    assert workflow.propose(dict(reversed(ACCRUAL.items()))) == run
    assert workflow.status(run) == "waiting"
    assert list(ledger.drafts) == [run]
    assert ledger.posted == []


def test_an_approved_proposal_posts_once(workflow: Workflow, ledger: Ledger) -> None:
    run = workflow.propose(ACCRUAL)
    assert workflow.decide(run, Decision("approver", approved=True)) == "posted"
    with pytest.raises(ValueError, match="not waiting"):
        workflow.decide(run, Decision("approver", approved=True))
    workflow.propose(ACCRUAL)
    assert ledger.posted == [run]


def test_a_rejected_proposal_posts_nothing(workflow: Workflow, ledger: Ledger) -> None:
    run = workflow.propose(ACCRUAL)
    assert workflow.decide(run, Decision("approver", approved=False)) == "rejected"
    workflow.propose(ACCRUAL)
    assert ledger.posted == []


def test_a_failed_post_stops_the_run_and_the_same_inputs_continue_it() -> None:
    ledger = Ledger(fail_posts=1)
    workflow = Workflow(ledger, InMemorySaver())
    run = workflow.propose(ACCRUAL)
    with pytest.raises(ConnectionError):
        workflow.decide(run, Decision("approver", approved=True))
    assert workflow.status(run) == "stopped"
    workflow.propose(ACCRUAL)
    assert (workflow.status(run), ledger.posted) == ("posted", [run])


def test_an_unknown_run_has_no_status(workflow: Workflow) -> None:
    with pytest.raises(KeyError):
        workflow.status("none")


# The stack's stand-in ERP: one draft per run, kept beside the checkpoints.
KILLED = """
import sys, time
from tests.workflow.test_engine import ACCRUAL, StackLedger
from workflow.engine import Workflow

class Stalling(StackLedger):
    def draft(self, run, proposal):
        ref = super().draft(run, proposal)
        print(ref, flush=True)
        time.sleep(600)

with Workflow.connect(Stalling()) as workflow:
    workflow.propose(ACCRUAL)
"""


class StackLedger:
    def __init__(self) -> None:
        self.connection = psycopg.connect(autocommit=True)
        self.connection.execute(
            "create table if not exists erp_draft (run text primary key, posted boolean not null)"
        )

    def draft(self, run: str, proposal: Mapping[str, Any]) -> str:
        self.connection.execute(
            "insert into erp_draft values (%s, false) on conflict do nothing", (run,)
        )
        return run

    def post(self, draft: str) -> None:
        self.connection.execute("update erp_draft set posted = true where run = %s", (draft,))

    def rows(self) -> list[tuple[Any, ...]]:
        return self.connection.execute("select run, posted from erp_draft").fetchall()


@pytest.fixture
def stack_ledger(monkeypatch: pytest.MonkeyPatch) -> Iterator[StackLedger]:
    with stack_database(monkeypatch, "workflow_checkpoints"):
        ledger = StackLedger()
        yield ledger
        ledger.connection.close()


@pytest.mark.stack
def test_a_run_killed_mid_draft_resumes_at_the_approval_with_one_draft(
    stack_ledger: StackLedger,
) -> None:
    killed = subprocess.Popen(  # noqa: S603
        [sys.executable, "-c", KILLED], cwd=REPO, stdout=subprocess.PIPE, text=True, env=os.environ
    )
    assert killed.stdout is not None
    drafted = killed.stdout.readline().strip()
    os.kill(killed.pid, signal.SIGKILL)
    killed.wait()

    with Workflow.connect(stack_ledger) as workflow:
        run = workflow.propose(ACCRUAL)
        assert (run, workflow.status(run)) == (drafted, "waiting")
        assert workflow.decide(run, Decision("approver", approved=True)) == "posted"
        workflow.propose(ACCRUAL)
    assert stack_ledger.rows() == [(run, True)]
