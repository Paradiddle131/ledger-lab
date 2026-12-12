"""Detection rules (`operations/detect.py`) over a workflow's audit log."""

from pathlib import Path

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from langgraph.checkpoint.memory import InMemorySaver

from operations.detect import detect, rules
from tests.workflow.test_engine import ACCRUAL, KEY, Ledger, evidence
from workflow.approval import now, sign
from workflow.engine import Workflow

FIRST_WRITE = "An identity's first write"
INTRUDER = Ed25519PrivateKey.generate()


def test_each_rule_carries_sigmas_fields() -> None:
    for rule in rules():
        assert {"title", "id", "logsource", "level", "tags", "query"} <= set(rule)


def approve(workflow: Workflow, turn: int, approver: str = "approver") -> None:
    proposal = ACCRUAL | {"requester": ACCRUAL["requester"] | {"turn": turn}}
    key = KEY if approver == "approver" else INTRUDER
    workflow.decide(workflow.propose(proposal), sign(key, approver, proposal))


def test_a_first_write_fires_and_a_known_writer_stays_silent(tmp_path: Path) -> None:
    approvers = {"approver": KEY.public_key(), "intruder": INTRUDER.public_key()}
    workflow = Workflow(Ledger(), InMemorySaver(), approvers, evidence(tmp_path))
    log = tmp_path / "audit.log"
    approve(workflow, 1)
    since = now()
    approve(workflow, 2)
    assert detect(log, since) == {FIRST_WRITE: []}

    approve(workflow, 3, "intruder")
    [hit] = detect(log, since)[FIRST_WRITE]
    assert hit["identity"] == "intruder"


def test_an_empty_or_missing_log_has_no_hits(tmp_path: Path) -> None:
    assert detect(tmp_path / "none.log", now()) == {FIRST_WRITE: []}
