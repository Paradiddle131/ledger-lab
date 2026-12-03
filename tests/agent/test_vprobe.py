import httpx
import pytest
from test_aggregates import (ALIASED_LEFT_OUT, EMPTY, Native, natively, reported, dry_run_of,
                             PLACED_TOTALS, said, TOTALS_VIEW, LEFT_OUT_VIEW)
from access.bigquery import DryRun
from agent import aggregates as minimum_group

SQL = ALIASED_LEFT_OUT["a dataset alias"]
BASE = (("p", "group_totals_src", "base_a"), ("p", "group_totals_src", "base_b"))

def line(tag, answer, audit):
    last = audit.log.records()[-1]
    print(f"\n{tag}: text={answer.text[:70]!r} native_is_None={answer.native is None} outcome={last['outcome']} aggregate_tables={last['aggregate_tables']}")

@pytest.mark.parametrize("messages", [[reported(SQL)], [reported(SQL), EMPTY]], ids=["no result", "empty result"])
def test_cor1_no_views_field(messages, audit):
    dry = dry_run_of({SQL: DryRun(BASE, (), (), "SELECT", None)})
    line("COR1 views-absent", natively(Native(messages, dry), audit), audit)

@pytest.mark.parametrize("messages", [[reported(SQL)], [reported(SQL), EMPTY], said(SQL)], ids=["no result", "empty result", "rows"])
def test_cor1_views_field_present(messages, audit):
    # as the lead's live dry run of a logical view reported: views in referencedLogicalViews, base tables in referencedTables
    dry = dry_run_of({SQL: DryRun(BASE, (TOTALS_VIEW, LEFT_OUT_VIEW), (), "SELECT", None)})
    line("COR1 views-present", natively(Native(messages, dry), audit), audit)

def test_cor2_plain(audit):
    dry = dry_run_of({PLACED_TOTALS: DryRun((("p", "group_totals_src", "base_a"),), (), (), "SELECT", None)})
    line("COR2 plain views-absent", natively(Native(said(PLACED_TOTALS), dry), audit), audit)

def test_cor2_plain_views_present(audit):
    dry = dry_run_of({PLACED_TOTALS: DryRun((("p", "group_totals_src", "base_a"),), (TOTALS_VIEW,), (), "SELECT", None)})
    line("COR2 plain views-present", natively(Native(said(PLACED_TOTALS), dry), audit), audit)

def test_ctl1_empty(audit):
    print("\nnative_outside((), refs):", minimum_group.native_outside((), (TOTALS_VIEW,)))
    for msgs, label in (([], "CTL1 no steps"), ([EMPTY], "CTL1 one empty result, no sql")):
        line(label, natively(Native(msgs), audit), audit)

def test_ctl2_conn(audit):
    def dry(sql):
        if sql.startswith("SELECT COUNT(*) FROM `"):
            raise httpx.ConnectError("probe unreachable")
        return DryRun((("p", "intermediate", "payments"),), (TOTALS_VIEW,), (), "SELECT", None)
    line("CTL2 probe unreachable", natively(Native(said(PLACED_TOTALS), dry), audit), audit)

from test_aggregates import SHOWN
@pytest.mark.parametrize("kind", ["a temporary table", "dml", "ddl", "declare and set", "a transaction", "an export"])
def test_cor3_script_statement(kind, audit):
    dry = lambda sql: DryRun((TOTALS_VIEW,), (), (), "SCRIPT" if ";" in sql else ("EXPORT_DATA" if sql.startswith("EXPORT") else "SELECT"), None)
    line(f"COR3 {kind}", natively(Native(SHOWN[kind], dry), audit), audit)
