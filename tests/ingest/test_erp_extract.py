"""The ERP's journal lines (`ingest/erp/extract.py`) landed from the stack's ERP."""

import json
import shutil
import uuid
from decimal import Decimal
from pathlib import Path

import duckdb
import pytest
from langgraph.checkpoint.memory import InMemorySaver

from ingest.erp import extract
from tests.models.dbt_build import PROJECT, Build, dbt, query
from tests.workflow.test_accrual import accruals
from tests.workflow.test_engine import ACCRUAL, APPROVERS, KEY, RUN_KEY, evidence
from tests.workflow.test_erp_post import (
    YEAR,
    erp,  # noqa: F401 - the ERP fixture
)
from workflow.approval import Decision, sign
from workflow.engine import Workflow
from workflow.erp import identities, odoo, post
from workflow.proposals.accrual import proposal

SEED = PROJECT / "seeds" / "staging" / "erp" / "erp_journal_lines_sample.csv"
# The ERP numbers entries and lines itself, so a fresh ERP gives other numbers.
SAME = "entity_id, posting_date, account, debit, credit, currency, source_document_id"


def test_the_sample_ledger_holds_an_accrual_and_its_reversal_as_not_derived(build: Build) -> None:
    rows = query(
        build,
        "select source_document_id, cast(posting_date as varchar), account, debit, credit, derived"
        " from ledger where source_document_id like 'accrual %' order by journal_line",
    )
    amount = Decimal("1250.00")
    assert rows == [
        ("accrual sample", "2026-06-30", "600000", amount, Decimal(0), False),
        ("accrual sample", "2026-06-30", "211100", Decimal(0), amount, False),
        ("accrual sample reversal", "2026-07-01", "211100", amount, Decimal(0), False),
        ("accrual sample reversal", "2026-07-01", "600000", Decimal(0), amount, False),
    ]


