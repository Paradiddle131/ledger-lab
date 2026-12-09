"""The GLEIF legal-entity register step: lands its records for the vendors' countries, screened.

Records that may name a person are left out before anything is written.
"""

import csv
import io
import json
import tempfile
import zipfile
from collections import Counter
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import BinaryIO, TypedDict

import duckdb

from ingest.individuals import is_organisation

COUNTRIES = ("GB", "NL", "US")
SOLE_PROPRIETOR = "SOLE_PROPRIETOR"
CATEGORIES = frozenset(
    {"GENERAL", "FUND", "BRANCH", "RESIDENT_GOVERNMENT_ENTITY", "INTERNATIONAL_ORGANIZATION"}
)
# Sole proprietorships by GLEIF legal-form code.
SOLE_PROPRIETORSHIPS = {
    "4QXM": "eenmanszaak (NL)",
    "88XU": "sole proprietorship (US-MI)",
    "AREY": "sole proprietorship (US-KS)",
    "EQAQ": "sole proprietorship (US-AK)",
    "XHT1": "sole proprietorship (US-MD)",
}
# Partnerships by GLEIF code; a Dutch EEIG (5WU6) is a legal person, so not listed.
PARTNERSHIPS = {
    "62Y3": "vennootschap onder firma (NL)",
    "9AAK": "maatschap (NL)",
    "CODH": "commanditaire vennootschap (NL)",
    "UNJ2": "rederij (NL)",
    "1CZS": "general partnership (US-UT)",
    "456O": "partnership (US-VA)",
    "6JCE": "general partnership (US-ND)",
    "7TJ1": "general partnership (US-TN)",
    "7U8S": "general partnership (US-KS)",
    "8PUO": "foreign partnership (US-LA)",
    "8YBQ": "general partnership (US-MS)",
    "95OK": "general partnership (US-OH)",
    "B38Q": "general partnership (US-HI)",
    "DEMP": "general partnership (US-MN)",
    "EBP8": "general partnership (US-KY)",
    "KFPS": "domestic general partnership (US-NE)",
    "NK3V": "general partnership (US-MI)",
    "O6QP": "domestic partnership (US-LA)",
    "QF4W": "partnership (US-DE)",
    "R2PI": "general partnership (US-MD)",
    "R3J6": "foreign general partnership (US-NE)",
    "RSWJ": "general partnership (US-AZ)",
    "SQ7B": "general partnership (US-CA)",
    "UK9P": "general partnership (US-ID)",
    "WNKG": "partnership (US-AK)",
}
NO_LEGAL_FORM = frozenset({"", "8888", "9999"})
# Refuses a hostile archive before any decompression.
MAX_UNZIPPED = 6 * 1024**3
SERVED_COUNTRY = "Entity.LegalAddress.Country"
SERVED_CATEGORY = "Entity.EntityCategory"
SERVED_LEGAL_FORM = "Entity.LegalForm.EntityLegalFormCode"
SERVED_LEGAL_NAME = "Entity.LegalName"
OTHER_NAMES = tuple(
    f"Entity.{group}.{name}.{n}"
    for group, name in (
        ("OtherEntityNames", "OtherEntityName"),
        ("TransliteratedOtherEntityNames", "TransliteratedOtherEntityName"),
    )
    for n in range(1, 6)
)

SERVED_COLUMNS: tuple[str, ...] = (
    "LEI",
    SERVED_LEGAL_NAME,
    "Entity.LegalName.xmllang",
    *(f"{name}{part}" for name in OTHER_NAMES for part in ("", ".xmllang", ".type")),
    SERVED_COUNTRY,
    "Entity.LegalJurisdiction",
    SERVED_CATEGORY,
    SERVED_LEGAL_FORM,
    "Entity.LegalForm.OtherLegalForm",
    "Entity.EntityStatus",
    "Registration.RegistrationStatus",
    "Registration.LastUpdateDate",
)


class LegalEntitiesError(ValueError):
    """A served file that is not the golden copy this step expects."""


def landed_name(served: str) -> str:
    """A served column's landed name: every dot an underscore."""
    return served.replace(".", "_")


def landed_columns(served: Sequence[str]) -> tuple[str, ...]:
    """The landed names of served columns, refused when two of them would share one."""
    landed = tuple(landed_name(c) for c in served)
    if len(set(landed)) != len(landed):
        shared = sorted({n for n in landed if landed.count(n) > 1})
        raise LegalEntitiesError(f"the served columns would land under one name: {shared}")
    return landed


COLUMNS = landed_columns(SERVED_COLUMNS)
COUNTRY = landed_name(SERVED_COUNTRY)
CATEGORY = landed_name(SERVED_CATEGORY)
LEGAL_FORM = landed_name(SERVED_LEGAL_FORM)
LEGAL_NAME = landed_name(SERVED_LEGAL_NAME)
# Each counted even at zero.
REASONS = (
    "sole proprietor category",
    "unknown or blank category",
    *(f"sole proprietorship {code}" for code in SOLE_PROPRIETORSHIPS),
    *(f"partnership {code}" for code in PARTNERSHIPS),
    *(f"no legal form, {country}" for country in COUNTRIES),
)


class Profile(TypedDict):
    rows_by_country: dict[str, int]
    left_out: dict[str, int]
    other_names_blanked: int
    still_to_leave_out: dict[str, int]


