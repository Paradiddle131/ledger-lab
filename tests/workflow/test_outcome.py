"""The outcome check (`workflow/outcome.py`) on the sample build, whose ledger holds one accrual
of 1250.00 for June 2026 with its July reversal: removed, it is the build before the posting."""

import shutil
from decimal import Decimal
from pathlib import Path

import duckdb
import pytest
from langgraph.checkpoint.memory import InMemorySaver

from agent.audit import LinkBroken, verify_links
from tests.models.dbt_build import Build
from tests.workflow.test_engine import ACCRUAL, APPROVERS, KEY, RUN_KEY, Ledger, evidence
from workflow import outcome
from workflow.approval import sign
from workflow.engine import Workflow
from workflow.proposals import accrual

POSTED = accrual.proposal({}, "2026-06", Decimal("1250.00"), "accrual sample")
REMOVED = "delete from ledger where source_document_id like 'accrual sample%'"


def copy(build: Build, folder: Path, change: str) -> Path:
    path = folder / "ledger_lab.duckdb"
    folder.mkdir()
    shutil.copyfile(build.database, path)
    with duckdb.connect(str(path)) as db:
        db.execute(change)
    return path


@pytest.fixture(scope="module")
def before(build: Build, tmp_path_factory: pytest.TempPathFactory) -> Path:
    return copy(build, tmp_path_factory.mktemp("o") / "before", REMOVED)


def test_the_samples_accrual_moves_only_what_it_declares(build: Build, before: Path) -> None:
    found = outcome.check("accrual", POSTED, before, build.database)
    assert found.held, [name for name, held in found.checks.items() if not held]
    assert found.measured == {
        "posted_amount:elsewhere": {},
        "posted_amount:month": {"211100": "-1250.00", "600000": "1250.00"},
        "posted_amount:next_month": {"211100": "1250.00", "600000": "-1250.00"},
    }
    assert len(found.checks) == 26


CENT_OFF = """
update ledger set debit = debit + 0.01
where source_document_id = 'accrual sample' and debit > 0
"""
NO_REVERSAL = "delete from ledger where source_document_id = 'accrual sample reversal'"
PAYMENT = """
update payments set amount = amount + 1
where payment_key = (select min(payment_key) from payments where entity_id = 'chicago')
"""
STRAY = """
insert into ledger select * replace (DATE '2026-09-15' as posting_date) from ledger
where source_document_id = 'accrual sample' and debit > 0
"""
WRONG = {
    "one line a cent off": (CENT_OFF, ["posted_amount:month"]),
    "the reversal missing": (NO_REVERSAL, ["posted_amount:next_month"]),
    "a line outside its months": (STRAY, ["posted_amount:elsewhere"]),
    "a payment changed too": (
        PAYMENT,
        ["chicago_payment_amount:unmoved", "duplicate_payment_amount_rate:unmoved"],
    ),
}


@pytest.mark.parametrize("wrong", WRONG)
def test_a_posting_that_moves_otherwise_fails_its_check(
    build: Build, before: Path, tmp_path: Path, wrong: str
) -> None:
    change, checks = WRONG[wrong]
    found = outcome.check("accrual", POSTED, before, copy(build, tmp_path / "after", change))
    assert [name for name, held in found.checks.items() if not held] == checks


def test_a_kind_that_affects_a_dataset_must_name_its_movement(
    build: Build, before: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(outcome, "EXPECTED", {})
    with pytest.raises(KeyError):
        outcome.check("accrual", POSTED, before, build.database)


def test_the_outcome_record_names_its_posting_and_follows_its_checks(tmp_path: Path) -> None:
    workflow = Workflow(Ledger(), InMemorySaver(), APPROVERS, evidence(tmp_path), RUN_KEY)
    run = workflow.propose(ACCRUAL)
    workflow.decide(run, sign(KEY, "approver", *workflow.asked(run)))
    workflow.checked(
        run, outcome.Outcome({"posted_amount:month": False}, {"posted_amount:month": {}})
    )
    records = workflow.evidence.log.records()
    assert [r["kind"] for r in records] == ["proposal", "approval", "posting", "outcome"]
    assert records[-1]["held"] is False and records[-1]["posting"]["seq"] == 2
    verify_links(records)
    for field, value in (("held", True), ("posting", {"seq": 0, "digest": records[0]["digest"]})):
        with pytest.raises(LinkBroken):
            verify_links([*records[:-1], records[-1] | {field: value}])