@pytest.mark.stack
def test_the_sample_seed_is_what_the_extract_lands_for_the_sample_year(
    erp: odoo.Odoo,  # noqa: F811
    build: Build,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = post.rows(build.database, "chicago", YEAR)
    post.post(erp, source)
    monkeypatch.setenv("LEDGER_LAB_LANDING", str(tmp_path))
    extract.main(["--year", str(YEAR)])
    keys = [r.payment_key for r in source]
    reads = (f"read_parquet('{tmp_path / extract.NAME}')", f"read_csv('{SEED}', all_varchar=true)")
    with duckdb.connect() as db:
        landed, seeded = (
            db.execute(
                f"select {SAME} from (select columns(*)::varchar from {read})"  # noqa: S608
                " where source_document_id in ? order by all",
                [keys],
            ).fetchall()
            for read in reads
        )
    assert landed == seeded
    assert len({row[-1] for row in seeded}) == len(keys)


def test_the_seed_keeps_64_bit_line_numbers_and_cents(build: Build) -> None:
    types = query(
        build,
        "select column_name, data_type from information_schema.columns"
        " where table_name = 'erp_journal_lines_sample'"
        " and column_name in ('journal_line', 'debit', 'credit') order by column_name",
    )
    assert types == [
        ("credit", "DECIMAL(18,2)"),
        ("debit", "DECIMAL(18,2)"),
        ("journal_line", "BIGINT"),
    ]


def test_no_lines_land_as_an_empty_table_with_its_columns(tmp_path: Path) -> None:
    (tmp_path / extract.NAME).write_bytes(extract.parquet([]))
    with duckdb.connect() as db:
        found = db.execute("select * from read_parquet(?)", [str(tmp_path / extract.NAME)])
        assert found.fetchall() == [] and len(found.description) == 9


def test_a_year_with_no_posted_bills_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(identities, "as_persona", lambda _persona: None)
    monkeypatch.setattr(extract, "moves", lambda _erp, _year: {})
    monkeypatch.setattr(extract, "lines", lambda _erp, _kept: [])
    with pytest.raises(SystemExit, match="no posted bills from source rows in 1999"):
        extract.main(["--year", "1999"])


def test_the_ledger_tests_fail_on_an_unbalanced_period_a_foreign_key_and_a_date_off_the_calendar(
    build: Build, tmp_path: Path
) -> None:
    with duckdb.connect() as db:
        rows = db.execute(
            f"select * from read_csv('{SEED}', all_varchar=true) order by journal_line"  # noqa: S608
        ).fetchall()
    planted = [list(row) for row in rows]
    planted[0][5] = str(float(planted[0][5]) + 1)  # one debit too many
    planted[1][8] = "f" * 32  # no source row
    for line in planted:  # a whole entry, so its period still balances
        if line[1] == planted[-1][1]:
            line[3] = "2019-06-30"  # before the calendar
    landing = tmp_path / "landing"
    landing.mkdir()
    (landing / extract.NAME).write_bytes(extract.parquet([tuple(row) for row in planted]))
    database = tmp_path / "planted.duckdb"
    shutil.copy(build.database, database)
    env = build.env | {
        "LEDGER_LAB_LANDING": str(landing),
        "LEDGER_LAB_DUCKDB_PATH": str(database),
        "DBT_TARGET_PATH": str(tmp_path / "target"),
    }
    vars_ = json.dumps({"source_rows": "landed"})
    selected = ("--select", "stg_erp__journal_lines+", "--vars", vars_)
    assert dbt(env, tmp_path, "run", *selected).returncode == 0
    result = dbt(env, tmp_path, "test", *selected)
    failed = {
        r["unique_id"].split(".")[2]
        for r in json.loads((tmp_path / "target" / "run_results.json").read_text())["results"]
        if r["status"] == "fail"
    }
    assert result.returncode != 0
    assert {
        "dates_in_fiscal_calendar_stg_erp__journal_lines_posting_date",
        "the_trial_balance_nets_to_zero_each_period",
        "relationships_ledger_source_document_id__payment_key__ref_int_chicago__payments_",
    } <= failed


@pytest.mark.stack
def test_a_posted_accrual_and_its_reversal_are_landed_and_a_rejected_one_is_not(
    erp: odoo.Odoo,  # noqa: F811
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    records = tmp_path / "evidence"
    records.mkdir()
    workflow = Workflow(accruals(erp), InMemorySaver(), APPROVERS, evidence(records), RUN_KEY)
    requester = ACCRUAL["requester"] | {"session": uuid.uuid4().hex}
    month = f"{YEAR}-06"
    approved = proposal(requester, month, Decimal("1250.00"), "audit fieldwork")
    posted = workflow.propose(approved)
    assert workflow.decide(posted, sign(KEY, "approver", *workflow.asked(posted))) == "posted"
    rejected = proposal(requester | {"turn": 2}, month, Decimal("90.00"), "audit fieldwork")
    left = workflow.propose(rejected)
    assert workflow.decide(left, Decision("approver", False)) == "rejected"
    landing = tmp_path / "landing"
    landing.mkdir()
    monkeypatch.setenv("LEDGER_LAB_LANDING", str(landing))
    extract.main(["--year", str(YEAR)])
    with duckdb.connect() as db:
        landed = db.execute(
            "select source_document_id, posting_date::varchar, sum(debit), sum(credit)"  # noqa: S608
            f" from read_parquet('{landing / extract.NAME}')"
            " where source_document_id like ? group by all order by all",
            ["accrual %"],
        ).fetchall()
    landed = [row for row in landed if row[0].split()[1] in (posted, left)]
    assert landed == [
        (f"accrual {posted}", f"{YEAR}-06-30", Decimal("1250.00"), Decimal("1250.00")),
        (f"accrual {posted} reversal", f"{YEAR}-07-01", Decimal("1250.00"), Decimal("1250.00")),
    ]
