"""Evidence (`workflow/evidence.py`): an approval rebuilds from the audit log alone, and a run
whose record is not written does not post."""

import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from langgraph.checkpoint.memory import InMemorySaver

from agent.audit import verify_links
from tests.workflow.test_engine import ACCRUAL, APPROVERS, KEY, RUN_KEY, Ledger, evidence
from workflow.approval import Decision, Refused, sign
from workflow.engine import Workflow
from workflow.evidence import rebuild
from workflow.outcome import Outcome

AUDITOR = Ed25519PrivateKey.generate()


@pytest.fixture
def ledger() -> Ledger:
    return Ledger()


@pytest.fixture
def workflow(ledger: Ledger, tmp_path: Path) -> Workflow:
    approvers = APPROVERS | {"auditor": AUDITOR.public_key()}
    return Workflow(ledger, InMemorySaver(), approvers, evidence(tmp_path), RUN_KEY)


def test_an_approval_rebuilds_from_its_record_alone(workflow: Workflow, ledger: Ledger) -> None:
    run = workflow.propose(ACCRUAL)
    approval = sign(KEY, "approver", *workflow.asked(run))
    assert workflow.decide(run, approval) == "posted"
    log = workflow.evidence.log
    records = log.records()
    assert [(r["kind"], r.get("posting") or r.get("entry")) for r in records] == [
        ("proposal", None),
        ("approval", ledger.posted[0]),
        ("posting", ledger.posted[0]),
    ]
    verify_links(records)
    assert rebuild(log, APPROVERS, 1) == (ACCRUAL, approval)
    run = workflow.propose(ACCRUAL | {"amount": "9.99"})
    forged = sign(Ed25519PrivateKey.generate(), "approver", *workflow.asked(run))
    state = workflow.graph.get_state(workflow._config(run)).values
    workflow.evidence.decided(state["evidence"], state["proposal"], forged, state["draft"])
    with pytest.raises(Refused, match="signature"):
        rebuild(log, APPROVERS, 4)
    for position in (0, -1, 2, 5):
        with pytest.raises(Refused, match="no approval"):
            rebuild(log, APPROVERS, position)


def test_a_run_whose_record_is_not_written_does_not_post(
    workflow: Workflow, ledger: Ledger, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = workflow.propose(ACCRUAL)

    def refuse(body: Any, kept: Any) -> None:
        raise OSError("the disk is full")

    monkeypatch.setattr(workflow.evidence.log, "append", refuse)
    with pytest.raises(OSError, match="disk"):
        workflow.decide(run, sign(KEY, "approver", *workflow.asked(run)))
    assert (workflow.status(run), ledger.posted) == ("waiting", [])


@pytest.mark.parametrize("then", ["same", "rejected", "other-approver"])
def test_a_run_stopped_after_its_record_keeps_that_decision(workflow: Workflow, then: str) -> None:
    run = workflow.propose(ACCRUAL)
    state = workflow.graph.get_state(workflow._config(run)).values
    approval = sign(KEY, "approver", *workflow.asked(run))
    workflow.evidence.decided(state["evidence"], ACCRUAL, approval, state["draft"])
    decision = {
        "same": approval,
        "rejected": Decision("approver", False),
        "other-approver": sign(AUDITOR, "auditor", *workflow.asked(run)),
    }[then]
    status = "posted" if then == "same" else None
    if status is None:
        with pytest.raises(Refused, match="already recorded"):
            workflow.decide(run, decision)
    else:
        assert workflow.decide(run, decision) == status
    kinds = ["proposal", "approval", "posting"] if then == "same" else ["proposal", "approval"]
    assert [r["kind"] for r in workflow.evidence.log.records()] == kinds


def test_two_decisions_at_once_record_and_apply_one(
    workflow: Workflow, ledger: Ledger, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = workflow.propose(ACCRUAL)
    log = workflow.evidence.log
    read = log.records

    def slow() -> list[dict[str, Any]]:  # widens the window between reading and writing
        time.sleep(0.3)
        return read()

    monkeypatch.setattr(log, "records", slow)
    decisions = [sign(KEY, "approver", *workflow.asked(run)), Decision("approver", False)]
    with ThreadPoolExecutor(2) as pool:
        outcomes = [
            f.exception() or f.result()
            for f in [pool.submit(workflow.decide, run, d) for d in decisions]
        ]
    decided = [r["decision"] for r in read() if r["kind"] == "approval"]
    assert len(decided) == 1
    assert ledger.posted == ([run] if decided == ["approved"] else [])
    assert sum(isinstance(o, ValueError) for o in outcomes) == 1


@pytest.mark.parametrize("taken", [False, True], ids=["empty", "position-taken"])
def test_a_log_without_the_runs_proposal_is_refused_at_every_step(
    tmp_path: Path, taken: bool
) -> None:
    ledger, saver = Ledger(fail_posts=1), InMemorySaver()
    folders = tmp_path / "own", tmp_path / "other"
    for folder in folders:
        folder.mkdir()
    own, other = (Workflow(ledger, saver, APPROVERS, evidence(f), RUN_KEY) for f in folders)
    if taken:
        elsewhere = Workflow(Ledger(), InMemorySaver(), APPROVERS, other.evidence, RUN_KEY)
        signed = elsewhere.propose(ACCRUAL | {"amount": "9.99"})
        elsewhere.decide(signed, sign(KEY, "approver", *elsewhere.asked(signed)))
    before = other.evidence.log.records()
    run = own.propose(ACCRUAL)
    approval = sign(KEY, "approver", *own.asked(run))
    with pytest.raises(Refused, match="audit log"):
        other.decide(run, approval)
    with pytest.raises(Refused, match="audit log"):
        other.withdraw(run)
    with pytest.raises(Refused, match="audit log"):  # it would leave both plans open to signing
        other.propose(ACCRUAL | {"amount": "7.77"})
    assert own.proposed_in(ACCRUAL["requester"]["session"]) == [run]
    assert (own.status(run), ledger.posted) == ("waiting", [])
    with pytest.raises(TimeoutError):
        own.decide(run, approval)
    with pytest.raises(Refused, match="audit log"):
        other.resume(run)
    assert (own.status(run), ledger.posted) == ("stopped", [run])
    assert own.resume(run) == "posted"
    with pytest.raises(Refused, match="audit log"):
        other.checked(run, Outcome({"posted": True}, {}))
    assert other.evidence.log.records() == before
