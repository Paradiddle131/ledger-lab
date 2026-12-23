"""`python -m operations.replay <day> <new folder> [--break <name>]`: the landed vehicle files as of
a past day, for `LEDGER_LAB_LANDING` to name."""

import argparse
import sys
from datetime import date
from pathlib import Path
from typing import Any

import duckdb
import yaml

from ingest.quality import QualityError, local_landing

BREAKS = Path(__file__).with_name("breaks.yaml")
# Rows arrive by receipt day, newest late.
RECEIVED = {"nhtsa-complaints": "ldate", "nhtsa-recalls": "rcdate"}


def breaks() -> dict[str, dict[str, Any]]:
    return {each["name"]: each for each in yaml.safe_load(BREAKS.read_text(encoding="utf-8"))}


def cut(source: Path, out: Path, day: date, broken: dict[str, Any] | None = None) -> None:
    until = f"where {RECEIVED[source.name]} <= '{day:%Y%m%d}'"
    query = broken["query"] if broken and broken["file"] == source.name else "from landed"
    with duckdb.connect() as con:
        con.read_parquet(str(source)).create_view("whole")
        con.execute(f"create table landed as from whole {until}")  # noqa: S608
        # A break may move a row's day.
        con.sql(f"from ({query}) {until}").write_parquet(str(out))


def replay(landing: Path, out: Path, day: date, name: str | None = None) -> None:
    broken = breaks()[name] if name else None
    for file in RECEIVED:
        if not (landing / file).is_file():
            raise QualityError(f"{file} not landed in the local landing")
    out.mkdir(parents=True)
    for file in RECEIVED:
        cut(landing / file, out / file, day, broken)


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="python -m operations.replay")
    parser.add_argument("day", type=date.fromisoformat)
    parser.add_argument("folder", type=Path)
    parser.add_argument("--break", dest="name", choices=sorted(breaks()))
    args = parser.parse_args(argv)
    try:
        replay(local_landing(), args.folder, args.day, args.name)
    except (QualityError, FileExistsError) as error:
        print(f"replay: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