def reason_to_leave_out(country: str, category: str, form: str, legal_name: str) -> str | None:
    """Why a record in a vendor's country may name a person, or None when it lands."""
    if category == SOLE_PROPRIETOR:
        return "sole proprietor category"
    if category not in CATEGORIES:
        return "unknown or blank category"
    if form in SOLE_PROPRIETORSHIPS:
        return f"sole proprietorship {form}"
    if form in PARTNERSHIPS:
        return f"partnership {form}"
    if form in NO_LEGAL_FORM and not is_organisation(legal_name):
        return f"no legal form, {country}"
    return None


def _blank_people(row: list[str], names: Sequence[int]) -> int:
    """Blank other names that are not organisations; count them."""
    blanked = 0
    for at in names:
        if row[at] and not is_organisation(row[at]):
            row[at : at + 3] = ["", "", ""]
            blanked += 1
    return blanked


def _member(raw: bytes | BinaryIO) -> tuple[zipfile.ZipFile, zipfile.ZipInfo]:
    try:
        archive = zipfile.ZipFile(io.BytesIO(raw) if isinstance(raw, bytes) else raw)
    except zipfile.BadZipFile as error:
        raise LegalEntitiesError("the served file is not a ZIP archive") from error
    members = archive.infolist()
    if len(members) != 1 or not members[0].filename.endswith(".csv"):
        raise LegalEntitiesError("the archive does not hold exactly one CSV file")
    if members[0].file_size > MAX_UNZIPPED:
        raise LegalEntitiesError(
            f"the archive declares {members[0].file_size} bytes unzipped, over {MAX_UNZIPPED}"
        )
    return archive, members[0]


def _screen(
    records: Iterable[list[str]],
    header: list[str],
    out: io.TextIOBase,
    served: Sequence[str] = SERVED_COLUMNS,
) -> Counter[str]:
    """Write the screened records under their landed names; count what was left out."""
    landed = landed_columns(served)
    missing = [column for column in served if column not in header]
    if missing:
        raise LegalEntitiesError(f"the served file lacks the columns {missing}")
    keep = [header.index(column) for column in served]
    country, category, form, name = (
        header.index(c)
        for c in (SERVED_COUNTRY, SERVED_CATEGORY, SERVED_LEGAL_FORM, SERVED_LEGAL_NAME)
    )
    names = [list(served).index(other) for other in OTHER_NAMES]
    counts: Counter[str] = Counter({reason: 0 for reason in (*REASONS, "other names blanked")})
    writer = csv.writer(out)
    writer.writerow(landed)
    for row in records:
        if row[country] not in COUNTRIES:
            continue
        reason = reason_to_leave_out(row[country], row[category], row[form], row[name])
        if reason:
            counts[reason] += 1
            continue
        landing = [row[i] for i in keep]
        counts["other names blanked"] += _blank_people(landing, names)
        writer.writerow(landing)
    return counts


def step(raw: bytes | BinaryIO) -> bytes:
    """Land the verified archive's screened records for the vendors' countries as Parquet."""
    # Imported here: the kit imports this module to register its step.
    from ingest.fetch import work_folder

    archive, member = _member(raw)
    with (
        archive.open(member) as served,
        tempfile.TemporaryDirectory(dir=work_folder(), prefix=".gleif-legal-entities.") as work,
    ):
        reader = csv.reader(io.TextIOWrapper(served, encoding="utf-8", newline=""))
        kept, parquet = Path(work, "entities.csv"), Path(work, "entities.parquet")
        with kept.open("w", newline="", encoding="utf-8") as out:
            counts = _screen(reader, next(reader, []), out)
        con = duckdb.connect()
        con.read_csv(
            str(kept), header=True, all_varchar=True, sep=",", quotechar='"', escapechar='"'
        ).create_view("kept")
        metadata = json.dumps(dict(counts))
        con.execute(
            f"COPY kept TO '{parquet}' (FORMAT parquet, KV_METADATA {{'left out': '{metadata}'}})"
        )
        return parquet.read_bytes()


def profile(path: Path) -> Profile:
    """Summarise a landed file, including records still to leave out."""
    con = duckdb.connect()
    con.read_parquet(str(path)).create_view("e")
    stored = con.execute(
        "SELECT value FROM parquet_kv_metadata(?) WHERE key = 'left out'", [str(path)]
    ).fetchone()
    if stored is None:
        raise LegalEntitiesError("the landed file does not say what the step left out")
    left_out: dict[str, int] = json.loads(bytes(stored[0]).decode())
    blanked = left_out.pop("other names blanked")
    landed = con.execute(
        f'SELECT "{COUNTRY}", "{CATEGORY}", coalesce("{LEGAL_FORM}", \'\'),'  # noqa: S608
        f" coalesce(\"{LEGAL_NAME}\", '') FROM e"
    ).fetchall()
    still = Counter(reason for r in landed if (reason := reason_to_leave_out(*r)))
    by_country = con.execute(f'SELECT "{COUNTRY}", count(*) FROM e GROUP BY 1').fetchall()  # noqa: S608
    return Profile(
        rows_by_country={str(k): int(v) for k, v in by_country},
        left_out=left_out,
        other_names_blanked=blanked,
        still_to_leave_out=dict(still),
    )
