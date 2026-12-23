"""An honest day of the car files passes and each way of breaking is reported; rows are invented."""

import io
import zipfile
from datetime import date, timedelta
from pathlib import Path
from typing import Any, BinaryIO

import duckdb
import pytest

from ingest.fetch import FetchError
from ingest.nhtsa import safety
from operations import car_data
from operations.car_data import BROKEN, findings, main

COMPLAINTS, RECALLS = car_data.FILES
FIRST = date(2026, 10, 1)
WORDS = "The Sampletown driver said the brakes failed."
AT = safety.COMPLAINTS


def served(file: str, days: int = 60) -> list[list[str]]:
    """`days` days of rows as the publisher serves them: 100 complaints or 2 recalls a day."""
    a_day, start, width = (100, "11", 6) if file == COMPLAINTS else (2, "26V", 6)
    fields, columns = car_data.FILES[file]
    record, day, _ = car_data.RECORD[file]
    rows = []
    for number in range(days * a_day):
        row = ["x"] * fields
        row[columns[record]] = f"{start}{number:0{width}}"
        row[columns[day]] = f"{FIRST + timedelta(days=number // a_day):%Y%m%d}"
        if file == COMPLAINTS:
            row[columns["cdescr"]] = WORDS
        rows.append(row)
    return rows


def archive(rows: list[list[str]]) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as packed:
        packed.writestr("file.txt", "\n".join("\t".join(row) for row in rows))
    return out.getvalue()


def write(path: Path, file: str, days: int = 60, sql: str = "from landed") -> Path:
    whole = path.with_suffix(".whole")
    whole.write_bytes(car_data.landed(archive(served(file, days)), file, on(days)))
    with duckdb.connect() as con:
        con.read_parquet(str(whole)).create_view("landed")
        con.sql(sql).write_parquet(str(path))
    return path


def on(days: int) -> date:
    """The day a file of `days` days is fetched."""
    return FIRST + timedelta(days=days + 1)


@pytest.mark.parametrize("file", [COMPLAINTS, RECALLS])
def test_an_honest_next_day_with_a_few_late_and_edited_records_looks_right(
    tmp_path: Path, file: str
) -> None:
    late = f"from landed where day <> '{FIRST + timedelta(days=57):%Y%m%d}'"
    kept = write(tmp_path / "kept", file, 59, late)
    edit = "from landed select * replace (if(record like '%000005', 'y', said) as said)"
    assert findings(file, write(tmp_path / "new", file, sql=edit), on(60), kept) == []


# Each broken share sits a little over its limit, so a loosened limit fails here.
@pytest.mark.parametrize(
    ("file", "sql", "said"),
    [
        (COMPLAINTS, "from landed where day < '20261124'", "nothing received in the last 8"),
        (RECALLS, "from landed where day < '20261120'", "nothing received in the last 12"),
        (
            COMPLAINTS,
            "from landed where day < '20261115' or record::int % 25 > 0",
            "4.0% of a settled week's numbers",
        ),
        (
            COMPLAINTS,
            "from landed union all from landed where day > '20261115' and record::int % 33 = 0",
            "repeats",
        ),
        (COMPLAINTS, "from landed where record::int % 500 > 0", "0.2% of the records"),
        (RECALLS, "select * replace (if(record like '%7_', '', said) as said) from landed", "ch"),
    ],
)
def test_a_broken_file_is_reported(tmp_path: Path, file: str, sql: str, said: str) -> None:
    kept = write(tmp_path / "kept", file, 59)
    assert findings(file, kept, on(59)) == []
    assert said in " ".join(findings(file, write(tmp_path / "new", file, sql=sql), on(60), kept))


@pytest.mark.parametrize(
    "lost",
    ["record::int % 25 > 0 or day < '20261115'", "day not between '20261110' and '20261116'"],
)
def test_lost_complaints_stay_reported_until_a_person_accepts_them(
    tmp_path: Path, lost: str
) -> None:
    kept = write(tmp_path / "kept", COMPLAINTS, 40)
    for days in (60, 90):
        new = write(tmp_path / "new", COMPLAINTS, days, f"from landed where {lost}")
        assert "numbers are missing" in " ".join(findings(COMPLAINTS, new, on(days), kept))
    later = write(
        tmp_path / "later", COMPLAINTS, 91, f"from landed where {lost} or day > '20261229'"
    )
    assert findings(COMPLAINTS, later, on(91), new, new) == []


