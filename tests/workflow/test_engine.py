"""The approval workflow (`workflow/engine.py`): nothing posts before an approval, and a run
is keyed by its inputs. The kill tests run on the stack (`make stack-test`)."""

import contextlib
import hashlib
import json
import os
import signal
import subprocess
import sys
import threading
from collections.abc import Iterator, Mapping
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import psycopg
import pytest
import rfc8785
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from langgraph.checkpoint.memory import InMemorySaver

from agent.audit import FileLog, LinkBroken, verify_links
from ingest.individuals import KEY_VARIABLE, person_hasher
from tests.stack import stack_database
from workflow import desk
from workflow.approval import Decision, Refused, seen, sign
from workflow.engine import Workflow
from workflow.evidence import Evidence

REPO = Path(__file__).resolve().parents[2]
KEY = Ed25519PrivateKey.generate()
APPROVERS = {"approver": KEY.public_key()}
RUN_KEY = b"an-invented-run-key-of-32-bytes!"
RELEASE = "c" * 40
ACCRUAL = {
    "kind": "accrual",
    "requester": {"persona": "accountant-chicago", "session": "example-session", "turn": 1},
    "amount": "1250.00",
    "account": "2100",
}


def evidence(folder: Path) -> Evidence:
    return Evidence(FileLog(folder / "audit.log", folder / "kept"), RELEASE)


class Ledger:
    def __init__(self, fail_posts: int = 0) -> None:
        self.drafted: list[str] = []
        self.posted: list[str] = []
        self.fail_posts = fail_posts
        self.restated: dict[str, Any] = {}

    def draft(self, run: str, proposal: Mapping[str, Any]) -> str:
        self.drafted.append(run)
        return run

    def rebuild(self, asked: Mapping[str, Any], draft: str) -> dict[str, Any]:
        return dict(asked) | self.restated

    def post(self, draft: str) -> None:
        self.posted.append(draft)
        if len(self.posted) <= self.fail_posts:
            raise TimeoutError("the ERP did not answer")


@pytest.fixture
def ledger() -> Ledger:
    return Ledger()


@pytest.fixture
def workflow(ledger: Ledger, tmp_path: Path) -> Workflow:
    return Workflow(ledger, InMemorySaver(), APPROVERS, evidence(tmp_path), RUN_KEY)


def test_a_proposal_drafts_once_and_waits(workflow: Workflow, ledger: Ledger) -> None:
    run = workflow.propose(ACCRUAL)
    assert workflow.propose(dict(reversed(ACCRUAL.items()))) == run
    assert workflow.status(run) == "waiting"
    assert (ledger.drafted, ledger.posted) == ([run], [])


def test_one_proposal_made_twice_at_once_drafts_once(
    workflow: Workflow, ledger: Ledger, monkeypatch: pytest.MonkeyPatch
) -> None:
    both, drafted = threading.Barrier(2), ledger.draft

    def slow(run: str, proposal: Mapping[str, Any]) -> str:
        with contextlib.suppress(threading.BrokenBarrierError):
            both.wait(timeout=1)  # filled only when both draft
        return drafted(run, proposal)

    monkeypatch.setattr(ledger, "draft", slow)
    with ThreadPoolExecutor(2) as pool:
        first, second = pool.map(workflow.propose, [ACCRUAL, ACCRUAL])
    assert first == second and ledger.drafted == [first]


