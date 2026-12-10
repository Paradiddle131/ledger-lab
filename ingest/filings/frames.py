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


def frames(files: Mapping[str, bytes], ciks: Iterable[str]) -> list[dict[str, Any]]:
    """The listed companies' rows of each USD revenue frame; the quality suite checks them."""
    ciks = frozenset(ciks)
    rows = []
    for url, raw in files.items():
        named = FRAME.fullmatch(urlsplit(url).path)
        if named is None or named["concept"] not in CONCEPTS:
            raise FilingsError(f"{url}: not an annual USD revenue frame")
        rows += [
            {
                "cik": str(fact["cik"]),
                "concept": named["concept"],
                "calendar_year": named["year"],
                "period_start": fact["start"],
                "period_end": fact["end"],
                "value": str(fact["val"]),
                "accession_number": fact["accn"],
            }
            for fact in json.loads(raw)["data"]
            if str(fact["cik"]) in ciks
        ]
    return sorted(rows, key=lambda row: [row[c] for c in COLUMNS])


def step(files: Mapping[str, bytes], listed: Iterable[str] | None = None) -> bytes:
    """Land the verified frames as one Parquet file of the listed companies' figures."""
    ciks = [c["cik"] for c in companies()] if listed is None else listed
    out = io.StringIO()
    writer = csv.DictWriter(out, COLUMNS, lineterminator="\n")
    writer.writeheader()
    writer.writerows(frames(files, ciks))
    return parquet_from_csv(out.getvalue(), dtype=dict.fromkeys(COLUMNS, "VARCHAR"))
