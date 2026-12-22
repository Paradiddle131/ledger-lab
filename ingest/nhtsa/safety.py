"""NHTSA's vehicle complaints and safety recalls, as they land.

The publisher's `CMPL.txt` and `RCL.txt` give the layouts. A complaint's text lands cleaned; its
city, vehicle number and dealer never do.
"""

import csv
import io
import zipfile

from ingest import StepError
from ingest.personal import DetectorError, cleaned
from ingest.scrub import parquet_from_csv

# Landed column -> its place in the served row.
COMPLAINT_FIELDS = 51
COMPLAINTS = {
    "cmplid": 0,
    "odino": 1,
    "maketxt": 3,
    "modeltxt": 4,
    "yeartxt": 5,
    "crash": 6,
    "faildate": 7,
    "fire": 8,
    "injured": 9,
    "deaths": 10,
    "compdesc": 11,
    "ldate": 16,
    "cdescr": 19,
    "prod_type": 45,
}
RECALL_FIELDS = 29
RECALLS = {
    "record_id": 0,
    "campno": 1,
    "maketxt": 2,
    "modeltxt": 3,
    "yeartxt": 4,
    "compname": 6,
    "mfgname": 7,
    "rcltypecd": 10,
    "potaff": 11,
    "rcdate": 15,
    "desc_defect": 19,
    "conequence_defect": 20,
    "corrective_action": 21,
    "do_not_drive": 27,
}


def _rows(raw: bytes, fields: int, kept: dict[str, int]) -> list[dict[str, str]]:
    """The one file's rows, cut to `kept`."""
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        members = archive.namelist()
        if len(members) != 1:
            raise StepError(f"the archive holds {len(members)} files, not one")
        lines = archive.read(members[0]).decode("utf-8").replace("\r\n", "\n").split("\n")
    rows = [line.split("\t") for line in lines if line]
    if any(len(row) != fields for row in rows):
        raise StepError(f"a row does not hold the layout's {fields} fields")
    return [{name: row[at] for name, at in kept.items()} for row in rows]


def _parquet(rows: list[dict[str, str]], columns: dict[str, int]) -> bytes:
    out = io.StringIO()
    writer = csv.DictWriter(out, list(columns), quoting=csv.QUOTE_ALL, lineterminator="\n")
    writer.writeheader()
    writer.writerows(rows)
    return parquet_from_csv(out.getvalue(), all_varchar=True, quotechar='"', escapechar='"')


def complaints_step(raw: bytes) -> bytes:
    """Every served row, one per complaint, product and part, its text cleaned."""
    rows = _rows(raw, COMPLAINT_FIELDS, COMPLAINTS)
    texts = sorted({row["cdescr"] for row in rows})
    vehicles = {row[name] for row in rows for name in ("maketxt", "modeltxt")}
    vehicles |= {f"{row['maketxt']} {row['modeltxt']}" for row in rows}
    try:
        clean = dict(zip(texts, cleaned(texts, vehicles), strict=True))
    except DetectorError as error:
        raise StepError(str(error)) from None
    return _parquet([row | {"cdescr": clean[row["cdescr"]]} for row in rows], COMPLAINTS)


def recalls_step(raw: bytes) -> bytes:
    """Every served row, one per recall, vehicle and part."""
    return _parquet(_rows(raw, RECALL_FIELDS, RECALLS), RECALLS)
