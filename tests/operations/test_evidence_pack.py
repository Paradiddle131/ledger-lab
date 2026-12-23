"""The evidence pack (`operations/evidence.py`): the whole population, a verified chain, and an
approval rebuilt from the pack alone."""

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from langgraph.checkpoint.memory import InMemorySaver

from agent.ask import AsPersona, Audit, ask
from agent.audit import ChainBroken, FileLog, LinkBroken
from operations import evidence
from tests.models.dbt_build import git_out
from tests.workflow.test_engine import ACCRUAL, APPROVERS, KEY, RELEASE, RUN_KEY, Ledger
from workflow.approval import Decision, Refused, sign
from workflow.engine import Workflow
from workflow.evidence import Evidence, rebuild

QUESTIONS = ["Which vendor was paid the most?", "What share of Chicago's payments were duplicates?"]


def test_the_pack_holds_every_record_and_rebuilds_an_approval(
    as_persona: AsPersona, audit: Audit, tmp_path: Path
) -> None:
    assert isinstance(audit.log, FileLog)
    for question in QUESTIONS:
        ask("accountant-chicago", question, as_persona=as_persona, audit=audit)
    workflow = Workflow(Ledger(), InMemorySaver(), APPROVERS, Evidence(audit.log, RELEASE), RUN_KEY)
    run = workflow.propose(ACCRUAL)
    approval = sign(KEY, "approver", *workflow.asked(run))
    assert workflow.decide(run, approval) == "posted"
    workflow.withdraw(workflow.propose(ACCRUAL | {"amount": "9.00"}))

    population = evidence.pack(audit.log, tmp_path / "pack", APPROVERS)

    assert population["by_kind"] == {
        "answer": len(QUESTIONS),
        "approval": 2,
        "posting": 1,
        "proposal": 2,
    }
    assert population["commit"] == git_out("rev-parse", "HEAD")
    packed = FileLog(tmp_path / "pack" / "log.jsonl", tmp_path / "pack" / "kept")
    records = packed.records()
    assert population["records"] == len(records) == len(QUESTIONS) + 5
    assert json.loads((tmp_path / "pack" / "population.json").read_text()) == population
    approvers = evidence.approvers_from(tmp_path / "pack" / "approvers.json")
    assert rebuild(packed, approvers, len(records) - 4) == (ACCRUAL, approval)
    for name in ("release.yaml", "access-review.md"):
        assert (tmp_path / "pack" / name).read_text()


def test_a_log_whose_chain_does_not_verify_makes_no_pack(audit: Audit, tmp_path: Path) -> None:
    assert isinstance(audit.log, FileLog)
    for _ in range(2):
        Evidence(audit.log, RELEASE).proposed(ACCRUAL)
    first, second = audit.log.path.read_text().splitlines(keepends=True)
    audit.log.path.write_text(second + first)
    with pytest.raises(ChainBroken):
        evidence.pack(audit.log, tmp_path / "pack", APPROVERS)
    assert not (tmp_path / "pack").exists()


@pytest.mark.parametrize("purged", [False, True], ids=["kept", "purged"])
def test_an_approval_is_packed_only_with_its_approvers_signature(
    audit: Audit, tmp_path: Path, purged: bool
) -> None:
    """A purged log still packs: the signature covers the seal, not the kept value."""
    assert isinstance(audit.log, FileLog)
    kept = audit.log
    log = Evidence(kept, RELEASE)

    def approve(key: Ed25519PrivateKey) -> None:
        proposed = log.proposed(ACCRUAL)
        log.decided(proposed, ACCRUAL, sign(key, "approver", ACCRUAL, proposed["salt"]), "draft")
        if purged:
            kept.purge(datetime.now(UTC))

    approve(KEY)
    assert evidence.pack(audit.log, tmp_path / "honest", APPROVERS)["records"] == 2
    approve(Ed25519PrivateKey.generate())
    with pytest.raises(Refused, match="no longer kept" if purged else "signature"):
        evidence.pack(audit.log, tmp_path / "forged", APPROVERS)
    assert not (tmp_path / "forged").exists()


def test_a_signature_copied_from_another_approval_makes_no_pack(
    audit: Audit, tmp_path: Path
) -> None:
    """Not even with the other proposal's kept value put in place of the approved one's."""
    assert isinstance(audit.log, FileLog)
    log, larger = Evidence(audit.log, RELEASE), ACCRUAL | {"amount": "999999.00"}
    unsigned, proposed = log.proposed(larger), log.proposed(ACCRUAL)
    signature = sign(KEY, "approver", ACCRUAL, proposed["salt"])
    log.decided(proposed, ACCRUAL, signature, "draft")
    log.decided(unsigned, larger, signature, "other-draft")
    file = audit.log.kept / f"{unsigned['seq']}.json"
    file.write_text(json.dumps({"draft": [proposed["salt"], ACCRUAL]}))
    with pytest.raises(Refused, match="not the one approved"):
        evidence.pack(audit.log, tmp_path / "pack", APPROVERS)


def test_a_withdrawal_by_another_than_the_requester_makes_no_pack(
    audit: Audit, tmp_path: Path
) -> None:
    assert isinstance(audit.log, FileLog)
    log = Evidence(audit.log, RELEASE)
    asked = ACCRUAL | {"requester": ACCRUAL["requester"] | {"persona": "accountant-example-uk"}}
    stranger = Decision(asked["requester"]["persona"], False)
    log.decided(log.proposed(ACCRUAL), asked, stranger, "draft")
    with pytest.raises(LinkBroken):
        evidence.pack(audit.log, tmp_path / "pack", APPROVERS)


def test_an_approval_without_its_approvers_key_makes_no_pack(audit: Audit, tmp_path: Path) -> None:
    assert isinstance(audit.log, FileLog)
    workflow = Workflow(Ledger(), InMemorySaver(), APPROVERS, Evidence(audit.log, RELEASE), RUN_KEY)
    run = workflow.propose(ACCRUAL)
    workflow.decide(run, sign(KEY, "approver", *workflow.asked(run)))
    with pytest.raises(ValueError, match="no public key for approvers"):
        evidence.pack(audit.log, tmp_path / "pack", {})
    assert not (tmp_path / "pack").exists()
