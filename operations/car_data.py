"""`python -m operations.car_data <kept> <new>`: today's NHTSA files, checked alone and against the
last good ones in `kept`, and written to `new`.

Exits 0 when they look right, 3 when one looks broken. Drivers' words reach the disk only as a
hash. No answer reads these files.
"""

import argparse
import hashlib
import io
import sys
from datetime import date
from pathlib import Path

import duckdb

from ingest import StepError
from ingest.fetch import MAX_IN_MEMORY, SOURCES, FetchError, download, load_sources
from ingest.nhtsa import safety

BROKEN = 3
FILES = {
    "nhtsa-complaints": (safety.COMPLAINT_FIELDS, safety.COMPLAINTS),
    "nhtsa-recalls": (safety.RECALL_FIELDS, safety.RECALLS),
}
RECORD = {"nhtsa-complaints": ("odino", "ldate"), "nhtsa-recalls": ("campno", "rcdate")}
# The publisher fills in the newest days late.
SETTLED = 7
# Honest silences last up to 2 and 6 days, and a file runs two days behind.
SILENT = {"nhtsa-complaints": 5, "nhtsa-recalls": 10}
# An honest day changes under 0.2% of older records and removes none.
CHANGED, GONE = 0.01, 0.001
# Numbers run in one series; an honest week nearly always lacks under 1 in 100.
MISSING = 0.03
TWICE = 0.02

DAYS = "select cast(strptime(max({day}), '%Y%m%d') as date) from {file}"

GAPS = """
with numbered as (
    select cast(odino as bigint) as number, strptime(min(ldate), '%Y%m%d') as day
    from today group by odino
),
week as (
    select * from numbered
    where day > $1::date - 7 and day <= $1::date
)
select 1 - count(*) / (max(number) - (select max(number) from numbered where day <= $1::date - 7))
from week
"""

DISORDER = """
select count(*) from (
    select day, max(day) over (order by number rows between unbounded preceding and 1 preceding)
        as before
    from (select cast(odino as bigint) as number, min(ldate) as day from today group by odino)
) where day < before
"""

REPEATED = """
select 1 - count(distinct r) / count(*) from today as r
where strptime(ldate, '%Y%m%d') > $1::date - 7
"""

CLASHING = """
select count(*) from (
    select campno from today group by campno
    having count(distinct potaff) > 1 or count(distinct rcdate) > 1 or count(distinct mfgname) > 1
)
"""

COMPARED = """
with was as (select {record} as record, sum(hash(r)) as said from kept as r group by 1),
now as (
    select {record} as record, sum(hash(r)) as said, min({day}) as day from today as r group by 1
)
select
    count(*) filter (now.record is null) / (select count(*) from was),
    count(*) filter (
        was.record is null and strptime(now.day, '%Y%m%d') <= $1::date - {settled}
        or was.said <> now.said
    ) / (select count(*) from was)
from was full join now on was.record = now.record
"""


def landed(raw: bytes, file: str) -> bytes:
    """The served rows as Parquet, a complaint's words as their hash."""
    fields, kept = FILES[file]
    rows = safety._rows(raw, fields, kept)
    for row in rows:
        if "cdescr" in row:
            row["cdescr"] = hashlib.sha256(row["cdescr"].encode()).hexdigest()
    return safety._parquet(rows, kept)


def findings(file: str, today: Path, kept: Path | None, on: date) -> list[str]:
    record, day = RECORD[file]
    found = []
    with duckdb.connect() as con:
        con.read_parquet(str(today)).create_view("today")

        def one(sql: str, *values: object) -> tuple:
            return con.execute(sql, list(values)).fetchall()[0]

        [last] = one(DAYS.format(day=day, file="today"))
        if last is None:
            return ["the file is empty"]
        if (silent := (on - last).days) > SILENT[file]:
            found.append(f"nothing received in the last {silent} days")
        if file == "nhtsa-complaints":
            [gap] = one(GAPS, date.fromordinal(last.toordinal() - SETTLED))
            gap = 1 if gap is None else gap
            if gap > MISSING:
                found.append(f"{gap:.1%} of a settled week's numbers are missing")
            [disorder] = one(DISORDER)
            if disorder > 2:
                found.append(f"{disorder} complaints carry a day out of step with their number")
            [repeated] = one(REPEATED, last)
            if repeated > TWICE:
                found.append(f"{repeated:.1%} of the last week's rows are repeats")
        else:
            [clashing] = one(CLASHING)
            if clashing > 2:
                found.append(f"{clashing} recalls state two different counts, days or makers")
        if kept is not None:
            con.read_parquet(str(kept)).create_view("kept")
            [before] = one(DAYS.format(day=day, file="kept"))
            gone, changed = one(COMPARED.format(record=record, day=day, settled=SETTLED), before)
            if gone > GONE:
                found.append(f"{gone:.1%} of the records in the last good file are gone")
            if gone + changed > CHANGED:
                found.append(f"{gone + changed:.1%} of the older records are changed, gone or late")
    return found


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="python -m operations.car_data")
    parser.add_argument("kept", type=Path)
    parser.add_argument("new", type=Path)
    args = parser.parse_args(argv)
    args.new.mkdir(parents=True)
    broken = False
    for file in FILES:
        served = io.BytesIO()
        try:
            download(load_sources(SOURCES)[file], served, MAX_IN_MEMORY)
            (args.new / file).write_bytes(landed(served.getvalue(), file))
        except (FetchError, StepError) as error:
            print(f"car data: {file}: {error}", file=sys.stderr)
            return 1
        kept = args.kept / file
        found = findings(file, args.new / file, kept if kept.is_file() else None, date.today())
        broken |= bool(found)
        note = "" if kept.is_file() else " (no earlier file to compare with)"
        print(f"**{file}**{note}: {'looks right' if not found else 'looks broken'}")
        print("".join(f"- {line}\n" for line in found))
    return BROKEN if broken else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
