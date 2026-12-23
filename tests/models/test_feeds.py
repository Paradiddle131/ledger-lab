"""A week of a vehicle file unlike the weeks before raises an alarm, from complete weeks alone."""

from datetime import date
from pathlib import Path
from typing import Any

import duckdb
import pytest
from conftest import landed_file

from operations.replay import replay
from tests.models.dbt_build import built, query

ALARM = "file, week_start, closed_because, field, measure, watched, usual, amount, score"
# Invented: days alike but for their number of rows.
COMPLAINTS = """
    select
        (20000000 + 100 * (day::date - date '2025-01-06') + n)::varchar as odino,
        ['HARBOR', 'NORTH-STAR'][1 + n % 2] as maketxt, 'TIDE' as modeltxt, '2025' as yeartxt,
        if(n % 5 = 0, 'Y', 'N') as crash, strftime(day, '%Y%m%d') as faildate, 'N' as fire,
        '0' as injured, '0' as deaths, part as compdesc, strftime(day, '%Y%m%d') as ldate,
        'The engine stalled.' as cdescr, 'V' as prod_type
    from generate_series(timestamp '2025-01-06', timestamp '2026-12-20', interval 1 day) as d(day),
        range(20 + (dayofyear(day) % 5)::int) as r(n), unnest(['ENGINE', 'STEERING']) as p(part)
"""
RECALLS = """
    select
        strftime(day, '%yV') || lpad((dayofyear(day) * 3 + n)::varchar, 6, '0') as campno,
        'HARBOR' as maketxt, 'TIDE' as modeltxt, '2025' as yeartxt, 'ENGINE' as compname,
        'Harbor Motors' as mfgname,
        'V' as rcltypecd, '800' as potaff, strftime(day, '%Y%m%d') as rcdate,
        'It may stall.' as desc_defect, 'A crash is likelier.' as conequence_defect,
        'Dealers replace it.' as corrective_action, 'No' as do_not_drive
    from generate_series(timestamp '2025-01-06', timestamp '2026-12-20', interval 1 day) as d(day),
        range(3) as r(n)
"""


@pytest.fixture(scope="module")
def landing(tmp_path_factory: pytest.TempPathFactory) -> Path:
    folder = tmp_path_factory.mktemp("landing")
    for file, rows in (("nhtsa-complaints", COMPLAINTS), ("nhtsa-recalls", RECALLS)):
        duckdb.connect().sql(rows).write_parquet(str(folder / file))
    return folder


def alarms(
    landing: Path, tmp_path: Path, day: date, name: str | None = None
) -> list[tuple[Any, ...]]:
    replay(landing, tmp_path / "landing", day, name)
    build = built(
        tmp_path, "landed", tmp_path / "landing", "--select", "+feed_alarms", feed_day=str(day)
    )
    return query(build, f"select {ALARM} from feed_alarms order by all")  # noqa: S608


def test_weeks_like_the_ones_before_raise_none(landing: Path, tmp_path: Path) -> None:
    assert alarms(landing, tmp_path, date(2026, 12, 20)) == []


def test_a_stopped_file_raises_one_in_its_first_complete_week_and_the_same_on_a_second_run(
    landing: Path, tmp_path: Path
) -> None:
    # The week it falls in is not judged.
    runs = [alarms(landing, tmp_path / n, date(2026, 12, 8), "stalled") for n in ("one", "two")]
    assert runs[0] == runs[1]
    assert {(file, week) for file, week, *_ in runs[0]} == {
        ("nhtsa-complaints", date(2026, 11, 30))
    }
    moved = {measure: (usual, amount) for *_, measure, _, usual, amount, _ in runs[0]}
    assert moved["days since the last row"] == (0, 6)
    assert moved["rows"][1] < moved["rows"][0] / 5


def test_a_part_lost_from_every_complaint_raises_one_naming_what_moved(
    landing: Path, tmp_path: Path
) -> None:
    found = alarms(landing, tmp_path, date(2026, 10, 11), "first-part-only")
    [(before, now)] = {(usual, now) for *_, kind, _, usual, now, _ in found if "per record" in kind}
    assert now < 1.5 < before == 2


# The week of a recalls alarm the seed of closed alarms explains.
CHANGED = {
    "nhtsa-complaints": """
        select * replace (
            '' as cdescr, 'N' as crash, '25' as yeartxt,
            replace(compdesc, 'STEERING', 'BRAKES') as compdesc
        ) from landed where ldate >= '20261012'
        union all from landed where ldate < '20261012'""",
    "nhtsa-recalls": """
        select * replace (if(rcdate < '20261012', rcdate, '20261018') as rcdate) from landed
        where rcdate <= '20261018'""",
}


def test_each_way_a_week_can_change_raises_its_own_measure(landing: Path, tmp_path: Path) -> None:
    (tmp_path / "changed").mkdir()
    for file, change in CHANGED.items():
        with duckdb.connect() as db:
            db.read_parquet(str(landing / file)).create_view("landed")
            db.sql(change).write_parquet(str(tmp_path / "changed" / file))
    found = alarms(tmp_path / "changed", tmp_path, date(2026, 10, 18))
    assert {(field, measure, watched) for *_, field, measure, watched, _, _, _ in found} >= {
        ("", "share received on one day", ""),
        ("cdescr", "share left blank", ""),
        ("yeartxt", "average length", ""),
        ("compdesc", "share of values not seen in the 12 weeks before", ""),
        ("crash", "share of one value", "Y"),
    }
    assert {(file, closed is None) for file, _, closed, *_ in found} == {
        ("nhtsa-complaints", True),
        ("nhtsa-recalls", False),
    }


@pytest.mark.landed
def test_the_landed_files_honest_weeks_raise_few_all_closed_and_their_day_is_the_newest_row(
    tmp_path: Path,
) -> None:
    complaints, recalls = (landed_file(f"nhtsa-{n}") for n in ("complaints", "recalls"))
    build = built(tmp_path, "landed", complaints.parent.resolve(), "--select", "+feed_alarms")
    weeks = "select count(distinct file || week_start) from feed_alarms where week_start "
    [(late,)] = query(build, weeks + "between '2026-07-06' and '2026-12-14'")
    [(calm,)] = query(build, weeks + "< '2026-01-01'")
    assert query(build, "select * from feed_alarms where closed_because is null") == []
    print(f"{late} of 48 file-weeks since July 2026 raise an alarm, {calm} of 88 in 2025")
    assert late <= 11
    assert calm < 88 / 4
    [(newest,)] = duckdb.execute(
        "select max(day) from (select max(ldate) as day from read_parquet($1)"
        " union all select max(rcdate) from read_parquet($2))",
        [str(complaints), str(recalls)],
    ).fetchall()
    [(last_week,)] = query(build, "select max(week_start) from feed_measures")
    assert 6 <= (date.fromisoformat(newest) - last_week).days < 13
