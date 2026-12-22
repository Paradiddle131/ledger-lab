"""The visibility matrix's BigQuery engine, run offline over the stand-in."""

import json
import re
import shlex
import subprocess
import sys
from collections import Counter
from pathlib import Path
from typing import Any

import pytest

from tests.access.test_visibility import (
    PERSONAS,
    Catalogues,
    LocalEngine,
    act_out,
    live_proven,
    verdict,
)
from tests.access.visibility_on_bigquery import masked_sql, typed, where
from tests.conftest import REPO
from tests.make_recipes import live_pytest_arguments

PROJECT = "the-lab"
Doc = dict[str, Any]


def recipe_pytest_arguments() -> list[str]:
    """The pytest arguments `make bigquery-visibility` runs, read from its recipe's pytest step."""
    return live_pytest_arguments("bigquery-visibility")


@pytest.fixture(scope="module")
def sample_tally(
    access: Doc,
    columns: Doc,
    aggregates: Doc,
    purposes: Doc,
    visibility: Doc,
    warehouse: Path,
    tmp_path_factory: pytest.TempPathFactory,
) -> dict[str, dict[str, int]]:
    """The cells the local engine proves over the samples, by kind."""
    local = LocalEngine(
        warehouse,
        Catalogues(access, columns, aggregates, purposes),
        tmp_path_factory.mktemp("local"),
    )
    try:
        failures, tally = verdict(act_out(local, visibility, PERSONAS))
    finally:
        local.close()
    assert failures == []
    return {p: dict(sorted(t.items())) for p, t in tally.items()}


def run_over_stub(
    tmp_path: Path, warehouse: Path, proven: dict[str, dict[str, int]], fault: str = ""
) -> tuple[int, str, dict[str, int]]:
    """The pytest run over the stand-in with one fault planted; its status, report and reads."""
    bin_dir, config, gcloud_log = tmp_path / "bin", tmp_path / "gcloud-config", tmp_path / "ran"
    bin_dir.mkdir()
    config.mkdir()
    (bin_dir / "gcloud").write_text(
        f'#!/bin/sh\necho "$@" >> {shlex.quote(str(gcloud_log))}\nexit 1\n'
    )
    (bin_dir / "gcloud").chmod(0o755)
    served = tmp_path / "served.json"
    env = {
        "PATH": str(bin_dir),
        "CLOUDSDK_CONFIG": str(config),
        "LEDGER_LAB_GCP_PROJECT": PROJECT,
        "LEDGER_LAB_LIVE_GCP_TESTS": "1",
        "LEDGER_LAB_AGENT_ACCOUNT": "the-agent",
        "STUB_WAREHOUSE": str(warehouse),
        "STUB_PROVEN": json.dumps(proven),
        "STUB_FAULT": fault,
        "STUB_LOG": str(served),
    }
    run = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            *recipe_pytest_arguments(),
            "-p",
            "tests.access.bigquery_stub",
            "-p",
            "no:cacheprovider",
        ],
        capture_output=True,
        text=True,
        cwd=REPO,
        env=env,
        timeout=600,
        check=False,
    )
    report = run.stdout + run.stderr
    assert not gcloud_log.exists(), "the child ran gcloud"
    for word in (PROJECT, "the-agent", "stub-token", "iam.gserviceaccount.com"):
        assert word not in report, word
    return run.returncode, report, json.loads(served.read_text()) if served.exists() else {}


def test_the_bigquery_engine_proves_the_local_engines_cells_and_leaves_its_invented_ones(
    tmp_path: Path, warehouse: Path, sample_tally: dict[str, dict[str, int]]
) -> None:
    code, report, served = run_over_stub(tmp_path, warehouse, sample_tally)
    assert code == pytest.ExitCode.OK, report[-3000:]
    assert "3 passed" in report, report[-3000:]
    assert "1 declined turns since " in report, report[-3000:]
    assert "refused for 12 personas: " in report, report[-3000:]
    proven = sum(n for t in sample_tally.values() for k, n in t.items() if "invented" not in k)
    left = sum(n for t in sample_tally.values() for k, n in t.items() if "invented" in k)
    assert f"{proven} cells proven on BigQuery, {left} left to the local engine:" in report
    for persona in PERSONAS:
        assert f"  {persona}: " in report, persona
    assert served.get("over the cap") and served.get("distinct in parts"), served
    assert served.get("grouped in parts"), served
    assert served.get("aggregate views") and served.get("metadata reads"), served


