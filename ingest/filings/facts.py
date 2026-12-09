"""The securities regulator's annual-report revenue facts for the listed companies, as Parquet.

`step` refuses a set it cannot check, rather than guessing.
"""

import csv
import io
import json
import re
import zipfile
from collections.abc import Iterable, Iterator, Mapping
from datetime import date
from pathlib import Path
from typing import Any, BinaryIO
from urllib.parse import urlsplit

import yaml
from jsonschema import Draft202012Validator

from ingest import StepError
from ingest.scrub import parquet_from_csv

SET = "sec-annual-filings"
HERE = Path(__file__).resolve().parent
COMPANIES = HERE / "companies.yaml"
SCHEMA = HERE / "companies.schema.json"

FORMS = frozenset({"10-K", "10-K/A", "10-KT", "10-KT/A"})
# Revenue concepts the listed companies use; a re-pin must check them.
CONCEPTS = frozenset({"Revenues", "RevenueFromContractWithCustomerExcludingAssessedTax"})
SUB_COLUMNS: tuple[str, ...] = (
    "adsh", "cik", "name", "sic", "countryba", "stprba", "cityba", "zipba", "bas1", "bas2",
    "baph", "countryma", "stprma", "cityma", "zipma", "mas1", "mas2", "countryinc", "stprinc",
    "ein", "former", "changed", "afs", "wksi", "fye", "form", "period", "fy", "fp", "filed",
    "accepted", "prevrpt", "detail", "instance", "nciks", "aciks",
)  # fmt: skip
NUM_COLUMNS: tuple[str, ...] = (
    "adsh", "tag", "version", "ddate", "qtrs", "uom", "segments", "coreg", "value", "footnote",
)  # fmt: skip
COLUMNS: tuple[str, ...] = (
    "cik",
    "accession_number",
    "form",
    "is_amendment",
    "filing_date",
    "report_period",
    "concept",
    "period_end",
    "quarters",
    "unit",
    "value",
)
QUARTER = re.compile(r"(?P<year>[0-9]{4})q(?P<quarter>[1-4])\.zip")
DECIMAL = re.compile(r"-?[0-9]+(?:\.[0-9]+)?")
COUNT = re.compile(r"[0-9]+")


class FilingsError(StepError):
    """The served archives are not the expected financial statement data sets."""


def companies(path: Path = COMPANIES) -> list[dict[str, str]]:
    """The listed companies, after schema and uniqueness checks."""
    doc = yaml.safe_load(path.read_text())
    validator = Draft202012Validator(json.loads(SCHEMA.read_text()))
    errors = [
        f"{'/'.join(map(str, e.absolute_path)) or '<root>'}: {e.message}"
        for e in validator.iter_errors(doc)
    ]
    if errors:
        raise FilingsError(f"{path.name} breaks {SCHEMA.name}: " + "; ".join(errors))
    listed: list[dict[str, str]] = doc["companies"]
    for key in ("cik", "lei", "isin", "ticker"):
        if len({c[key] for c in listed}) != len(listed):
            raise FilingsError(f"{path.name}: two companies share a {key}")
    return listed


