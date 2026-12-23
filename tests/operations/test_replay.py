"""A replayed day holds nothing later, and a planted break touches nothing before it starts."""

from collections import Counter
from datetime import date, timedelta
from pathlib import Path

import duckdb
import pytest
from conftest import REPO, landed_file

from ingest import quality
from operations.replay import RECEIVED, breaks, main, replay
from tests.models.dbt_build import built, query

SAMPLES = REPO / "models" / "seeds" / "staging" / "nhtsa"
BREAKS = breaks()
LAST = date(2026, 12, 21)
PAST = [date(2025, 6, 30), date(2026, 7, 5), date(2026, 12, 13)]


@pytest.fixture(scope="module")
def landing(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """The samples as landed, once as they are and once with their days moved into the breaks'."""
    folder = tmp_path_factory.mktemp("landing")
    for file, day in RECEIVED.items():
        sample = SAMPLES / f"{file.replace('-', '_')}_sample.csv"
        rows = duckdb.read_csv(str(sample), all_varchar=True)
        later = f"strftime(strptime({day}, '%Y%m%d') + interval 570 day, '%Y%m%d') as {day}"
        moved = rows.select(f"* replace ({later})")
        rows.union(moved).write_parquet(str(folder / file))
    return folder


def rows(path: Path, where: str = "true") -> Counter[tuple[str, ...]]:
    return Counter(duckdb.read_parquet(str(path)).filter(where).fetchall())


def day_before(name: str) -> date:
    return BREAKS[name]["start"] - timedelta(days=1)


@pytest.mark.parametrize("name", [None, *BREAKS])
def test_a_replayed_day_holds_no_row_received_later(
    landing: Path, tmp_path: Path, name: str | None
) -> None:
    replay(landing, tmp_path / "day", date(2026, 11, 10), name)
    for file, day in RECEIVED.items():
        assert rows(tmp_path / "day" / file)
        assert not rows(tmp_path / "day" / file, f"{day} > '20261110'")


@pytest.mark.parametrize("name", BREAKS)
def test_a_break_changes_nothing_on_a_day_before_it_starts(
    landing: Path, tmp_path: Path, name: str
) -> None:
    replay(landing, tmp_path / "whole", day_before(name))
    replay(landing, tmp_path / "broken", day_before(name), name)
    for file in RECEIVED:
        assert rows(tmp_path / "broken" / file) == rows(tmp_path / "whole" / file)


def test_a_row_received_after_the_day_never_arrives_under_an_earlier_one(
    landing: Path, tmp_path: Path
) -> None:
    day = date(2026, 11, 8)
    replay(landing, tmp_path / "late", day + timedelta(days=1), "day-early")
    assert rows(tmp_path / "late" / "nhtsa-complaints", "ldate = '20261108'")
    replay(landing, tmp_path / "day", day, "day-early")
    assert not rows(tmp_path / "day" / "nhtsa-complaints", "ldate = '20261108'")


def test_the_command_writes_a_new_folder_and_never_over_one(
    landing: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("LEDGER_LAB_LANDING", str(landing))
    asked = ["2026-12-20", str(tmp_path / "day"), "--break", "text-blanked"]
    assert main(asked) == 0
    assert rows(tmp_path / "day" / "nhtsa-complaints", "cdescr = 'SEE ATTACHMENT'")
    assert main(asked) == 1
    assert "File exists" in capsys.readouterr().err


DAYS = """
    select coalesce(whole.day, broken.day) as day
    from (select {day} as day, sum(hash(r)) as said from read_parquet($1) as r group by 1) as whole
    full join
        (select {day} as day, sum(hash(r)) as said from read_parquet($2) as r group by 1) as broken
        on whole.day = broken.day
    where whole.said is distinct from broken.said
"""


@pytest.fixture(scope="module")
def whole(tmp_path_factory: pytest.TempPathFactory) -> Path:
    out = tmp_path_factory.mktemp("replayed") / "whole"
    replay(landed_file("nhtsa-complaints").parent, out, LAST)
    return out


@pytest.mark.landed
@pytest.mark.parametrize("name", BREAKS)
def test_each_break_changes_its_own_landed_file_and_no_day_before_it_starts(
    whole: Path, tmp_path: Path, name: str
) -> None:
    replay(landed_file("nhtsa-complaints").parent, tmp_path / "broken", LAST, name)
    changed = {
        file: [
            found
            for (found,) in duckdb.execute(
                DAYS.format(day=day), [str(whole / file), str(tmp_path / "broken" / file)]
            ).fetchall()
        ]
        for file, day in RECEIVED.items()
    }
    # A break may move a row to the day before.
    assert min(changed.pop(BREAKS[name]["file"])) >= f"{day_before(name):%Y%m%d}"
    assert list(changed.values()) == [[]]


@pytest.mark.landed
@pytest.mark.parametrize("day", PAST, ids=str)
def test_an_honest_past_day_passes_every_lasting_rule_and_dbt_test(
    tmp_path: Path, day: date
) -> None:
    replay(landed_file("nhtsa-complaints").parent, tmp_path / "day", day)
    for file in RECEIVED:
        lines = quality.check(file, tmp_path / "day" / file, lasting=True)
        assert lines and [line for line in lines if line.startswith("FAIL")] == []
    build = built(tmp_path, "landed", tmp_path / "day", "--select", "+vehicle_recalls")
    assert query(build, "select max(received_on) from vehicle_complaints")[0][0] <= day
