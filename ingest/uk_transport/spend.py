"""The Department for Transport's spending over £25,000, landed as one set of whole fiscal years.

`step` verifies each monthly CSV and returns one Parquet set; a supplier who may be a person, and
the transaction numbers they share, leave as keyed hashes. `profile` counts a landed set.
"""

import codecs
import csv
import io
import re
import unicodedata
from collections.abc import Callable, Mapping
from datetime import date
from pathlib import Path
from typing import TypedDict
from urllib.parse import urlsplit

import duckdb

from ingest import StepError
from ingest.entities import Register, carries_person_evidence
from ingest.individuals import (
    hash_key,
    identifier_hasher,
    introduces_a_person,
    is_organisation,
    marks_a_person,
    normalise,
    person_hasher,
)
from ingest.scrub import HashedNames, parquet_from_csv

SET = "uk-transport-spend"
# The fiscal years landed, April to March, as one set, so a number a hidden row carries in one
# year is hidden in every year.
YEARS = (2024, 2025)
MONTHS = [f"{y + (m < 4)}-{m:02d}" for y in YEARS for m in (*range(4, 13), 1, 2, 3)]
# The paying bodies are also known organisations, so they are never hashed.
FAMILY = "Department for Transport"
BODIES = (
    "Department for Transport",
    "National Highways",
    "High Speed Two (HS2) Limited",
    "Driver & Vehicle Licensing Agency",
    "Maritime and Coastguard Agency",
    "DVSA",
    "EWR",
    "British Transport Police",
    "Active Travel England",
    "VCA",
    "Transport Focus",
)

SERVED: tuple[str, ...] = (
    "department_family",
    "entity",
    "date",
    "expense_type",
    "expense_area",
    "supplier",
    "transaction_number",
    "item_text",
    "amount",
    "postal_code",
)
COLUMNS: tuple[str, ...] = ("source_file", "source_row", *SERVED)
STANDARD = (
    "Department Family",
    "Entity",
    "Date",
    "Expense Type",
    "Expense Area",
    "Supplier",
    "Transaction No",
    "Item Text",
    " £ ",
    "Postal Code",
)
# Headers the Department served; the spellings vary by month.
LAYOUTS: tuple[tuple[str, ...], ...] = (
    STANDARD,
    ("Departmental Family", *STANDARD[1:]),
    (*STANDARD[:4], "Expense Area ", *STANDARD[5:]),
)
FREE_TEXT = ("expense_type", "expense_area", "item_text")
PERSONAL = ("item_text", "postal_code")
REDACTED = "redacted"
# Kept as served: hashed, they would read as one transaction of every payee beside them.
PLACEHOLDERS = ("#", "DIRECT DEBIT")
# Up to two initials, then a capitalised word; `L&P`, `A14` and `HS2` are codes, not names.
NAME = r"(?:[A-Z](?:\.\s*|\s+)){0,2}[A-Z][A-Za-z'-]*[A-Za-z](?![^\W_])"
# `Ms` counts only so spelt: the Department writes `MS` for Microsoft.
TITLED = re.compile(
    r"(?<![^\W_])(?:(?i:mr|mrs|miss|mx|dr|prof|sir|dame|lady|lord|attn|fao)|Ms)\.?:?\s+" + NAME
)
INITIALLED = re.compile(
    r"(?<![^\W_])(?i:by|for|from|c/o|attn|fao|per)\s+"
    r"(?P<name>(?:[A-Z](?:\.\s*|\s+)){1,2}[A-Z][A-Za-z'-]*[A-Za-z](?![^\W_]))"
)

DATE = re.compile(r"([0-9]{2})/([0-9]{2})/([0-9]{4})")
AMOUNT = re.compile(r" *£([0-9]{1,3}(?:,[0-9]{3})*\.[0-9]{2}) *")


class Profile(TypedDict):
    rows: int
    files: int
    months: dict[str, int]
    suppliers_hashed: int
    rows_hashed: int
    rows_redacted: int


class SpendError(StepError):
    """A served file is not a month of spend this step knows."""


def names_someone(text: str) -> bool:
    """Whether a description names a person by title, attention or initials."""
    return bool(TITLED.search(text) or INITIALLED.search(text))