def _quarter(source: str) -> tuple[date, date]:
    """First and last day of the quarter an archive is named for."""
    named = QUARTER.fullmatch(source)
    if not named:
        raise FilingsError(f"{source}: not a quarterly archive's name")
    year, quarter = int(named["year"]), int(named["quarter"])
    first = date(year, 3 * quarter - 2, 1)
    last = date(year + quarter // 4, 3 * quarter % 12 + 1, 1)
    return first, date.fromordinal(last.toordinal() - 1)


def _day(text: str) -> date | None:
    try:
        return date(int(text[:4]), int(text[4:6]), int(text[6:])) if len(text) == 8 else None
    except ValueError:
        return None


def _rows(archive: zipfile.ZipFile, member: str, columns: tuple[str, ...]) -> Iterator[list[str]]:
    """Each row of a member after its header, split on tabs; the header must match."""
    if member not in archive.namelist():
        raise FilingsError(f"{member}: missing from the archive")
    with archive.open(member) as raw:
        lines = io.TextIOWrapper(raw, encoding="utf-8", newline="\n")
        if tuple(next(lines, "").rstrip("\n").split("\t")) != columns:
            raise FilingsError(f"{member}: the served columns differ from the data set's")
        yield from (line.rstrip("\n").split("\t") for line in lines)


def _filings(
    source: str, archive: zipfile.ZipFile, ciks: frozenset[str]
) -> dict[str, dict[str, str]]:
    """The listed companies' annual reports in one archive, by accession number."""
    first, last = _quarter(source)
    kept: dict[str, dict[str, str]] = {}
    seen: set[str] = set()
    for number, row in enumerate(_rows(archive, "sub.txt", SUB_COLUMNS), start=2):
        if len(row) != len(SUB_COLUMNS):
            raise FilingsError(f"{source} sub.txt row {number}: not {len(SUB_COLUMNS)} fields")
        sub = dict(zip(SUB_COLUMNS, row, strict=True))
        # After-hours acceptance: check both dates.
        days = (_day(sub["filed"]), _day(sub["accepted"][:10].replace("-", "")))
        if not any(day is not None and first <= day <= last for day in days):
            raise FilingsError(f"{source} sub.txt row {number}: filed outside the quarter")
        if sub["adsh"] in seen:
            raise FilingsError(f"{source} sub.txt row {number}: a submission served twice")
        seen.add(sub["adsh"])
        if sub["cik"] in ciks and sub["form"] in FORMS:
            kept[sub["adsh"]] = sub
    return kept


def _facts(
    source: str, archive: zipfile.ZipFile, filings: Mapping[str, Mapping[str, str]]
) -> Iterator[dict[str, Any]]:
    """The kept filings' revenue facts, as rows of `COLUMNS`."""
    for number, row in enumerate(_rows(archive, "num.txt", NUM_COLUMNS), start=2):
        if row[0] not in filings or len(row) < 2 or row[1] not in CONCEPTS:
            continue
        if len(row) != len(NUM_COLUMNS):
            raise FilingsError(f"{source} num.txt row {number}: not {len(NUM_COLUMNS)} fields")
        num = dict(zip(NUM_COLUMNS, row, strict=True))
        if not num["version"].startswith("us-gaap/") or num["segments"] or num["coreg"]:
            continue
        where = f"{source} num.txt row {number}"
        if _day(num["ddate"]) is None or not COUNT.fullmatch(num["qtrs"]) or not num["uom"]:
            raise FilingsError(f"{where}: the period or unit is not a date, count and unit")
        if num["value"] and not DECIMAL.fullmatch(num["value"]):
            raise FilingsError(f"{where}: the value is not a plain decimal")
        sub = filings[num["adsh"]]
        yield {
            "cik": sub["cik"],
            "accession_number": sub["adsh"],
            "form": sub["form"],
            "is_amendment": sub["form"].endswith("/A"),
            "filing_date": sub["filed"],
            "report_period": sub["period"],
            "concept": num["tag"],
            "period_end": num["ddate"],
            "quarters": num["qtrs"],
            "unit": num["uom"],
            "value": num["value"] or None,
            "_where": where,
        }


def facts(files: Mapping[str, bytes | BinaryIO], ciks: Iterable[str]) -> list[dict[str, Any]]:
    """The listed companies' revenue facts, one row per fact per filing."""
    ciks = frozenset(ciks)
    seen_quarters: set[str] = set()
    reported: set[str] = set()
    rows: dict[tuple[str, ...], dict[str, Any]] = {}
    for url, raw in files.items():
        source = Path(urlsplit(url).path).name
        if source in seen_quarters:
            raise FilingsError(f"{source}: a second archive for the quarter")
        seen_quarters.add(source)
        with zipfile.ZipFile(io.BytesIO(raw) if isinstance(raw, bytes) else raw) as archive:
            filings = _filings(source, archive, ciks)
            reported |= {sub["cik"] for sub in filings.values()}
            for row in _facts(source, archive, filings):
                where = row.pop("_where")
                key = tuple(
                    row[c]
                    for c in ("accession_number", "concept", "period_end", "quarters", "unit")
                )
                if key in rows:
                    raise FilingsError(f"{where}: a fact served twice in one filing")
                rows[key] = row
    missing = ciks - reported
    if missing:
        raise FilingsError(f"{len(missing)} listed companies have no annual report in the set")
    if not rows:
        raise FilingsError("the served archives hold no fact for the listed companies")
    order = ("cik", "concept", "unit", "period_end", "quarters", "filing_date", "accession_number")
    return sorted(rows.values(), key=lambda r: tuple(r[c] for c in order))


def step(files: Mapping[str, bytes | BinaryIO], listed: Iterable[str] | None = None) -> bytes:
    """Land the verified quarters as one Parquet file of the listed companies' facts."""
    ciks = [c["cik"] for c in companies()] if listed is None else listed
    out = io.StringIO()
    writer = csv.DictWriter(out, COLUMNS, lineterminator="\n")
    writer.writeheader()
    for row in facts(files, ciks):
        writer.writerow({**row, "is_amendment": "true" if row["is_amendment"] else "false"})
    dtype = {c: "BOOLEAN" if c == "is_amendment" else "VARCHAR" for c in COLUMNS}
    return parquet_from_csv(out.getvalue(), dtype=dtype)
