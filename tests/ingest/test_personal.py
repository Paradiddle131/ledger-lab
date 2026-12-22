"""Free text lands with its people's names, phone numbers, emails and vehicle numbers removed.

The texts are invented. The detector itself runs over the landed texts (marker `landed`)."""

import re
from pathlib import Path

import duckdb
import pytest
from conftest import landed_file

from ingest import personal
from ingest.personal import REMOVED, SHAPES, DetectorError, cleaned

CALL = "Jane Example at Harbor said call 555-010-0199."


def finds(text: str, *parts: tuple[str, str]) -> list[tuple[int, int, str]]:
    return [(text.index(p), text.index(p) + len(p), kind) for p, kind in parts]


def answers(
    monkeypatch: pytest.MonkeyPatch, by_text: dict[str, list[tuple[int, int, str]]]
) -> None:
    """A detector that finds these and nothing in any other text."""
    monkeypatch.setattr(personal, "spans", lambda texts: [by_text.get(t, []) for t in texts])


def test_each_find_is_replaced_and_a_known_name_is_kept(monkeypatch: pytest.MonkeyPatch) -> None:
    found = finds(
        CALL, ("Jane Example", "PERSON"), ("Harbor", "PERSON"), ("555-010-0199", "PHONE_NUMBER")
    )
    answers(monkeypatch, {CALL: found})
    assert cleaned([CALL, "No one."], {"HARBOR"}) == [
        f"{REMOVED} at Harbor said call {REMOVED}.",
        "No one.",
    ]
    assert cleaned([CALL, "No one."])[0] == f"{REMOVED} at {REMOVED} said call {REMOVED}."


def test_a_removed_full_name_goes_wherever_it_is_repeated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    text = "Dana Example, then Will called. I told Dana Example. Will it stop?"
    answers(monkeypatch, {text: finds(text, ("Dana Example", "PERSON"), ("Will", "PERSON"))})
    assert cleaned([text]) == [f"{REMOVED}, then {REMOVED} called. I told {REMOVED}. Will it stop?"]


def test_a_known_name_excuses_only_a_person_find(monkeypatch: pytest.MonkeyPatch) -> None:
    answers(monkeypatch, {CALL: finds(CALL, ("555-010-0199", "SEVERAL"))})
    assert REMOVED in cleaned([CALL], {"555-010-0199"})[0]