def test_a_runs_names_hold_no_bare_hash_of_its_proposal(ledger: Ledger, tmp_path: Path) -> None:
    """The ledger drafts the ERP ref from `run`."""
    saver = InMemorySaver()
    workflow = Workflow(ledger, saver, APPROVERS, evidence(tmp_path), RUN_KEY)
    run = workflow.propose(ACCRUAL)
    again = Workflow(ledger, saver, APPROVERS, evidence(tmp_path), RUN_KEY)
    assert again.propose(ACCRUAL) == run
    assert again.decide(run, sign(KEY, "approver", *again.asked(run))) == "posted"
    bare = seen(ACCRUAL)
    locks = os.listdir(tmp_path / "audit.log.turns")
    threads = {c.config.get("configurable", {}).get("thread_id") for c in saver.list(None)}
    assert (ledger.drafted, threads, len(locks)) == ([run], {run}, 1)
    assert bare not in run and hashlib.sha256(f"run {bare}".encode()).hexdigest() not in locks
    other = Workflow(Ledger(), InMemorySaver(), APPROVERS, evidence(tmp_path), b"o" * 32)
    assert other.propose(ACCRUAL) != run


def test_no_hashed_name_gives_a_runs_id(workflow: Workflow) -> None:
    """One key hashes both, but no UTF-8 name holds the label's 0xff."""
    run = workflow.propose(ACCRUAL)
    hashed = person_hasher({KEY_VARIABLE: RUN_KEY.decode()})
    named = (prefix + rfc8785.dumps(ACCRUAL).decode() for prefix in ("run\0", "run", ""))
    assert all(hashed(name) != f"person:{run}" for name in named)


@pytest.mark.parametrize(("approved", "status"), [(True, "posted"), (False, "rejected")])
def test_a_decided_run_takes_no_second_decision_or_proposal(
    workflow: Workflow, ledger: Ledger, approved: bool, status: str
) -> None:
    run = workflow.propose(ACCRUAL)
    assert (
        workflow.decide(
            run,
            sign(KEY, "approver", *workflow.asked(run))
            if approved
            else Decision("approver", False),
        )
        == status
    )
    assert workflow.propose(ACCRUAL) == run
    with pytest.raises(ValueError, match="not waiting"):
        workflow.decide(run, sign(KEY, "approver", *workflow.asked(run)))
    assert workflow.status(run) == status
    assert (ledger.drafted, ledger.posted) == ([run], [run] if approved else [])


def test_a_post_that_failed_is_not_retried_by_proposing_again(tmp_path: Path) -> None:
    ledger = Ledger(fail_posts=1)
    workflow = Workflow(ledger, InMemorySaver(), APPROVERS, evidence(tmp_path), RUN_KEY)
    run = workflow.propose(ACCRUAL)
    with pytest.raises(TimeoutError):
        workflow.decide(run, sign(KEY, "approver", *workflow.asked(run)))
    workflow.propose(ACCRUAL)
    assert (workflow.status(run), ledger.posted) == ("stopped", [run])


def test_an_approval_whose_books_moved_is_refused_and_the_run_waits_on(
    workflow: Workflow, ledger: Ledger
) -> None:
    run = workflow.propose(ACCRUAL)
    ledger.restated = {"amount": "1300.00"}
    with pytest.raises(Refused, match="changed after the proposal"):
        workflow.decide(run, sign(KEY, "approver", *workflow.asked(run)))
    assert (workflow.status(run), ledger.posted) == ("waiting", [])
    assert workflow.decide(run, Decision("approver", False)) == "rejected"


def test_books_that_move_between_the_signature_and_the_posting_stop_the_run(
    ledger: Ledger, tmp_path: Path
) -> None:
    class Moving(Evidence):
        def decided(self, *args: Any, **named: Any) -> None:
            super().decided(*args, **named)
            ledger.restated = {"amount": "1300.00"}

    log = Moving(evidence(tmp_path).log, RELEASE)
    workflow = Workflow(ledger, InMemorySaver(), APPROVERS, log, RUN_KEY)
    run = workflow.propose(ACCRUAL)
    with pytest.raises(Refused, match="changed after the proposal"):
        workflow.decide(run, sign(KEY, "approver", *workflow.asked(run)))
    assert (workflow.status(run), ledger.posted) == ("stopped", [])


