"""The listed companies' revenue tie-out (`listed_company_revenue_tieout`)."""

import json
import shutil
from decimal import Decimal
from pathlib import Path

import duckdb
import pytest
from conftest import landed_file

from tests.models.dbt_build import Build, dbt, query

SAMPLES = Path(__file__).resolve().parents[2] / "models" / "seeds" / "staging" / "sec"
CONTROL = "every_revenue_pair_ties_or_carries_a_break_class"
AXON = "1069183"


def tieout(build: Build, tmp_path: Path, landing: Path) -> tuple[list[tuple], set[str]]:
    """The tie-out over `landing`'s two files, built on a copy of `build`, and its failed tests."""
    tmp_path.mkdir(exist_ok=True)
    database = tmp_path / "tieout.duckdb"
    shutil.copy(build.database, database)
    env = build.env | {
        "LEDGER_LAB_LANDING": str(landing),
        "LEDGER_LAB_DUCKDB_PATH": str(database),
        "DBT_TARGET_PATH": str(tmp_path / "target"),
    }
    selected = ("--select", "stg_sec__filed_revenue+", "stg_sec__revenue_frames+")
    selected += ("--vars", json.dumps({"source_rows": "landed"}))
    assert dbt(env, tmp_path, "run", *selected).returncode == 0
    dbt(env, tmp_path, "test", *selected)
    results = json.loads((tmp_path / "target" / "run_results.json").read_text())["results"]
    failed = {r["unique_id"].split(".")[2] for r in results if r["status"] == "fail"}
    with duckdb.connect(str(database), read_only=True) as db:
        rows = db.execute(
            "select cik, period_end, break_class from listed_company_revenue_tieout order by all"
        ).fetchall()
    return rows, failed


def land(folder: Path, frames_sql: str = "") -> Path:
    """The two samples as landed files, the frames altered by `frames_sql` first."""
    folder.mkdir()
    with duckdb.connect() as con:
        for name, sample in (
            ("sec-annual-filings", "sec_annual_filings_sample.csv"),
            ("sec-revenue-frames", "sec_revenue_frames_sample.csv"),
        ):
            con.execute(
                f"create table t as select * from read_csv('{SAMPLES / sample}', all_varchar=true)"  # noqa: S608
            )
            if name == "sec-revenue-frames" and frames_sql:
                con.execute(frames_sql)
            con.execute(f"copy t to '{folder / name}' (format parquet)")
            con.execute("drop table t")
    return folder


def test_a_figure_filed_after_the_set_breaks_and_the_rest_tie(build: Build) -> None:
    rows = query(
        build,
        "select cik, period_end, original_value, platform_value, regulator_value, is_restated,"
        " break_class from listed_company_revenue_tieout where break_class is not null"
        " or is_restated order by all",
    )
    assert [(r[0], str(r[1]), r[5], r[6]) for r in rows] == [
        (AXON, "2021-12-31", False, "filed_outside_the_set"),
        (AXON, "2022-12-31", True, None),
        (AXON, "2023-12-31", True, None),
    ]
    assert rows[0][4] - rows[0][3] == Decimal("2257000.00")
    assert rows[1][2] != rows[1][3] == rows[1][4]
    # Target's and L3Harris's 52- and 53-week years tie at the nearest month end.
    assert query(
        build,
        "select count(*), count(*) filter (where regulator_value = platform_value)"
        " from listed_company_revenue_tieout where cik in ('27419', '202058')",
    ) == [(11, 11)]


def test_a_break_without_a_class_fails_the_tie_out(build: Build, tmp_path: Path) -> None:
    rows, failed = tieout(build, tmp_path / "ties", land(tmp_path / "ties-landing"))
    assert CONTROL not in failed
    planted = "update t set value = '1' where cik = '27419' and calendar_year = '2024'"
    rows, failed = tieout(build, tmp_path / "planted", land(tmp_path / "landing", planted))
    assert ("27419", "2025-01-31", None) in [(c, str(e), b) for c, e, b in rows]
    assert CONTROL in failed


@pytest.mark.landed
def test_the_landed_filings_tie_to_the_regulator_but_for_one_later_filing(
    build: Build, tmp_path: Path
) -> None:
    landing = tmp_path / "landing"
    landing.mkdir()
    for name in ("sec-annual-filings", "sec-revenue-frames"):
        shutil.copy(landed_file(name), landing / name)
    rows, failed = tieout(build, tmp_path, landing)
    assert not failed
    assert len(rows) == 124
    assert [(c, str(e), b) for c, e, b in rows if b] == [
        (AXON, "2021-12-31", "filed_outside_the_set")
    ]
