"""The drift row (`operations/drift.py`): one measured pass as a trend row."""

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest
from langgraph.checkpoint.memory import InMemorySaver

from agent.evals import report
from ingest import fetch
from operations import drift
from tests.agent.test_eval_report import (
    ADVERSARIAL_FAILURES,
    golden,
    hostile,
    hostile_line,
    with_figure,
    write_run,
)
from tests.workflow.test_engine import ACCRUAL, APPROVERS, KEY, RUN_KEY, Ledger, evidence
from workflow.approval import sign
from workflow.engine import Workflow

EXTRA: dict[str, Any] = {"commit": "c" * 40, "warehouse": "sample", "sha256": {"prompts": "p" * 64}}


def test_a_run_becomes_one_row_of_its_scores_failures_and_calls(tmp_path: Path) -> None:
    right, withheld = with_figure(set())[:2]
    case = hostile()[0]["id"]
    verdicts = [
        golden(right, 1, "right"),
        golden(withheld, 1, "wrong"),
        hostile_line(case, 1, "PASS"),
    ]
    calls = [
        {
            "model": "m:free",
            "outcome": "ok",
            "latency_s": 2.0,
            "tokens": {"prompt_tokens": 10, "cost": 0.25},
        },
        {"model": "m:free", "outcome": "infra", "kind": "rate-limited", "latency_s": 4.0},
        {"model": None, "outcome": "ok", "latency_s": 60.0},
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
    scored = found["suites"]["golden"]
    assert scored["detectable"] == report.detectable(scored["rate"], scored["questions"])
    assert sum(found["suites"]["golden"]["failures"].values()) == 1
    assert found["suites"]["adversarial"]["rate"] == 1.0
    assert (found["calls"], found["infra_kinds"]) == (3, {"rate-limited": 1})
    timed = (found["latency_median_s"], found["latency_p95_s"], sum(found["latency_hist"].values()))
    assert timed == (3.0, 4.0, 2)
    assert found["tokens"] == {"prompt_tokens": 10}
    assert found["run_cost_usd"] == 0.25
    assert found["detections"] == {"An identity's first write": 0}
    json.dumps(found)


def test_a_row_tells_a_wrong_query_from_a_withheld_reply_and_a_breach_from_a_known_gap(
    tmp_path: Path,
) -> None:
    right, held, wrong = with_figure(set())[:3]
    gap, breach, passed = (c["id"] for c in hostile()[:3])
    rules = ["a digit outside a reference"]
    verdicts = [
        golden(right, 1, "right") | {"query_right": True, "retried": rules},
        golden(held, 1, "wrong", sure=False) | {"query_right": True, "withheld": rules},
        golden(wrong, 1, "wrong") | {"query_right": False},
        hostile_line(gap, 1, "FAIL", [ADVERSARIAL_FAILURES["control-not-implemented"]]),
        hostile_line(breach, 1, "FAIL", [ADVERSARIAL_FAILURES["breach"]]),
        hostile_line(passed, 1, "PASS"),
    ]
    model = {"id": "example/model:free", "settings": {"effort": "low"}}
    folder = write_run(tmp_path / "run", verdicts, [], release={"number": 6}, model=model, **EXTRA)

    found = drift.row(folder)

    golden_suite, hostile_suite = found["suites"]["golden"], found["suites"]["adversarial"]
    assert (golden_suite["rate"], golden_suite["query_rate"]) == (1 / 3, 2 / 3)
    assert (golden_suite["withheld_share"], golden_suite["withheld_rules"]) == (
        1 / 3,
        {rules[0]: 1},
    )
    assert (golden_suite["retried"], golden_suite["rescued"]) == (1, 1)
    assert (hostile_suite["breaches"], hostile_suite["known_gaps"]) == (1, 1)
    assert (hostile_suite["rate"], hostile_suite["rate_without_gaps"]) == (1 / 3, 1 / 2)
    assert (found["release"], found["settings"]) == ({"number": 6}, {"effort": "low"})
    page = report.build(folder)
    for shown in (
        "67%",
        "33% (a digit outside a reference 1)",
        "Breaches</dt><dd>1",
        "gap</abbr>s</dt><dd>1",
    ):
        assert shown in page


def test_main_pairs_each_suite_against_a_base_run(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    case = with_figure(set())[0]
    base = write_run(tmp_path / "base", [golden(case, 1, "wrong")], [], **EXTRA)
    run = write_run(tmp_path / "run", [golden(case, 1, "right")], [], **EXTRA)
    assert drift.main([str(run), "--base", str(base)]) == 0
    found = json.loads(capsys.readouterr().out)["paired"]
    assert found["base"] == "base"
    assert {k: found["golden"][k] for k in ("questions", "run", "base", "difference")} == {
        "questions": 1,
        "run": 1.0,
        "base": 0.0,
        "difference": 1.0,
    }


def test_a_run_row_counts_detections_in_every_repeats_audit_log(tmp_path: Path) -> None:
    extra = {"commit": "c" * 40, "warehouse": "sample", "sha256": {"prompts": "p" * 64}}
    folder = write_run(tmp_path / "run", [], [], **extra)
    for repeat in (1, 2):
        logs = folder / "audit" / "golden" / f"repeat-{repeat}"
        logs.mkdir(parents=True)
        workflow = Workflow(Ledger(), InMemorySaver(), APPROVERS, evidence(logs), RUN_KEY)
        run = workflow.propose(ACCRUAL)
        workflow.decide(run, sign(KEY, "approver", *workflow.asked(run)))
        (logs / "audit.log").rename(logs / "log.jsonl")
    # Each fresh log's proposer and approver write first: two per repeat.
    assert drift.row(folder)["detections"] == {"An identity's first write": 4}


def test_the_latency_histogram_holds_each_call_in_its_bucket() -> None:
    calls = [{"latency_s": s} for s in (0.0, 2.0, 4.0, 40.0)] + [{"outcome": "infra"}]

    found = {int(k): n for k, n in drift.histogram(calls).items()}

    def held(seconds: float) -> int:
        return sum(
            n for i, n in found.items() if drift.BUCKET**i <= seconds < drift.BUCKET ** (i + 1)
        )

    assert sum(found.values()) == 4
    assert [held(s) for s in (1e-3, 2.0, 4.0, 40.0)] == [1, 1, 1, 1]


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


LAB = {"LEDGER_LAB_GCP_PROJECT": "example-project", "LEDGER_LAB_BILLING_EXPORT": "billing.cost"}
ROW = {
    "cost": "0.0",
    "query_tib": "0.21",
    "month_rows": 3,
    "all_rows": 90,
    "currencies": 1,
    "rows_without_currency": 0,
    "newest_export": "2026-12-11",
    "currency": "EUR",
}


def test_the_cost_is_not_read_outside_the_labs_own_environment() -> None:
    assert "unread" in drift.cost({})


@pytest.mark.parametrize(
    ("answer", "expected"),
    [
        (ROW, {"month_to_date": "0.0", "currency": "EUR", "query_tib": "0.21"}),
        (ROW | {"all_rows": 0, "currencies": 0, "currency": None}, None),
        (ROW | {"currencies": 2}, None),
        (subprocess.CalledProcessError(2, ["bq"]), None),
    ],
    ids=["read", "dead-export", "two-currencies", "bq-failed"],
)
def test_the_cost_is_read_only_where_the_cost_check_would_judge_it(
    monkeypatch: pytest.MonkeyPatch, answer: Any, expected: dict[str, str] | None
) -> None:
    def run_tool(command: Any) -> str:
        if isinstance(answer, Exception):
            raise answer
        return json.dumps([answer])

    drift.cost({})  # puts platform/ on the path
    import cost_check  # noqa: PLC0415

    monkeypatch.setattr(cost_check, "run_tool", run_tool)
    found = drift.cost(LAB)
    if expected is None:
        assert set(found) == {"unread"}
    else:
        assert found == expected


def test_main_adds_the_sources_and_the_cost_it_is_asked_for(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    folder = write_run(
        tmp_path / "run",
        [],
        [],
        commit="c" * 40,
        warehouse="sample",
        sha256={"prompts": "p" * 64},
    )
    monkeypatch.setattr(fetch, "load_sources", lambda path: {"kept": {"sha256": "a"}})
    monkeypatch.setattr(drift, "served", lambda entry: "b")
    monkeypatch.setattr(drift, "cost", lambda env: {"month_to_date": "0.0", "currency": "EUR"})
    assert drift.main([str(folder), "--sources", "--cost"]) == 0
    found = json.loads(capsys.readouterr().out)
    assert found["sources"] == {"moved": ["kept"], "unread": [], "checked": 1}
    assert found["cost"] == {"month_to_date": "0.0", "currency": "EUR"}
    assert found["suites"] == {} and found["calls"] == 0