def squashed(text: str) -> tuple[str, set[int], set[int]]:
    """`text` as letters and digits alone, accents dropped and case folded, with where its words
    start and end."""
    out, starts, ends, inside = "", set(), set(), False
    for c in unicodedata.normalize("NFKD", text).casefold():
        if unicodedata.combining(c):
            continue
        if c.isalnum() != inside:
            (starts if not inside else ends).add(len(out))
        inside = c.isalnum()
        out += c if inside else ""
    return out, starts, {*ends, len(out)}


class Spellings:
    """Hashed names however spaced or cased, in either word order: one of five or more characters
    found where a word starts, a shorter one only as whole words."""

    def __init__(self, names: set[str]) -> None:
        found = set()
        for name in names:
            parts = re.findall(r"\w+", name)
            found |= {squashed(" ".join(parts))[0], squashed(" ".join(reversed(parts)))[0]}
        found.discard("")
        self.short = {f for f in found if len(f) < 5}
        self.found = found
        long = sorted(found - self.short, key=len, reverse=True)
        self.long = re.compile("|".join(map(re.escape, long))) if long else None

    def in_(self, cell: str) -> bool:
        text, starts, ends = squashed(cell)
        if self.long and any(self.long.match(text, at) for at in starts):
            return True
        return any(
            text.startswith(f, at) and at + len(f) in ends for f in self.short for at in starts
        )

    def as_words(self, cell: str) -> bool:
        """Whether a hashed name stands as whole words in `cell`, whatever its length."""
        text, starts, ends = squashed(cell)
        return any(text[at:end] in self.found for at in starts for end in ends)


def decoded(source: str, raw: bytes) -> str:
    """A served file's text: most months are Windows-1252, some UTF-8 behind a byte-order mark."""
    encoding = "utf-8-sig" if raw.startswith(codecs.BOM_UTF8) else "cp1252"
    try:
        return raw.decode(encoding)
    except UnicodeDecodeError:
        raise SpendError(f"{source}: not {encoding}") from None


def read_month(source: str, raw: bytes) -> tuple[str, list[dict[str, str]]]:
    """One served file's month (`YYYY-MM`) and rows under `SERVED`'s names."""
    reader = csv.reader(io.StringIO(decoded(source, raw), newline=""))
    if tuple(next(reader, ())) not in LAYOUTS:
        raise SpendError(f"{source}: an unknown layout")
    rows, months = [], set()
    for position, cells in enumerate(reader, 1):
        where = f"{source} row {position}"
        if len(cells) != len(SERVED):
            raise SpendError(f"{where}: {len(cells)} fields")
        row = dict(zip(SERVED, cells, strict=True))
        # The family is also served as `Department For Transport`, or with a trailing space.
        row["department_family"] = row["department_family"].strip()
        if row["department_family"].casefold() != FAMILY.casefold():
            raise SpendError(f"{where}: a paying body the step does not know")
        row["department_family"] = FAMILY
        if row["entity"] not in BODIES:
            raise SpendError(f"{where}: a paying body the step does not know")
        day = DATE.fullmatch(row["date"])
        try:
            if day is None:
                raise ValueError
            date(int(day[3]), int(day[2]), int(day[1]))
        except ValueError:
            raise SpendError(f"{where}: the date is not a dd/mm/yyyy day") from None
        months.add(f"{day[3]}-{day[2]}")
        amount = AMOUNT.fullmatch(row["amount"])
        if amount is None:
            raise SpendError(f"{where}: the amount is not £ with thousands commas and pence")
        row["amount"] = amount[1].replace(",", "")
        row["source_file"], row["source_row"] = source, str(position)
        rows.append(row)
    if len(months) != 1:
        raise SpendError(f"{source}: dates from more than one month, or none")
    return months.pop(), rows


def transaction_hasher(env: Mapping[str, str] | None = None) -> Callable[[str, str], str]:
    """Hashes a paying body's transaction number, so one transaction gets one hash."""
    as_id = identifier_hasher(env)
    return lambda body, number: as_id(f"{body}\0{number.strip()}")


def leading(names: set[str], firms: set[str]) -> set[str]:
    """Names that lead a clear firm as whole words (`Deloitte` of `Deloitte LLP`), so name the same
    organisation, unless a word marks a person."""
    heads = [(text, ends) for text, _, ends in map(squashed, firms)]
    return {
        n
        for n in names
        if (bare := squashed(n)[0])
        and not marks_a_person(normalise(n))
        and not carries_person_evidence(n)
        and any(text.startswith(bare) and len(bare) in ends for text, ends in heads)
    }