FAULTS = {
    "leak": ("accountant-chicago", {"payments uk-transport"}),
    "unmasked": ("accountant-chicago", {"tag individual-id"}),
    "copied": ("accountant-chicago", {"payments chicago", "tag individual-id"}),
    "stray-view": ("group-controller", {"tables"}),
    "changed": ("payables-clerk", {"payments chicago"}),
    "no-minimum": (
        "metric-owner",
        {"payments chicago", "payments uk-transport", "payroll chicago"},
    ),
}


@pytest.mark.parametrize("fault", sorted(FAULTS))
def test_a_persona_seeing_a_cell_it_should_not_turns_exactly_that_cell_red(
    tmp_path: Path, warehouse: Path, sample_tally: dict[str, dict[str, int]], fault: str
) -> None:
    code, report, _ = run_over_stub(tmp_path, warehouse, sample_tally, fault)
    assert code == pytest.ExitCode.TESTS_FAILED, report[-3000:]
    (line,) = [line for line in report.splitlines() if "observations unlike the matrix: " in line]
    failures = line.split("observations unlike the matrix: ", 1)[1].split("; ")
    persona, places = FAULTS[fault]
    found = {re.sub(r": expected .*", "", f) for f in failures}
    assert found == {f"{persona} {p}" for p in places}, failures
    assert all(": expected " in f and ", observed " in f for f in failures), failures


def test_a_persona_served_the_audit_log_it_is_not_granted_turns_both_live_tests_red(
    tmp_path: Path, warehouse: Path, sample_tally: dict[str, dict[str, int]]
) -> None:
    code, report, _ = run_over_stub(tmp_path, warehouse, sample_tally, "audit-log-open")
    assert code == pytest.ExitCode.TESTS_FAILED, report[-3000:]
    assert "accountant-chicago: not granted the audit log, BigQuery serves it" in report
    assert "accountant-chicago tables: expected" in report, report[-3000:]
    assert "observed 1 more: audit_log.records" in report, report[-3000:]


@pytest.mark.parametrize(
    ("fault", "table"),
    [("purpose-stray", "audit.uk_transport_entries"), ("group-stray", "group_totals.stray")],
)
def test_a_stray_table_in_a_purpose_dataset_or_an_ungranted_group_dataset_is_unlisted(
    tmp_path: Path, warehouse: Path, sample_tally: dict[str, dict[str, int]], fault: str, table: str
) -> None:
    code, report, _ = run_over_stub(tmp_path, warehouse, sample_tally, fault)
    assert code == pytest.ExitCode.TESTS_FAILED, report[-3000:]
    assert f"observed 1 more: {table}" in report, report[-3000:]


def test_the_live_tally_is_the_landed_builds_with_the_invented_cells_left() -> None:
    proven = live_proven()
    assert set(proven) == set(PERSONAS)
    counted = Counter[str]()
    for kinds in proven.values():
        counted.update(kinds)
    assert sum(n for k, n in counted.items() if k.endswith("left to the local engine")) == 127
    assert sum(n for k, n in counted.items() if not k.endswith("left to the local engine")) == 111


def test_the_masking_sql_is_the_python_rules() -> None:
    assert masked_sql("hash", "c") == "TO_BASE64(SHA256(c))"
    assert masked_sql("nullify", "c") == "CAST(NULL AS STRING)"
    assert masked_sql("last-four", "c") == (
        "CASE WHEN CHAR_LENGTH(c) > 4 THEN CONCAT('XXXXX', SUBSTR(c, -4))"
        " ELSE TO_BASE64(SHA256(c)) END"
    )


def test_a_cell_is_typed_by_its_answers_schema() -> None:
    from datetime import date
    from decimal import Decimal

    assert typed("INTEGER", "12") == 12
    assert typed("NUMERIC", "1.50") == Decimal("1.5")
    assert typed("BOOLEAN", "false") is False
    assert typed("DATE", "2024-01-31") == date(2024, 1, 31)
    assert typed("STRING", "12") == "12"
    assert typed("INTEGER", None) is None


def test_an_entity_filter_outside_its_shape_is_refused() -> None:
    from access.bigquery import PersonaQueryError

    assert where({"uk-transport", "chicago"}) == " WHERE entity_id IN ('chicago', 'uk-transport')"
    assert where(set()) == " WHERE entity_id IN (NULL)"
    assert where(None) == ""
    with pytest.raises(PersonaQueryError):
        where({"chi'cago"})


