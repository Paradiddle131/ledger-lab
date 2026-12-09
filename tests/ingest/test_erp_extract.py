"""The ERP's journal lines (`ingest/erp/extract.py`) landed from the stack's ERP."""

from pathlib import Path

import duckdb
import pytest

from ingest.erp import extract
from tests.models.dbt_build import PROJECT, Build
from tests.workflow.test_erp_post import (
    YEAR,
    erp,  # noqa: F401 - the ERP fixture
)
from workflow.erp import odoo, post

SEED = PROJECT / "seeds" / "staging" / "erp" / "erp_journal_lines_sample.csv"
# The ERP numbers entries and lines itself, so a fresh ERP gives other numbers.
SAME = "entity_id, posting_date, account, debit, credit, currency, source_document_id"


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


def test_a_year_with_no_posted_bills_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(odoo, "admin", lambda: None)
    monkeypatch.setattr(extract, "moves", lambda _erp, _year: {})
    monkeypatch.setattr(extract, "lines", lambda _erp, _kept: [])
    with pytest.raises(SystemExit, match="no posted bills from source rows in 1999"):
        extract.main(["--year", "1999"])