def scrub(rows: list[dict[str, str]], register: Register, env: Mapping[str, str] | None) -> None:
    """Hashes people and hidden transactions in place; blanks free text naming them."""
    as_person, as_id = person_hasher(env), transaction_hasher(env)
    introduced = {m["name"] for row in rows for m in INITIALLED.finditer(row["item_text"])}
    suppliers = {row["supplier"] for row in rows}
    known = (*BODIES, *register.vouched(suppliers))
    firms = {s for s in suppliers if is_organisation(s, known)}
    named: set[str] = set()
    # A firm holding a hashed name as whole words would show it: it is hashed too, and so are the
    # names it alone let through.
    while True:
        clear = firms | leading(suppliers - firms - named, firms)
        within = Spellings({s for s in suppliers - clear if normalise(s) != REDACTED})
        if not (holding := {s for s in firms - set(BODIES) if within.as_words(s)}):
            break
        firms -= holding
        named |= holding
    hashed: set[str] = set()
    hidden: set[tuple[str, str]] = set()
    for row in rows:
        supplier = normalise(row["supplier"])
        redacted = supplier == REDACTED
        if redacted or (supplier and row["supplier"] not in clear):
            if not redacted:
                hashed.add(row["supplier"])
                row["supplier"] = as_person(row["supplier"])
            hidden.add((row["entity"], row["transaction_number"].strip()))
        if redacted or (supplier and row["supplier"] not in firms):  # a bare name keeps no details
            for column in PERSONAL:
                row[column] = ""
    for row in rows:
        number = row["transaction_number"].strip()
        if number not in PLACEHOLDERS and (row["entity"], number) in hidden:
            row["transaction_number"] = as_id(row["entity"], number)
    found, spellings = HashedNames(hashed | introduced), Spellings(hashed | introduced)
    for row in rows:
        for column in FREE_TEXT:
            if row[column] and (found.in_any_order(row[column]) or spellings.in_(row[column])):
                row[column] = ""
        item = row["item_text"]
        if item and (found.cut_short(item) or names_someone(item) or introduces_a_person(item)):
            row["item_text"] = ""


def step(
    files: Mapping[str, bytes],
    env: Mapping[str, str] | None = None,
    register: Register | None = None,
) -> bytes:
    """Lands the verified months, by URL, as one Parquet set; `register` defaults to the landed."""
    hash_key(env)  # refuses before any row is read
    register = Register.landed() if register is None else register
    rows, seen = [], set()
    for url, raw in files.items():
        source = Path(urlsplit(url).path).name
        month, month_rows = read_month(source, raw)
        if month in seen:
            raise SpendError(f"{source}: a second file for {month}")
        seen.add(month)
        rows += month_rows
    if sorted(seen) != MONTHS:
        raise SpendError(
            f"{len(seen)} months, not the {len(MONTHS)} of fiscal {YEARS[0]} to {YEARS[-1]}"
        )
    scrub(rows, register, env)
    out = io.StringIO()
    writer = csv.DictWriter(out, COLUMNS, quoting=csv.QUOTE_ALL)
    writer.writeheader()
    writer.writerows(rows)
    dtype = {c: "BIGINT" if c == "source_row" else "VARCHAR" for c in COLUMNS}
    return parquet_from_csv(out.getvalue(), dtype=dtype)


def profile(path: Path) -> Profile:
    """The landed set's rows per month, and what its scrub hashed, counted."""
    con = duckdb.connect()
    con.read_parquet(str(path)).create_view("s")

    def one(sql: str) -> int:
        row = con.execute(sql).fetchone()
        if row is None:
            raise SpendError(f"no answer from {sql!r}")
        return int(row[0])

    months = con.execute(
        "SELECT substr(date, 7, 4) || '-' || substr(date, 4, 2) AS month, count(*)"
        " FROM s GROUP BY month ORDER BY month"
    ).fetchall()
    return Profile(
        rows=one("SELECT count(*) FROM s"),
        files=one("SELECT count(DISTINCT source_file) FROM s"),
        months={str(m): int(n) for m, n in months},
        suppliers_hashed=one(
            "SELECT count(DISTINCT supplier) FROM s WHERE supplier LIKE 'person:%'"
        ),
        rows_hashed=one("SELECT count(*) FROM s WHERE supplier LIKE 'person:%'"),
        rows_redacted=one("SELECT count(*) FROM s WHERE supplier = 'REDACTED'"),
    )