def test_a_find_uncovered_by_a_replaced_one_is_replaced_too(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    once = CALL.replace("Jane Example", REMOVED)
    first, then = finds(CALL, ("Jane Example", "PERSON")), finds(once, ("Harbor", "PERSON"))
    answers(monkeypatch, {CALL: first, once: then})
    twice = once.replace("Harbor", REMOVED)
    assert cleaned([CALL, "No one.", CALL]) == [twice, "No one.", twice]


def test_a_text_that_never_comes_clean_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(personal, "spans", lambda texts: [[(0, 1, "PERSON")] for _ in texts])
    with pytest.raises(DetectorError, match="after 10 passes"):
        cleaned([CALL])


def test_overlapping_finds_are_replaced_once() -> None:
    assert personal._apart([(5, 9, "PERSON"), (0, 6, "EMAIL_ADDRESS"), (9, 12, "PERSON")]) == [
        (0, 9, "SEVERAL"),
        (9, 12, "PERSON"),
    ]


STAND_IN = """
import sys
from pathlib import Path

class UnbuiltError(RuntimeError): ...

def environment(group, *, offline):
    assert (group, offline) == ("privacy", False)
    if {unbuilt}: raise UnbuiltError("uv could not build it")
    return Path("built")

def command(folder, *argv): return [sys.executable, "-c", {script!r}]

def run_environment(folder, env): return env
"""
ANSWERS = """
import json, os, sys
texts = json.load(sys.stdin)
if {"LEDGER_LAB_HASH_KEY", "CLOUDSDK_AUTH_ACCESS_TOKEN"} & set(os.environ): sys.exit(1)
print(json.dumps([[[0, 4, "PERSON"]] if t.startswith("Jane") else [] for t in texts]))
"""
FAILS = "import sys; print(sys.stdin.read(), file=sys.stderr); sys.exit(1)"


def stand_in(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, **kwargs: object) -> None:
    path = tmp_path / "group_env.py"
    path.write_text(STAND_IN.format(**{"unbuilt": False, "script": FAILS} | kwargs))
    monkeypatch.setattr(personal, "GROUP_ENV", path)


def test_the_texts_go_to_the_detectors_own_environment_without_our_keys(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stand_in(tmp_path, monkeypatch, script=ANSWERS)
    monkeypatch.setenv("LEDGER_LAB_HASH_KEY", "invented")
    monkeypatch.setenv("CLOUDSDK_AUTH_ACCESS_TOKEN", "invented")
    assert cleaned([CALL]) == [f"{REMOVED}{CALL[4:]}"]


@pytest.mark.parametrize("unbuilt", [True, False])
def test_no_text_comes_back_or_is_quoted_when_the_detector_cannot_run(
    unbuilt: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
) -> None:
    stand_in(tmp_path, monkeypatch, unbuilt=unbuilt)
    with pytest.raises(DetectorError) as failed:
        cleaned([CALL])
    assert "Jane" not in str(failed.value) + "".join(capfd.readouterr())


def test_a_detector_that_hangs_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    stand_in(tmp_path, monkeypatch, script="import time; time.sleep(60)")
    monkeypatch.setattr(personal, "TIMEOUT_SECONDS", 0.2)
    with pytest.raises(DetectorError, match="ran over"):
        cleaned([CALL])


def test_an_answer_for_fewer_texts_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(personal, "spans", lambda _: [])
    with pytest.raises(DetectorError, match="another number of texts"):
        cleaned([CALL])


# One text for each way a kind is written.
PLANTED = {
    "Jane Doe": "I spoke with Jane Doe, the service manager, on Monday.",
    "jane@example.com": "Write to jane@example.com for the photos.",
    "1ABCD23E4FG56789X": "The vehicle is 1ABCD23E4FG56789X, bought new.",
    "1ABCD23E4FG 567890": "My car is 1ABCD23E4FG 567890.",
    "2ABCD23E4FG567890": "Bought in May, VIN2ABCD23E4FG567890, new.",
    "3ABCD23E4FG567890": "Seen on 3ABCD23E4FG567890INCIDENT in May.",
    "4ABCD23E4FG56789O": "VIN: 4ABCD23E4FG56789OBOUGHT in May.",
    "555-010-0123": "The dealer said555-010-0123 is the number.",
    "2025550123": "Call me at 2025550123 please.",
    "(555)010-0199": "Please call (555)010-0199 about the brakes.",
    "OH 45000": "My home address is 123 Sample Place, Sampletown, OH 45000.",
    "124 Sample Place": "My address is 124 Sample Place in Sampletown.",
    "125 Sample Place": "I live at 125 Sample Place in Sampletown.",
    "7ABC123": "The car has license plate 7ABC123.",
    "8ABC123": "The car has an Iowa license plate (8ABC123) and failed.",
    "9ABC123": "The license plate number is 9ABC123.",
    "ABC 1234": "The license plate is ABC 1234 and it is blue.",
    "ABD 1234": "The license plate number: ABD 1234 was on it.",
}
# The others are for Presidio's own recognizers.
SHAPED = [t for k, t in PLANTED.items() if k not in ("Jane Doe", "jane@example.com", "2025550123")]


@pytest.mark.parametrize("text", SHAPED)
def test_a_shape_finds_each_number_address_and_plate(text: str) -> None:
    assert any(re.search(shape, text, re.IGNORECASE) for shape in SHAPES.values())


@pytest.mark.parametrize(
    "text",
    [
        "Rock hit the skid plate. The 2019 model leaks.",
        "Price tag, $45000 for this.",
        "The replacement 123456 failed at 45,000 miles.",
        "Case 1234567890123456 12345678 123 is open.",
        "Recall 25V-900 000, part 12-345-6789.",
    ],
)
def test_no_shape_finds_an_ordinary_sentence(text: str) -> None:
    assert not [kind for kind, shape in SHAPES.items() if re.search(shape, text, re.IGNORECASE)]


SAMPLED = 1000


@pytest.mark.landed
def test_the_detector_removes_each_kind_and_finds_nothing_in_the_landed_texts() -> None:
    with duckdb.connect() as con:
        path = str(landed_file("nhtsa-complaints"))
        texts = [
            text
            for (text,) in con.execute(
                "select distinct cdescr from read_parquet(?) order by md5(cdescr) limit ?",
                [path, SAMPLED],
            ).fetchall()
        ]
        known = {
            name.casefold()
            for row in con.execute(
                "select distinct maketxt, modeltxt, maketxt || ' ' || modeltxt"
                " from read_parquet(?)",
                [path],
            ).fetchall()
            for name in row
        }
    again = cleaned([*PLANTED.values(), *texts], known)
    for planted, text in zip(PLANTED, again, strict=False):
        assert planted not in text and REMOVED in text
    assert len(texts) == SAMPLED and again[len(PLANTED) :] == texts