def test_a_forged_approval_kept_in_a_stopped_run_does_not_post(tmp_path: Path) -> None:
    class Down(Ledger):
        def post(self, draft: str) -> None:
            raise ConnectionError("the ERP is down")

    saver, log, ledger = InMemorySaver(), evidence(tmp_path), Ledger()
    down = Workflow(Down(), saver, APPROVERS, log, RUN_KEY)
    run = down.propose(ACCRUAL)
    other = Ed25519PrivateKey.generate()
    forger = Workflow(Down(), saver, {"approver": other.public_key()}, log, RUN_KEY)
    with pytest.raises(ConnectionError):
        forger.decide(run, sign(other, "approver", *forger.asked(run)))
    workflow = Workflow(ledger, saver, APPROVERS, log, RUN_KEY)
    with pytest.raises(Refused, match="signature"):
        workflow.resume(run)
    assert (workflow.status(run), ledger.posted) == ("stopped", [])


def test_a_proposal_swapped_after_it_was_shown_is_neither_shown_nor_signed(
    ledger: Ledger, tmp_path: Path
) -> None:
    saver = InMemorySaver()
    workflow = Workflow(ledger, saver, APPROVERS, evidence(tmp_path), RUN_KEY)
    run = workflow.propose(ACCRUAL)
    _, salt = workflow.asked(run)
    swapped = ACCRUAL | {"amount": "999999.00"}
    for blob in saver.blobs:
        if blob[2] == "proposal":
            saver.blobs[blob] = saver.serde.dumps_typed(swapped)
    with pytest.raises(Refused, match="named after"):
        workflow.asked(run)
    with pytest.raises(Refused, match="named after"):
        workflow.decide(run, sign(KEY, "approver", swapped, salt))
    assert (workflow.status(run), ledger.posted) == ("waiting", [])


def test_an_approval_copied_to_another_run_does_not_post_again(tmp_path: Path) -> None:
    ledger, saver = Ledger(fail_posts=1), InMemorySaver()
    workflow = Workflow(ledger, saver, APPROVERS, evidence(tmp_path), RUN_KEY)
    run = workflow.propose(ACCRUAL)
    with pytest.raises(TimeoutError):
        workflow.decide(run, sign(KEY, "approver", *workflow.asked(run)))
    copy = "b" * 64
    saver.storage[copy] = saver.storage[run]
    tables: list[dict[Any, Any]] = [saver.blobs, saver.writes]
    for kept in tables:
        kept.update({(copy, *key[1:]): value for key, value in kept.items() if key[0] == run})
    assert workflow.status(copy) == "stopped"
    with pytest.raises(Refused, match="named after"):
        workflow.resume(copy)
    assert ledger.posted == [run]
    assert workflow.resume(run) == "posted"


@pytest.mark.parametrize(
    "to", ["entry", "copied-proposal", "copied-approval", "signed", "taken-back"]
)
def test_a_stopped_run_pointed_elsewhere_does_not_post(tmp_path: Path, to: str) -> None:
    """At another entry, a copy of its proposal and approval or of the approval alone, or another
    run, signed or withdrawn; its genuine signature still verifies."""
    ledger, saver, log = Ledger(fail_posts=2), InMemorySaver(), evidence(tmp_path)
    workflow = Workflow(ledger, saver, APPROVERS, log, RUN_KEY)
    run, other = (workflow.propose(ACCRUAL | {"amount": n}) for n in ("1.00", "2.00"))
    proposal, salt = workflow.asked(run)
    approval = sign(KEY, "approver", proposal, salt)
    with pytest.raises(TimeoutError):
        workflow.decide(run, approval)
    named = workflow.graph.get_state(workflow._config(run)).values["evidence"]
    draft: str | None = "another-entry"
    if to == "copied-proposal":
        kept = json.loads((log.log.kept / "0.json").read_text())
        body = {k: v for k, v in log.log.records()[0].items() if k not in ("seq", "prev", "digest")}
        again = log.log.append(body, {path: tuple(sealed) for path, sealed in kept.items()})
        named |= {"seq": again["seq"], "digest": again["digest"]}
        with pytest.raises(LinkBroken, match="copy of an earlier proposal"):
            verify_links(log.log.records())
    if to == "copied-approval":
        named |= {"seq": 1}
    if to.startswith("copied"):
        log.decided(named, proposal, approval, draft)
    if to in ("signed", "taken-back"):
        named = workflow.graph.get_state(workflow._config(other)).values["evidence"]
        named, draft = named | {"salt": salt}, other
    if to == "signed":
        with pytest.raises(TimeoutError):
            workflow.decide(other, sign(KEY, "approver", *workflow.asked(other)))
    if to == "taken-back":
        workflow.withdraw(other)
        draft = None
    for blob in saver.blobs:
        if blob[0] == run and blob[2] in ("evidence", "draft"):
            value = named if blob[2] == "evidence" else draft
            saver.blobs[blob] = saver.serde.dumps_typed(value)
    before = list(ledger.posted)
    with pytest.raises(Refused, match="one approval of this proposal"):
        workflow.resume(run)
    assert ledger.posted == before