def test_a_refusal_names_its_table_and_query_but_not_the_project() -> None:
    from access.bigquery import PersonaQueryError
    from tests.access.visibility_on_bigquery import BigQueryReader, Place

    class Refusing:
        def query(self, sql: str) -> None:
            raise PersonaQueryError("BigQuery refused the query", 400, "invalidQuery")

    place = Place(Refusing(), "payments_aggregates", "payments_by_period")  # type: ignore[arg-type]
    reader = BigQueryReader(PROJECT, {"payments": place}, {})
    asks = {
        "count": lambda: reader.count("payments", None, "entity_id"),
        "digest": lambda: reader.digest("payments", ["vendor"], None),
        "uniqueness": lambda: reader.unique("payments", "vendor"),
        "distinct-values size": lambda: reader.distinct("payments", "vendor"),
        "read": lambda: reader.read("payments", ["vendor"]),
        "grouped-totals size": lambda: reader.grouped("payments", ["a"], ["b"], "max", "c", None),
    }
    from access.bigquery import Answer

    class RefusingValues:
        def query(self, sql: str) -> Answer:
            if sql.startswith("SELECT * "):
                raise PersonaQueryError("BigQuery refused the query", 400, "invalidQuery")
            return Answer([(1, 4)], 0, ("INT64", "INT64"))

    sizing = Place(RefusingValues(), "payments_aggregates", "payments_by_period")  # type: ignore[arg-type]
    sized = BigQueryReader(PROJECT, {"payments": sizing}, {})
    asks["distinct values"] = lambda: sized.distinct("payments", "vendor")
    asks["grouped totals"] = lambda: sized.grouped("payments", ["a"], ["b"], "max", "c", None)
    for kind, asked in asks.items():
        with pytest.raises(PersonaQueryError) as refused:
            asked()
        assert str(refused.value) == (
            "BigQuery refused the query on payments_aggregates.payments_by_period,"
            f" its {kind} query"
        )
        assert (refused.value.status, refused.value.reason) == (400, "invalidQuery")


def test_a_dropped_call_names_its_table_and_query() -> None:
    import httpx

    from access.bigquery import PersonaQueryError
    from tests.access.visibility_on_bigquery import BigQueryReader, Place

    class Dropping:
        def query(self, sql: str) -> None:
            raise httpx.ReadTimeout("timed out")

    place = Place(Dropping(), "payments_aggregates", "payments_by_period")  # type: ignore[arg-type]
    reader = BigQueryReader(PROJECT, {"payments": place}, {})
    for kind, asked in {
        "count": lambda: reader.count("payments", None),
        "held-digests size": lambda: reader.among("payments", "vendor", None, {"a"}),
    }.items():
        with pytest.raises(PersonaQueryError) as dropped:
            asked()
        assert str(dropped.value) == (
            f"bigquery: ReadTimeout on payments_aggregates.payments_by_period, its {kind} query"
        )


def test_a_refused_masking_check_says_so(
    access: Doc, columns: Doc, aggregates: Doc, purposes: Doc
) -> None:
    from access.bigquery import PersonaQueryError
    from access.row_policies import PUBLISHER
    from tests.access.visibility_on_bigquery import BigQueryEngine

    class Refusing:
        def query(self, sql: str) -> None:
            raise PersonaQueryError("BigQuery refused the query", 400, "invalidQuery")

    engine = BigQueryEngine(Catalogues(access, columns, aggregates, purposes), PROJECT, Refusing)  # type: ignore[arg-type]
    engine.opened[PUBLISHER] = Refusing()  # type: ignore[assignment]
    with pytest.raises(PersonaQueryError, match="^BigQuery refused the query, its masking check$"):
        engine.check_masks()


def test_a_persona_is_sent_no_value_and_returns_digests_of_its_entities_rows() -> None:
    from access.bigquery import Answer
    from tests.access.visibility_on_bigquery import BigQueryReader, Place, digest

    asked: list[str] = []

    class Holding:
        def query(self, sql: str) -> Answer:
            asked.append(sql)
            if sql.startswith("SELECT COUNT"):
                return Answer([("2", "24")], 0, ("INT64", "INT64"))
            return Answer([(digest("hidden"),), (digest("public"),)], 0, ("STRING",))

    place = Place(Holding(), "payment_review", "payments_masked")  # type: ignore[arg-type]
    reader = BigQueryReader(PROJECT, {"payments": place}, {})
    assert reader.among("payments", "vendor", {"chicago"}, {"hidden", "elsewhere", 7}) == 1
    assert asked and all("WHERE entity_id IN ('chicago')" in sql for sql in asked)
    assert not any("hidden" in sql or "elsewhere" in sql for sql in asked)


