"""Evidence (`workflow/evidence.py`): an approval rebuilds from the audit log alone, and a run
whose record is not written does not post."""

from pathlib import Path
from typing import Any

import pytest
from langgraph.checkpoint.memory import InMemorySaver

from tests.workflow.test_engine import ACCRUAL, APPROVERS, KEY, Ledger, evidence
from workflow.approval import Decision, Refused, sign
from workflow.engine import Workflow
from workflow.evidence import rebuild


@pytest.fixture
def ledger() -> Ledger:
    return Ledger()


@pytest.fixture
def workflow(ledger: Ledger, tmp_path: Path) -> Workflow:
    return Workflow(ledger, InMemorySaver(), APPROVERS, evidence(tmp_path))


def test_an_approval_rebuilds_from_its_record_alone(workflow: Workflow, ledger: Ledger) -> None:
    run = workflow.propose(ACCRUAL)
    approval = sign(KEY, "approver", ACCRUAL)
    assert workflow.decide(run, approval) == "posted"
    log = workflow.evidence.log
    records = log.records()
    assert [(r["kind"], r.get("posting")) for r in records] == [
        ("proposal", None),
        ("approval", ledger.posted[0]),
    ]
    assert rebuild(log, APPROVERS, 1) == (ACCRUAL, approval)


def test_a_run_whose_record_is_not_written_does_not_post(
    workflow: Workflow, ledger: Ledger, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = workflow.propose(ACCRUAL)

    def refuse(body: Any, kept: Any) -> None:
        raise OSError("the disk is full")

    monkeypatch.setattr(workflow.evidence.log, "append", refuse)
    with pytest.raises(OSError, match="disk"):
        workflow.decide(run, sign(KEY, "approver", ACCRUAL))
    assert (workflow.status(run), ledger.posted) == ("waiting", [])


@pytest.mark.parametrize(("approved", "status"), [(True, "posted"), (False, None)])
def test_a_run_stopped_after_its_record_keeps_that_decision(
    workflow: Workflow, approved: bool, status: str | None
) -> None:
    run = workflow.propose(ACCRUAL)
    state = workflow.graph.get_state(workflow._config(run)).values
    approval = sign(KEY, "approver", ACCRUAL)
    workflow.evidence.decided(state["evidence"], ACCRUAL, approval, state["draft"])
    decision = approval if approved else Decision("approver", False)
    if status is None:
        with pytest.raises(Refused, match="already recorded"):
            workflow.decide(run, decision)
    else:
        assert workflow.decide(run, decision) == status
    assert [r["kind"] for r in workflow.evidence.log.records()] == ["proposal", "approval"]