def test_a_long_conversation_reads_its_log_once_for_each_proposal(
    workflow: Workflow, monkeypatch: pytest.MonkeyPatch
) -> None:
    log = workflow.evidence.log
    reads, read = [], log.records
    monkeypatch.setattr(log, "records", lambda: reads.append(1) or read())
    for n in range(5):
        workflow.propose(ACCRUAL | {"amount": f"{n}.00"})
    assert len(reads) == 4  # the first has no earlier run to check


def test_a_run_taken_back_can_no_longer_be_signed(tmp_path: Path) -> None:
    ledger, log = Ledger(), evidence(tmp_path)
    workflow = Workflow(ledger, InMemorySaver(), APPROVERS, log, RUN_KEY)
    run = workflow.propose(ACCRUAL)
    assert workflow.withdraw(run) == "rejected" == workflow.withdraw(run)
    with pytest.raises(ValueError, match="not waiting"):
        workflow.decide(run, sign(KEY, "approver", *workflow.asked(run)))
    assert ledger.posted == []
    records = log.log.records()
    assert [r["kind"] for r in records] == ["proposal", "approval"]
    assert (records[1]["decision"], records[1]["approver"]) == ("withdrawn", "accountant-chicago")
    paid = workflow.propose(ACCRUAL | {"amount": "9.00"})
    workflow.decide(paid, sign(KEY, "approver", *workflow.asked(paid)))
    assert workflow.withdraw(paid) == "posted"


def test_a_conversations_runs_are_found_in_their_order(workflow: Workflow) -> None:
    other = {"persona": "accountant-chicago", "session": "other-session", "turn": 1}
    runs = [workflow.propose(ACCRUAL | {"amount": f"{n}.00"}) for n in (3, 1, 2)]
    workflow.propose(ACCRUAL | {"requester": other})
    workflow.withdraw(runs[0])
    assert workflow.proposed_in("example-session") == runs
    assert workflow.proposed_in("no-session") == []


def test_a_conversation_goes_on_after_a_draft_that_failed(tmp_path: Path) -> None:
    class Down(Ledger):
        def draft(self, run: str, proposal: Mapping[str, Any]) -> str:
            raise TimeoutError("the ERP did not answer")

    saver, log = InMemorySaver(), evidence(tmp_path)
    with pytest.raises(TimeoutError):
        Workflow(Down(), saver, APPROVERS, log, RUN_KEY).propose(ACCRUAL)
    workflow = Workflow(Ledger(), saver, APPROVERS, log, RUN_KEY)
    assert workflow.proposed_in("example-session") == []
    runs = [workflow.propose(asked) for asked in (ACCRUAL | {"amount": "9.00"}, ACCRUAL)]
    assert workflow.proposed_in("example-session") == runs


def test_an_unknown_run_has_no_status(workflow: Workflow) -> None:
    with pytest.raises(KeyError):
        workflow.status("none")


