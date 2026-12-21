"""Detection rules (`operations/detect.py`) over a workflow's audit log."""

from pathlib import Path

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from langgraph.checkpoint.memory import InMemorySaver

from agent import audit
from agent.audit import FileLog
from operations.detect import detect, rules
from tests.workflow.test_engine import ACCRUAL, KEY, RUN_KEY, Ledger, evidence
from workflow.approval import PAYLOAD_TYPE, Decision, _signed, seen, sign
from workflow.dsse import seal
from workflow.engine import Workflow

FIRST_WRITE = "An identity's first write"
INTRUDER = Ed25519PrivateKey.generate()
APPROVERS = {"approver": KEY.public_key(), "intruder": INTRUDER.public_key()}


def test_each_rule_carries_sigmas_fields() -> None:
    for rule in rules():
        assert {"title", "logsource", "level", "tags", "query"} <= set(rule)


def decide(workflow: Workflow, turn: int, approver: str = "approver", at: str = "") -> None:
    """A decision by `approver`: rejected when `at` is "rejected", else signed at `at` or now."""
    proposal = ACCRUAL | {"requester": ACCRUAL["requester"] | {"turn": turn}}
    run = workflow.propose(proposal)
    if at == "rejected":
        workflow.decide(run, Decision(approver, False))
        return
    key = KEY if approver == "approver" else INTRUDER
    asked, salt = workflow.asked(run)
    decision = sign(key, approver, asked, salt)
    if at:
        signature = seal(key, PAYLOAD_TYPE, _signed(approver, at, audit.seal(salt, asked)))
        decision = Decision(approver, True, at, seen(proposal), signature)
    workflow.decide(run, decision)


def last(log: Path) -> int:
    return FileLog(log, log.with_name("kept")).records()[-1]["seq"]


def test_a_first_write_fires_and_a_known_writer_stays_silent(tmp_path: Path) -> None:
    workflow = Workflow(Ledger(), InMemorySaver(), APPROVERS, evidence(tmp_path), RUN_KEY)
    log = tmp_path / "audit.log"
    decide(workflow, 1)
    read = last(log)
    decide(workflow, 2)
    decide(workflow, 3, "intruder", "rejected")  # a rejection writes nothing to the books
    assert detect(log, read) == {FIRST_WRITE: []}

    decide(workflow, 4, "intruder", "2020-01-01T00:00:00.000000Z")  # backdated by its signer
    [hit] = detect(log, read)[FIRST_WRITE]
    assert hit == {"identity": "intruder", "seq": last(log) - 1}
    assert detect(log, last(log)) == {FIRST_WRITE: []}


def test_a_log_without_every_records_fields_is_read(tmp_path: Path) -> None:
    log = tmp_path / "log.jsonl"
    log.write_text('{"seq": 0, "kind": "proposal", "agent": "proposer"}\n')
    assert detect(log) == {FIRST_WRITE: [{"identity": "proposer", "seq": 0}]}
