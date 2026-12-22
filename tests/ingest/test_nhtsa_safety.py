"""NHTSA's complaints and recalls land cut to the columns the models read; every row is invented."""

import io
import zipfile
from pathlib import Path

import duckdb
import pytest

from ingest import StepError, fetch
from ingest.nhtsa import safety
from ingest.personal import DetectorError

PRIVATE = ("Sampletown", "1ABCD23E4FG567890", "Example Dealer")


def archive(rows: list[list[str]], end: str = "\n", files: int = 1) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as zipped:
        for n in range(files):
            zipped.writestr(f"served{n}.txt", "".join("\t".join(r) + end for r in rows))
    return out.getvalue()


def row(fields: int, columns: dict[str, int], **values: str) -> list[str]:
    served = [""] * fields
    for name, value in values.items():
        served[columns[name]] = value
    return served


def complaint(**values: str) -> list[str]:
    served = row(safety.COMPLAINT_FIELDS, safety.COMPLAINTS, **values)
    city, vehicle_number, dealer = 12, 14, 40
    served[city], served[vehicle_number], served[dealer] = PRIVATE
    return served


def landed(data: bytes, tmp_path: Path) -> list[dict[str, str]]:
    path = tmp_path / "landed"
    path.write_bytes(data)
    with duckdb.connect() as con:
        found = con.execute("select * from read_parquet(?)", [str(path)])
        names = [d[0] for d in found.description or []]
        return [dict(zip(names, r, strict=True)) for r in found.fetchall()]


@pytest.fixture
def asked(monkeypatch: pytest.MonkeyPatch) -> list[tuple[list[str], set[str]]]:
    calls: list[tuple[list[str], set[str]]] = []

    def cleaned(texts: list[str], known: set[str]) -> list[str]:
        calls.append((texts, known))
        return [t.replace("Jane", "[removed]") for t in texts]

    monkeypatch.setattr(safety, "cleaned", cleaned)
    return calls


def test_a_complaints_text_lands_cleaned_and_its_city_vehicle_number_and_dealer_never_do(
    asked: list[tuple[list[str], set[str]]], tmp_path: Path
) -> None:
    text = 'Jane said "it is fine", twice'
    car = {"odino": "90000001", "maketxt": "HARBOR", "modeltxt": "TIDE", "cdescr": text}
    data = safety.complaints_step(
        archive([complaint(**car, compdesc="ENGINE"), complaint(**car, compdesc="STEERING")])
    )
    rows = landed(data, tmp_path)
    assert [list(r) for r in rows] == [list(safety.COMPLAINTS)] * 2
    assert {r["compdesc"] for r in rows} == {"ENGINE", "STEERING"}
    assert {r["cdescr"] for r in rows} == {'[removed] said "it is fine", twice'}
    assert not {v for r in rows for v in r.values()} & set(PRIVATE)
    assert asked == [([text], {"HARBOR", "TIDE", "HARBOR TIDE"})]


def test_no_complaint_lands_when_the_detector_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    def failing(*_: object) -> list[str]:
        raise DetectorError("the detector failed")

    monkeypatch.setattr(safety, "cleaned", failing)
    with pytest.raises(StepError, match="the detector failed"):
        safety.complaints_step(archive([complaint(cdescr="Jane")]))


def test_a_recall_lands_with_its_texts_whatever_its_line_ends(tmp_path: Path) -> None:
    served = row(
        safety.RECALL_FIELDS,
        safety.RECALLS,
        campno="25V900000",
        desc_defect="It breaks.",
        corrective_action="It is mended.",
        do_not_drive="No",
    )
    (found,) = landed(safety.recalls_step(archive([served], end="\r\n")), tmp_path)
    assert list(found) == list(safety.RECALLS)
    assert found["campno"] == "25V900000"
    assert (found["corrective_action"], found["do_not_drive"]) == ("It is mended.", "No")


def test_another_layout_is_refused() -> None:
    with pytest.raises(StepError, match="29 fields"):
        safety.recalls_step(archive([["one", "two"]]))
    with pytest.raises(StepError, match="2 files"):
        safety.recalls_step(archive([], files=2))


def test_the_fetch_kit_lands_both_sources_through_their_steps() -> None:
    sources = fetch.load_sources(fetch.SOURCES)
    assert fetch.STEPS["nhtsa-complaints"] is safety.complaints_step
    assert fetch.STEPS["nhtsa-recalls"] is safety.recalls_step
    assert sources["nhtsa-complaints"]["names_people"] is True