def test_a_dropped_listing_metadata_read_or_masking_check_says_which(
    access: Doc, columns: Doc, aggregates: Doc, purposes: Doc
) -> None:
    import httpx

    from access.bigquery import PersonaQueryError
    from access.row_policies import PUBLISHER
    from tests.access.visibility_on_bigquery import BigQueryEngine

    class Dropping:
        def __init__(self, at: str) -> None:
            self.at = at

        def tables(self, dataset: str) -> list[tuple[str, str]]:
            if self.at == "tables":
                raise httpx.ReadTimeout("timed out")
            return [("t", "TABLE")]

        def table(self, dataset: str, table: str) -> None:
            raise httpx.ReadTimeout("timed out")

        def query(self, sql: str) -> None:
            raise httpx.ReadTimeout("timed out")

    catalogues = Catalogues(access, columns, aggregates, purposes)
    for at, said in [("tables", r"\w+, its listing$"), ("table", r"\w+\.t, its metadata read$")]:
        engine = BigQueryEngine(catalogues, PROJECT, lambda p, n, at=at: Dropping(at))  # type: ignore[arg-type,misc]
        with pytest.raises(PersonaQueryError, match="^bigquery: ReadTimeout on " + said):
            engine.persona("accountant-chicago")
    engine.opened[PUBLISHER] = Dropping("query")  # type: ignore[assignment]
    with pytest.raises(PersonaQueryError, match="^bigquery: ReadTimeout, its masking check$"):
        engine.check_masks()


@pytest.mark.parametrize("site", ["tables", "table", "count"])
@pytest.mark.parametrize("reason", ["accessDenied", "rateLimitExceeded", None])
def test_only_a_denial_reads_as_holding_nothing(
    site: str, reason: str | None, access: Doc, columns: Doc, aggregates: Doc, purposes: Doc
) -> None:
    from access.bigquery import PersonaQueryError
    from tests.access.visibility_on_bigquery import BigQueryEngine, ours

    engine = BigQueryEngine(Catalogues(access, columns, aggregates, purposes), PROJECT, None)  # type: ignore[arg-type]
    persona, view = next(
        (p, v)
        for v in engine.purpose_views
        for p in ("auditor", "approver")
        if not ours(v, columns, p)
    )
    refusal = PersonaQueryError("BigQuery refused", 403, reason)

    class Session:
        def tables(self, dataset: str) -> list[tuple[str, str]]:
            if site != "count":
                raise refusal if site == "tables" else PersonaQueryError("", 403, "accessDenied")
            return [(view.name, "VIEW")] if dataset == view.dataset else []

        def table(self, dataset: str, name: str) -> tuple[str, list[tuple[str, str]], None]:
            if site != "count":
                raise refusal if site == "table" else PersonaQueryError("", 403, "accessDenied")
            return "VIEW", [], None

        def query(self, sql: str) -> None:
            raise refusal

    engine.opened[persona] = Session()  # type: ignore[assignment]
    if reason == "accessDenied":
        assert not engine.persona(persona).places
    else:
        with pytest.raises(PersonaQueryError):
            engine.persona(persona)


@pytest.mark.parametrize(
    ("status", "reason", "denied"),
    [
        (403, "accessDenied", True),
        (404, "notFound", True),
        (404, "rateLimitExceeded", False),
        (404, "accessDenied", False),
        (403, "notFound", False),
    ],
)
def test_a_refusal_is_denied_only_on_its_own_reason(status: int, reason: str, denied: bool) -> None:
    from access.bigquery import PersonaQueryError

    assert PersonaQueryError("", status, reason).denied is denied


def test_the_live_test_carries_its_marker_and_the_target_runs_it_alone() -> None:
    arguments = recipe_pytest_arguments()
    assert arguments[:2] == ["-m", "bigquery_persona"]
    assert arguments[-3:] == [
        "tests/access/test_visibility.py::test_every_persona_sees_its_matrix",
        "tests/access/test_visibility.py::test_only_the_granted_personas_read_the_loaded_audit_log",
        "tests/access/test_visibility.py::test_the_auditor_lists_last_weeks_declines_and_an_accountant_is_refused",
    ]
    from tests.access import test_visibility

    params = test_visibility.engine._fixture_function_marker.params or ()
    (bigquery,) = [p for p in params if getattr(p, "values", None) == ("bigquery",)]
    assert "bigquery_persona" in {m.name for m in getattr(bigquery, "marks", ())}
