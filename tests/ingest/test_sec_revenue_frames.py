"""The revenue frames step (`ingest/filings/frames.py`): the listed rows, or a refusal."""

import json
from pathlib import Path

import duckdb
import pytest

from ingest.filings import frames
from ingest.filings.facts import FilingsError

URL = "https://data.sec.gov/api/xbrl/frames/us-gaap/Revenues/USD/CY2024.json"
LISTED = ("27419",)


def frame(*facts: dict, tag: str = "Revenues", ccp: str = "CY2024") -> bytes:
    return json.dumps({"tag": tag, "uom": "USD", "ccp": ccp, "data": list(facts)}).encode()


def fact(cik: int, val: int = 106566000000, end: str = "2025-02-01") -> dict:
    return {"accn": "0000027419-26-000016", "cik": cik, "entityName": "A NAME", "loc": "US-MN",
            "start": "2024-02-04", "end": end, "val": val}  # fmt: skip


def test_the_step_lands_the_listed_companies_rows_without_their_names(tmp_path: Path) -> None:
    landed = tmp_path / frames.SET
    landed.write_bytes(frames.step({URL: frame(fact(27419), fact(2098, 1))}, LISTED))
    with duckdb.connect() as con:
        rows = con.execute("select * from read_parquet(?)", [str(landed)]).fetchall()
        columns = [d[0] for d in con.description]
    assert columns == list(frames.COLUMNS)
    assert rows == [
        ("27419", "Revenues", "2024", "2024-02-04", "2025-02-01", "106566000000",
         "0000027419-26-000016"),
    ]  # fmt: skip


@pytest.mark.parametrize(
    ("files", "refusal"),
    [
        ({URL.replace("USD", "EUR"): frame(fact(27419))}, "not an annual USD revenue frame"),
        ({URL: frame(fact(27419), ccp="CY2023")}, "the frame served is"),
        ({URL: frame(fact(27419), fact(27419))}, "served twice"),
        ({URL: frame(fact(27419, end="2025-02"))}, "a period that is not dates"),
        ({URL: frame(fact(2098))}, "no figure for the listed companies"),
    ],
)
def test_the_step_refuses_a_frame_it_cannot_check(files: dict, refusal: str) -> None:
    with pytest.raises(FilingsError, match=refusal):
        frames.frames(files, LISTED)
