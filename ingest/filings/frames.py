"""The securities regulator's own annual revenue per listed company and calendar year, as Parquet.

A frame is the regulator's one figure per company and period for a concept, from the latest filing
that reports it. The models tie the figures the filings set lands to it.
"""

import csv
import io
import json
import re
from collections.abc import Iterable, Mapping
from typing import Any
from urllib.parse import urlsplit

from ingest.filings.facts import CONCEPTS, FilingsError, companies
from ingest.scrub import parquet_from_csv

SET = "sec-revenue-frames"
COLUMNS: tuple[str, ...] = (
    "cik",
    "concept",
    "calendar_year",
    "period_start",
    "period_end",
    "value",
    "accession_number",
)
FRAME = re.compile(r"/api/xbrl/frames/us-gaap/(?P<concept>\w+)/USD/CY(?P<year>[0-9]{4})\.json")
DAY = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")


def frames(files: Mapping[str, bytes], ciks: Iterable[str]) -> list[dict[str, Any]]:
    """The listed companies' rows of each annual USD revenue frame."""
    ciks = frozenset(ciks)
    rows: dict[tuple[str, str, str], dict[str, Any]] = {}
    for url, raw in files.items():
        named = FRAME.fullmatch(urlsplit(url).path)
        if named is None or named["concept"] not in CONCEPTS:
            raise FilingsError(f"{url}: not an annual USD revenue frame")
        frame = json.loads(raw)
        served = (frame.get("tag"), frame.get("uom"), frame.get("ccp"))
        if served != (named["concept"], "USD", f"CY{named['year']}"):
            raise FilingsError(f"{url}: the frame served is {served}")
        for fact in frame["data"]:
            if str(fact["cik"]) not in ciks:
                continue
            if not (DAY.fullmatch(fact["start"]) and DAY.fullmatch(fact["end"])):
                raise FilingsError(f"{url}: company {fact['cik']} has a period that is not dates")
            key = (str(fact["cik"]), named["concept"], named["year"])
            if key in rows:
                raise FilingsError(f"{url}: company {fact['cik']} served twice")
            rows[key] = {
                "cik": key[0],
                "concept": key[1],
                "calendar_year": key[2],
                "period_start": fact["start"],
                "period_end": fact["end"],
                "value": str(fact["val"]),
                "accession_number": fact["accn"],
            }
    if not rows:
        raise FilingsError("the served frames hold no figure for the listed companies")
    return [rows[key] for key in sorted(rows)]


def step(files: Mapping[str, bytes], listed: Iterable[str] | None = None) -> bytes:
    """Land the verified frames as one Parquet file of the listed companies' figures."""
    ciks = [c["cik"] for c in companies()] if listed is None else listed
    out = io.StringIO()
    writer = csv.DictWriter(out, COLUMNS, lineterminator="\n")
    writer.writeheader()
    writer.writerows(frames(files, ciks))
    return parquet_from_csv(out.getvalue(), dtype=dict.fromkeys(COLUMNS, "VARCHAR"))
