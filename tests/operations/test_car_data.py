"""An honest day of the car files passes and each way of breaking is reported; rows are invented."""

import io
import zipfile
from datetime import date, timedelta
from pathlib import Path
from typing import Any, BinaryIO

import duckdb
import pytest

from ingest.nhtsa import safety
from operations import car_data
from operations.car_data import BROKEN, findings, main

COMPLAINTS, RECALLS = car_data.FILES
FIRST = date(2026, 10, 1)
LAST = FIRST + timedelta(days=59)
ON = LAST + timedelta(days=2)
RECENT = f"strptime(ldate, '%Y%m%d') > date '{LAST - timedelta(days=14)}'"
WORDS = "The Sampletown driver said the brakes failed."


def served(file: str, days: int = 60) -> list[list[str]]:
    """`days` days of rows as the publisher serves them: 20 complaints or 2 recalls a day."""
    fields, columns = car_data.FILES[file]
    record, day = car_data.RECORD[file]
    a_day = 20 if file == COMPLAINTS else 2
    rows = []
    for number in range(days * a_day):
        row = ["x"] * fields
        received = f"{FIRST + timedelta(days=number // a_day):%Y%m%d}"
        cells = {record: str(11000000 + number), day: received, "cdescr": WORDS, "potaff": "10"}
        for name, cell in cells.items():
            if name in columns:
                row[columns[name]] = cell
        rows.append(row)
    return rows


def archive(rows: list[list[str]]) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as packed:
        packed.writestr("file.txt", "\n".join("\t".join(row) for row in rows))
    return out.getvalue()


def write(folder: Path, file: str, days: int = 60, sql: str = "from landed") -> Path:
    folder.mkdir(exist_ok=True)
    whole = folder / "whole"
    whole.write_bytes(car_data.landed(archive(served(file, days)), file))
    with duckdb.connect() as con:
        con.read_parquet(str(whole)).create_view("landed")
        con.sql(sql).write_parquet(str(folder / file))
    return folder / file


@pytest.mark.parametrize("file", [COMPLAINTS, RECALLS])
def test_an_honest_next_day_with_a_few_late_and_edited_records_looks_right(
    tmp_path: Path, file: str
) -> None:
    record, day = car_data.RECORD[file]
    late = f"from landed where {day} <> '{LAST - timedelta(days=1):%Y%m%d}'"
    kept = write(tmp_path / "kept", file, 59, late)
    edited = f"from landed select * replace (if({record} = '11000005', 'y', maketxt) as maketxt)"
    assert findings(file, write(tmp_path / "new", file, sql=edited), kept, ON) == []


@pytest.mark.parametrize(
    ("file", "sql", "said"),
    [
        (COMPLAINTS, "from landed limit 0", "empty"),
        (COMPLAINTS, "from landed where ldate < '20261120'", "nothing received"),
        (RECALLS, "from landed where rcdate < '20261115'", "nothing received"),
        (COMPLAINTS, f"from landed where not ({RECENT} and odino like '%7')", "numbers"),
        (COMPLAINTS, f"from landed union all from landed where {RECENT}", "repeats"),
        (
            COMPLAINTS,
            "select * replace (if(odino like '%77', '20261129', ldate) as ldate) from landed",
            "out of step",
        ),
        (
            RECALLS,
            "from landed union all select * replace ('9' as potaff) from landed"
            " where rcdate > '20261126'",
            "two different",
        ),
        (COMPLAINTS, "from landed where odino not in ('11000001', '11000002')", "are gone"),
        (RECALLS, "select * replace ('' as do_not_drive) from landed", "changed"),
        (COMPLAINTS, "select * replace (left(cdescr, 9) as cdescr) from landed", "changed"),
    ],
)
def test_a_broken_file_is_reported(tmp_path: Path, file: str, sql: str, said: str) -> None:
    kept = write(tmp_path / "kept", file, 59)
    assert findings(file, kept, None, ON) == []
    assert said in " ".join(findings(file, write(tmp_path / "new", file, sql=sql), kept, ON))


def test_the_command_compares_with_the_kept_files_and_writes_no_words(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    make = safety.COMPLAINTS["maketxt"]
    today = {file: served(file) for file in car_data.FILES}

    def download(entry: dict[str, Any], out: BinaryIO, cap: int) -> str:
        out.write(archive(today[COMPLAINTS if "cmpl" in entry["url"] else RECALLS]))
        return "any checksum"

    class Today(date):
        @classmethod
        def today(cls) -> date:
            return ON

    monkeypatch.setattr(car_data, "download", download)
    monkeypatch.setattr(car_data, "date", Today)
    assert main([str(tmp_path / "none"), str(tmp_path / "one")]) == 0
    assert "no earlier file" in capsys.readouterr().out
    for row in today[COMPLAINTS]:
        row[make] = "renamed"
    assert main([str(tmp_path / "one"), str(tmp_path / "two")]) == BROKEN
    assert "- 100.0% of the older records are changed" in capsys.readouterr().out
    landed = duckdb.read_parquet(str(tmp_path / "two" / COMPLAINTS))
    assert set(landed.columns) == set(safety.COMPLAINTS)
    assert not any("Sampletown" in str(cell) for row in landed.fetchall() for cell in row)
    today[RECALLS][0].append("a field too many")
    assert main([str(tmp_path / "two"), str(tmp_path / "three")]) == 1