# Run as its own process and killed once it prints: mid-draft (after the ERP row, before the
# checkpoint) or waiting for its approval.
KILLED = """
import sys, time
from pathlib import Path
from tests.workflow.test_engine import ACCRUAL, RUN_KEY, StackLedger, evidence
from workflow.engine import Workflow

class Stalling(StackLedger):
    def draft(self, run, proposal):
        ref = super().draft(run, proposal)
        if sys.argv[1] == "draft":
            print(ref, flush=True)
            time.sleep(600)
        return ref

with Workflow.connect(Stalling(), {}, evidence(Path(sys.argv[2])), RUN_KEY) as workflow:
    print(workflow.propose(ACCRUAL), flush=True)
    time.sleep(600)
"""


class StackLedger:
    """The stack's stand-in ERP: one draft row per run, beside the checkpoints."""

    def __init__(self) -> None:
        self.drafted = 0
        self.connection = psycopg.connect(autocommit=True)
        self.connection.execute(
            "create table if not exists erp_draft (run text primary key, posted boolean not null)"
        )

    def draft(self, run: str, proposal: Mapping[str, Any]) -> str:
        self.drafted += 1
        self.connection.execute(
            "insert into erp_draft values (%s, false) on conflict do nothing", (run,)
        )
        return run

    def rebuild(self, asked: Mapping[str, Any], draft: str) -> dict[str, Any]:
        return dict(asked)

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
@pytest.mark.parametrize(("killed_at", "redrafts"), [("draft", 1), ("approval", 0)])
def test_a_killed_run_resumes_at_the_approval_with_one_draft(
    stack_ledger: StackLedger, killed_at: str, redrafts: int, tmp_path: Path
) -> None:
    killed = subprocess.Popen(  # noqa: S603
        [sys.executable, "-c", KILLED, killed_at, str(tmp_path)],
        cwd=REPO,
        stdout=subprocess.PIPE,
        text=True,
        env=os.environ,
    )
    assert killed.stdout is not None
    drafted = killed.stdout.readline().strip()
    os.kill(killed.pid, signal.SIGKILL)
    killed.wait()

    with Workflow.connect(stack_ledger, APPROVERS, evidence(tmp_path), RUN_KEY) as workflow:
        run = workflow.propose(ACCRUAL)
        assert (run, workflow.status(run), stack_ledger.drafted) == (drafted, "waiting", redrafts)
        assert workflow.decide(run, sign(KEY, "approver", *workflow.asked(run))) == "posted"
        workflow.propose(ACCRUAL)
        assert (workflow.status(run), stack_ledger.drafted) == ("posted", redrafts)
    assert stack_ledger.rows() == [(run, True)]


@pytest.mark.stack
def test_the_purge_command_deletes_every_word_of_an_old_run_and_keeps_a_young_one(
    stack_ledger: StackLedger,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    with Workflow.connect(stack_ledger, APPROVERS, evidence(tmp_path), RUN_KEY) as workflow:
        _, signed, young = (workflow.propose(ACCRUAL | {"amount": f"{n}.00"}) for n in range(3))
        workflow.decide(signed, sign(KEY, "approver", *workflow.asked(signed)))
        db = stack_ledger.connection
        ago = [(datetime.now(UTC) - timedelta(days=days)).isoformat() for days in (29, 31)]
        db.execute(
            "update checkpoints set checkpoint = jsonb_set(checkpoint, '{ts}', to_jsonb(case"
            " when checkpoint_id = (select max(checkpoint_id) from checkpoints where thread_id=%s)"
            " then %s else %s end::text))",
            (young, *ago),
        )
        assert desk.main(["purge"]) == 0
        assert "0 repair desk sessions and 2 runs" in capsys.readouterr().out
        for table in ("checkpoints", "checkpoint_blobs", "checkpoint_writes"):
            rows = db.execute(f"select distinct thread_id from {table}").fetchall()  # noqa: S608
            assert rows == [(young,)]
        assert workflow.status(young) == "waiting"
