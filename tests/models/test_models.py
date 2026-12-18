"""The dbt project builds on the local engine, and its fiscal calendars and macros hold."""

import csv
import json
import os
import shutil
import subprocess
from datetime import date
from pathlib import Path
from typing import Any

import pytest
import yaml

from tests.models.dbt_build import DBT, PROJECT, Build, dbt, query, run_dbt

with (PROJECT / "seeds" / "calendars" / "fiscal_year_starts.csv").open() as starts:
    ENTITIES = {row["entity_id"] for row in csv.DictReader(starts)}


def compile_inline(tmp_path: Path, sql: str) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ) | {
        "LEDGER_LAB_DUCKDB_PATH": str(tmp_path / "ledger_lab.duckdb"),
        "DBT_TARGET_PATH": str(tmp_path / "target"),
        "DBT_LOG_PATH": str(tmp_path / "logs"),
        "DBT_SEND_ANONYMOUS_USAGE_STATS": "false",
    }
    return dbt(env, tmp_path, "compile", "--inline", sql)


@pytest.mark.parametrize(("text", "compiled"), [("0.05", "select 0.05 as d"), ("1e5", None)])
def test_exact_decimal_takes_only_a_decimals_digits(
    tmp_path: Path, text: str, compiled: str | None
) -> None:
    result = compile_inline(tmp_path, f"select {{{{ exact_decimal('{text}') }}}} as d")
    out = result.stdout + result.stderr
    if compiled is None:
        assert result.returncode != 0, out
    else:
        assert result.returncode == 0, out
        assert compiled in out, out


@pytest.mark.parametrize(
    ("landing", "refused"), [("gs://the-lab-project-landing", True), ("landing", False)]
)
def test_the_models_refuse_to_read_a_bucket_landing(
    tmp_path: Path, landing: str, refused: bool
) -> None:
    env = {k: v for k, v in os.environ.items() if k != "LEDGER_LAB_GCP_PROJECT"} | {
        "LEDGER_LAB_LANDING": landing,
        "LEDGER_LAB_DUCKDB_PATH": str(tmp_path / "ledger_lab.duckdb"),
        "DBT_TARGET_PATH": str(tmp_path / "target"),
        "DBT_LOG_PATH": str(tmp_path / "logs"),
        "DBT_SEND_ANONYMOUS_USAGE_STATS": "false",
    }
    vars_ = json.dumps({"source_rows": "landed"})
    result = dbt(env, tmp_path, "compile", "--select", "fx_published_rates", "--vars", vars_)
    out = result.stdout + result.stderr
    assert (result.returncode != 0) == refused, out


def test_every_model_seed_and_data_test_passes_on_the_local_engine(build: Build) -> None:
    assert "WARN=0 ERROR=0 SKIP=0" in build.stdout
    assert build.results
    assert {status for status in build.results.values()} <= {"success", "pass"}


@pytest.mark.parametrize(
    ("day", "year", "period"),
    [
        (date(2024, 3, 31), 2023, 12),
        (date(2024, 4, 1), 2024, 1),
    ],
)
def test_a_uk_year_is_labelled_by_the_calendar_year_it_opens_in(
    build: Build, day: date, year: int, period: int
) -> None:
    rows = query(
        build,
        "select fiscal_year, fiscal_period from fiscal_calendar "
        "where entity_id = 'uk-transport' and calendar_date = ?",
        day,
    )
    assert rows == [(year, period)]


def test_the_calendars_cover_the_fiscal_years_the_project_names(build: Build) -> None:
    years = yaml.safe_load((PROJECT / "dbt_project.yml").read_text())["vars"]["fiscal_years"]
    rows = query(
        build,
        "select entity_id, min(fiscal_year), max(fiscal_year) from fiscal_periods "
        "group by entity_id order by entity_id",
    )
    assert rows == [(e, years["first"], years["last"]) for e in sorted(ENTITIES)]


def test_a_date_outside_the_calendar_fails_the_date_test(build: Build) -> None:
    probe = (
        "(select 'chicago' as entity_id, cast('2019-06-30' as date) as posted_on"
        " union all select 'chicago', cast('2024-06-30' as date)"
        " union all select 'uk-transport', cast('2023-03-31' as date)"
        " union all select 'uk-transport', cast('2027-03-31' as date))"
    )
    sql = f"{{{{ test_dates_in_fiscal_calendar(model={probe!r}, column_name='posted_on') }}}}"
    result = dbt(
        build.env,
        build.cwd,
        "show",
        "--inline",
        sql,
        "--output",
        "json",
        "--log-format",
        "json",
        "--quiet",
    )
    assert result.returncode == 0, result.stdout + result.stderr
    shown = [json.loads(line)["data"] for line in result.stdout.splitlines() if line.strip()]
    rows = json.loads(next(d["preview"] for d in shown if "preview" in d))
    assert sorted((r["entity_id"], r["checked_date"]) for r in rows) == [
        ("chicago", "2019-06-30"),
        ("uk-transport", "2023-03-31"),
    ]


def test_every_mart_and_product_table_enforces_a_contract(
    build: Build, access: dict[str, Any]
) -> None:
    manifest = json.loads((build.cwd / "target" / "manifest.json").read_text())
    tables = {t for product in access["data_products"] for t in product.get("tables", [])}
    models = [n for n in manifest["nodes"].values() if n["resource_type"] == "model"]
    read = [n for n in models if n["path"].startswith("marts/") or n["name"] in tables]
    assert tables <= {n["name"] for n in read}
    assert any(n["path"].startswith("marts/") for n in read)
    for node in read:
        assert node["contract"]["enforced"], node["name"]


def test_a_mart_whose_column_changes_type_fails_the_build(build: Build, tmp_path: Path) -> None:
    project = tmp_path / "models"
    shutil.copytree(PROJECT, project)
    shutil.copy(build.database, tmp_path / "copy.duckdb")
    properties = project / "models" / "marts" / "budget" / "budget.yml"
    properties.write_text(properties.read_text().replace("data_type: string", "data_type: date", 1))
    env = build.env | {
        "LEDGER_LAB_DUCKDB_PATH": str(tmp_path / "copy.duckdb"),
        "DBT_TARGET_PATH": str(tmp_path / "target"),
    }
    args = ["run", "--select", "budget_against_outturn", "--project-dir", str(project)]
    result = run_dbt(
        [str(DBT), *args, "--profiles-dir", str(project), "--target", "local"], env, tmp_path
    )
    assert result.returncode != 0
    assert "enforced contract that failed" in result.stdout
