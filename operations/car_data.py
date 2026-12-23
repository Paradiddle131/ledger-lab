"""`python -m operations.car_data <kept> [--accept]`: today's NHTSA files, checked alone and against
the last good ones in `kept`, which each good one replaces.

Exits 0 when both look right, 3 when one looks broken; `--accept` keeps it all the same. The disk
gets each row's number, day and a hash of the rest. No answer reads these files.
"""

import argparse
import hashlib
import io
import re
import shutil
import sys
from datetime import date, datetime, timedelta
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
RECORD = {
    "nhtsa-complaints": ("odino", "ldate", re.compile("[0-9]{8}")),
    "nhtsa-recalls": ("campno", "rcdate", re.compile("[0-9]{2}[A-Z][0-9]{2}[0-9A-Z][0-9]{3}")),
}
# The publisher fills in the newest days late.
SETTLED = timedelta(days=7)
# Honest silences last up to 2 and 6 days, and a file runs two days behind.
SILENT = {"nhtsa-complaints": 5, "nhtsa-recalls": 10}
# An honest day changes under 0.2% of older records and removes none.
CHANGED, GONE = 0.01, 0.001
# Numbers run in one series; an honest week nearly always lacks under 1 in 100.
MISSING = 0.03
TWICE = 0.02

# The worst week ending after $1 and by $2. A missing number counts on the day of the one before it,
# unless the accepted file lacked it too.
GAPS = """
with own as (select record::bigint as number, min(day) as day from today group by 1),
past as (select distinct record::bigint as number from accepted),
placed as (
    select number, last_value(own.day ignore nulls) over (order by number) as day,
        own.day is null and (
            past.number is not null or number > (select coalesce(max(number), 0) from past)
        ) as missing
    from (select unnest(range(min(number), max(number) + 1)) as number from own)
    left join own using (number) left join past using (number)
),
days as (select day, count(*) as numbers, sum(missing::int) as missing from placed group by day),
weeks as (
    select day, sum(missing) over last_week / sum(numbers) over last_week as share
    from days window last_week as (order by day range interval 6 days preceding)
)
select coalesce(max(share), 0) from weeks where day > $1 and day <= $2
"""

REPEATED = """
select coalesce(1 - count(distinct r) / count(*), 0) from today as r
where day > $1 and record not in (select record from accepted)
"""

COMPARED = """
with was as (select record, sum(hash(r)) as said from kept as r group by 1),
now as (select record, sum(hash(r)) as said from today as r group by 1)
select count(*) filter (now.record is null) / count(*),
    count(*) filter (now.record is null or was.said <> now.said) / count(*)
from was left join now using (record)
"""


def landed(raw: bytes, file: str) -> bytes:
    """The served rows as Parquet; `StepError` when their layout is not the publisher's."""
    fields, columns = FILES[file]
    record, day, form = RECORD[file]
    try:
        rows = safety._rows(raw, fields, columns)
        for value in {row[day] for row in rows}:
            datetime.strptime(value, "%Y%m%d")
    except Exception:  # whatever a garbled file raises may quote a cell
        raise StepError("the file does not hold the publisher's layout") from None
    if not rows:
        raise StepError("the file is empty")
    if not all(form.fullmatch(row[record]) for row in rows):
        raise StepError("a record's number does not have the publisher's form")
    cut = [
        {
            "record": row[record],
            "day": row[day],
            "said": hashlib.sha256("\t".join(row.values()).encode()).hexdigest(),
        }
        for row in rows
    ]
    return safety._parquet(cut, dict.fromkeys(("record", "day", "said"), 0))


def findings(
    file: str, today: Path, on: date, kept: Path | None = None, accepted: Path | None = None
) -> list[str]:
    """What looks broken in day `on`'s file, less what the last one a person accepted shows too."""
    found = []
    with duckdb.connect() as con:
        for name, path in (("today", today), ("kept", kept), ("accepted", accepted)):
            rows = con.read_parquet(str(path or today))
            rows = rows.project("* replace (strptime(day, '%Y%m%d')::date as day)")
            (rows if path else rows.limit(0)).create(name)

        def one(sql: str, *values: object) -> tuple:
            return con.execute(sql, list(values)).fetchall()[0]

        [last] = one("select max(day) from today")
        [before] = one("select max(day) from kept")
        since = (before or last - SETTLED) - SETTLED
        quiet = (on - last).days
        if quiet > SILENT[file] and one("select max(day) from accepted") != (last,):
            found.append(f"nothing received in the last {quiet} days")
        if file == "nhtsa-complaints":
            [gap] = one(GAPS, since, last - SETTLED)
            if gap > MISSING:
                found.append(f"{gap:.1%} of a settled week's numbers are missing")
            [repeated] = one(REPEATED, since)
            if repeated > TWICE:
                found.append(f"{repeated:.1%} of the newest rows are repeats")
        if kept:
            gone, changed = one(COMPARED)
            if gone > GONE:
                found.append(f"{gone:.1%} of the records in the last good file are gone")
            if changed > CHANGED:
                found.append(f"{changed:.1%} of its records are changed or gone")
    return found


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="python -m operations.car_data")
    parser.add_argument("kept", type=Path)
    parser.add_argument("--accept", action="store_true")
    args = parser.parse_args(argv)
    args.kept.mkdir(parents=True, exist_ok=True)
    broken = False
    for file in FILES:
        today, kept, accepted = (args.kept / f"{file}{end}" for end in (".today", "", ".accepted"))
        served = io.BytesIO()
        try:
            download(load_sources(SOURCES)[file], served, MAX_IN_MEMORY)
        except FetchError as error:
            print(f"car data: {file}: {error}", file=sys.stderr)
            return 1
        try:
            today.write_bytes(landed(served.getvalue(), file))
        except StepError as error:
            found, good = [str(error)], False
        else:
            past = [path if path.is_file() else None for path in (kept, accepted)]
            found = findings(file, today, date.today(), *past)
            good = args.accept or not found
            if good and found:
                shutil.copyfile(today, accepted)
            if good:
                today.replace(kept)
        today.unlink(missing_ok=True)
        broken |= not good
        looks = "looks right" if not found else "accepted" if good else "looks broken"
        print(f"**{file}**: {looks}\n" + "".join(f"- {line}\n" for line in found))
    return BROKEN if broken else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
