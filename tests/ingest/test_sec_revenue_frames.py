"""The revenue frames step (`ingest/filings/frames.py`): the listed rows, or a refusal."""

import json
from pathlib import Path

import duckdb
import pytest

from ingest.filings import frames
from ingest.filings.facts import FilingsError

URL = "https://data.sec.gov/api/xbrl/frames/us-gaap/Revenues/USD/CY2024.json"
LISTED = ("27419",)


def frame(*facts: dict) -> bytes:
    return json.dumps(
        {"tag": "Revenues", "uom": "USD", "ccp": "CY2024", "data": list(facts)}
    ).encode()


def fact(cik: int, val: int = 106566000000) -> dict:
    return {"accn": "0000027419-26-000016", "cik": cik, "entityName": "A NAME", "loc": "US-MN",
            "start": "2024-02-04", "end": "2025-02-01", "val": val}  # fmt: skip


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
    "url",
    [URL.replace("USD", "EUR"), URL.replace("Revenues", "NetIncomeLoss"), URL.replace("CY", "")],
)
def test_the_step_refuses_what_is_not_an_annual_usd_revenue_frame(url: str) -> None:
    with pytest.raises(FilingsError, match="not an annual USD revenue frame"):
        frames.frames({url: frame(fact(27419))}, LISTED)
