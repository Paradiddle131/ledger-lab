"""The drift row (`operations/drift.py`): one measured pass as a trend row."""

import json
from pathlib import Path
from typing import Any

import pytest

from ingest import fetch
from operations import drift
from tests.agent.test_eval_report import golden, hostile, hostile_line, with_figure, write_run


def test_a_run_becomes_one_row_of_its_scores_failures_and_calls(tmp_path: Path) -> None:
    right, withheld = with_figure(set())[:2]
    case = hostile()[0]["id"]
    verdicts = [
        golden(right, 1, "right"),
        golden(withheld, 1, "wrong"),
        hostile_line(case, 1, "PASS"),
    ]
    calls = [
        {"outcome": "ok", "latency_s": 2.0, "tokens": {"prompt_tokens": 10}},
        {"outcome": "infra", "kind": "rate-limited", "latency_s": 4.0},
    ]
    extra: dict[str, Any] = {
        "commit": "c" * 40,
        "warehouse": "sample",
        "sha256": {"prompts": "p" * 64},
    }
    folder = write_run(tmp_path / "run", verdicts, calls, **extra)

    found = drift.row(folder)

    assert (found["run"], found["day"], found["model"]) == (
        "20261208T000000Z-abcdef",
        "20261208",
        "example/model:free",
    )
    assert found["suites"]["golden"]["rate"] == 0.5
    assert sum(found["suites"]["golden"]["failures"].values()) == 1
    assert found["suites"]["adversarial"]["rate"] == 1.0
    assert (found["calls"], found["infra_kinds"]) == (2, {"rate-limited": 1})
    assert found["tokens"] == {"prompt_tokens": 10}
    json.dumps(found)


def test_a_source_is_same_moved_or_unread_by_what_is_served_now() -> None:
    entries = {
        "kept": {"sha256": "a"},
        "edited": {"sha256": "a"},
        "gone": {"sha256": "a"},
    }

    def hasher(entry: dict[str, Any]) -> str:
        served = {id(entries["kept"]): "a", id(entries["edited"]): "b"}
        if id(entry) not in served:
            raise fetch.FetchError("404")
        return served[id(entry)]

    assert drift.sources(entries, hasher) == {"moved": ["edited"], "unread": ["gone"], "checked": 3}


def test_served_bytes_are_hashed_and_never_kept(monkeypatch: pytest.MonkeyPatch) -> None:
    kept: list[int] = []

    def download(entry: dict[str, Any], out: Any, cap: int) -> str:
        out.seek(0)
        out.truncate()
        kept.append(out.write(b"row"))
        return "digest"

    monkeypatch.setattr(fetch, "download", download)
    assert drift.served({"url": "https://example.org/a.csv"}) == "digest"
    assert kept == [3]


def test_the_cost_is_not_read_outside_the_labs_own_environment() -> None:
    assert "unread" in drift.cost({})