@pytest.fixture
def today(monkeypatch: pytest.MonkeyPatch) -> dict[str, bytes | None]:
    """What the publisher serves, by file, on the day a 60-day file is fetched."""
    files: dict[str, bytes | None] = {file: archive(served(file)) for file in car_data.FILES}

    def download(entry: dict[str, Any], out: BinaryIO, cap: int) -> str:
        served = files[COMPLAINTS if "cmpl" in entry["url"] else RECALLS]
        if served is None:
            raise FetchError("404")
        out.write(served)
        return "any checksum"

    class Today(date):
        @classmethod
        def today(cls) -> date:
            return on(60)

    monkeypatch.setattr(car_data, "download", download)
    monkeypatch.setattr(car_data, "date", Today)
    return files


def test_a_broken_file_is_not_kept_unless_a_person_accepts_it(
    tmp_path: Path, today: dict[str, bytes | None], capsys: pytest.CaptureFixture[str]
) -> None:
    assert main([str(tmp_path)]) == 0
    first = {file: (tmp_path / file).read_bytes() for file in car_data.FILES}
    rows = {file: served(file) for file in car_data.FILES}
    rows[RECALLS][5][safety.RECALLS["maketxt"]] = "edited"
    for row in rows[COMPLAINTS]:
        row[AT["maketxt"]] = "renamed"
    today.update({file: archive(rows[file]) for file in rows})
    assert main([str(tmp_path)]) == BROKEN
    assert "- 100.0% of its records are changed" in capsys.readouterr().out
    assert (tmp_path / COMPLAINTS).read_bytes() == first[COMPLAINTS]
    assert (tmp_path / RECALLS).read_bytes() != first[RECALLS]
    assert main([str(tmp_path), "--accept"]) == 0
    assert "accepted" in capsys.readouterr().out
    assert main([str(tmp_path)]) == 0


def test_an_accepted_silence_and_accepted_repeats_stay_accepted(
    tmp_path: Path, today: dict[str, bytes | None]
) -> None:
    rows = served(COMPLAINTS, 50)
    today[COMPLAINTS] = archive(rows + rows[-900:])
    assert main([str(tmp_path)]) == BROKEN
    assert main([str(tmp_path), "--accept"]) == 0
    assert main([str(tmp_path)]) == 0


@pytest.mark.parametrize("column", ["compdesc", "ldate", "odino"])
def test_moved_columns_put_no_words_on_the_disk_or_in_the_log(
    tmp_path: Path, today: dict[str, bytes | None], capsys: pytest.CaptureFixture[str], column: str
) -> None:
    rows = served(COMPLAINTS)
    for row in rows:
        row[AT["cdescr"]], row[AT[column]] = row[AT[column]], row[AT["cdescr"]]
    today[COMPLAINTS] = archive(rows)
    assert main([str(tmp_path)]) == (0 if column == "compdesc" else BROKEN)
    said = capsys.readouterr()
    assert "Sampletown" not in said.out + said.err
    kept = [path for path in tmp_path.rglob("*") if path.is_file()]
    assert kept
    for path in kept:
        cells = duckdb.read_parquet(str(path)).fetchall()
        assert not any("Sampletown" in str(cell) for row in cells for cell in row)


@pytest.mark.parametrize(
    "garble",
    [
        "cut short",
        "no bytes",
        "no rows",
        "a field more",
        "dates",
        "short dates",
        "a day to come",
        "no download",
    ],
)
def test_a_garbled_file_is_reported_and_cannot_be_accepted(
    tmp_path: Path, today: dict[str, bytes | None], capsys: pytest.CaptureFixture[str], garble: str
) -> None:
    rows = served(COMPLAINTS)
    today[COMPLAINTS] = {
        "cut short": archive(rows)[:-100],
        "no bytes": b"",
        "no rows": archive([]),
        "a field more": archive([*rows, [*rows[0], "x"]]),
        "short dates": archive([[c.replace("20261101", "202611") for c in row] for row in rows]),
        "a day to come": archive(
            [[c.replace("20261101", "20271101") for c in row] for row in rows]
        ),
        "no download": None,
        "dates": archive([[c.replace("202611", "2026-11-") for c in row] for row in rows]),
    }[garble]
    assert main([str(tmp_path), "--accept"]) == BROKEN
    assert f"**{COMPLAINTS}**: looks broken\n- " in capsys.readouterr().out
    assert not (tmp_path / COMPLAINTS).exists()
    assert (tmp_path / RECALLS).exists()
