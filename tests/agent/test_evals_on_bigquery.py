"""The golden set played on BigQuery (`agent/evals/on_bigquery.py`, `make evals ON=bigquery`), with
no GCP call: the BigQuery seams stood in by the persona databases over the committed samples, the
native agent by answers written here, and the seams' own BigQuery calls by the fake BigQuery of
`tests/agent/test_bigquery_mode.py`."""

import json
import time
from collections.abc import Callable, Iterator, Mapping
from dataclasses import replace
from datetime import date
from pathlib import Path
from typing import Any

import pytest

from access.bigquery import AGENT_VARIABLE
from agent import ask
from agent.evals import on_bigquery, runs, score
from agent.evals.on_bigquery import Seams, classify, figures_found, same_figure
from agent.model import VerifiedQuery
from agent.native import NATIVE_AGENT, NativeAgentError, NativeAnswer
from tests.agent.test_bigquery_mode import AGENT_ID, PROJECT
from tests.agent.test_bigquery_mode import Fake as FakeBigQuery

RIGHT = "duplicate-rows-as-the-payables-clerk"
RATE = 0.04054054054054054
ABSTAINS = "duplicate-rows-as-the-agent-operator"
MANY_ROWS = "constant-currency-by-basis-as-the-group-controller"


def lines(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text().splitlines()]


@pytest.fixture
def stand_in(warehouse: Path) -> Iterator[Seams]:
    """The own agent's seams over the persona databases of the samples' build: what the BigQuery
    seams do, on the local engine."""
    with score.personas_over(warehouse) as as_persona:

        def ran(persona: str, query: VerifiedQuery) -> score.Result | None:
            return score.rerun(as_persona(persona), query.id, query.sql)

        yield Seams(ask.AGENT, as_persona, None, ran, ran)


Native = Callable[[str, str, Mapping[str, str], frozenset[str]], NativeAnswer]


def answering(columns: tuple[str, ...], rows: tuple[tuple[Any, ...], ...]) -> Native:
    """A native agent whose every turn settles on this last result."""

    def answer(
        persona: str, question: str, labels: Mapping[str, str], handed: frozenset[str]
    ) -> NativeAnswer:
        return NativeAnswer(persona, question, "the answer", (), columns, rows, (), settled=True)

    return answer


def native(seams: Seams, mode: Native) -> Seams:
    return replace(seams, agent=NATIVE_AGENT, native=mode)


def played(tmp_path: Path, warehouse: Path, seams: Seams, case: str) -> tuple[Any, int]:
    run, _, code = runs.run_evals(tmp_path, warehouse, {}, case, bq=seams)
    return run, code


def test_the_own_agent_on_bigquery_is_scored_against_the_yardstick_run_in_the_same_case(
    warehouse: Path, tmp_path: Path, stand_in: Seams
) -> None:
    run, code = played(tmp_path, warehouse, stand_in, RIGHT)
    assert code == 0
    manifest = json.loads((run.path / "manifest.json").read_text())
    assert (manifest["warehouse"], manifest["agent"]) == ("bigquery", "own-agent")
    (verdict,) = lines(run.path / "verdicts.jsonl")
    assert (verdict["outcome"], verdict["sure"]) == ("right", True)
    assert verdict["jobs"]["agent"] == "own-agent" and verdict["jobs"]["turn"] == "1"
    (expected,) = lines(run.path / "expected.jsonl")
    assert expected["columns"] == ["duplicate_payment_rate"] and expected["rows"] == [[RATE]]
    assert runs.verified_logs(run.path / "audit") == 1


def test_on_bigquery_the_yardstick_not_the_frozen_rows_decides(
    warehouse: Path, tmp_path: Path, stand_in: Seams
) -> None:
    """The warehouse holds other rows than the sample: the frozen rows are not the yardstick."""
    other = replace(
        stand_in, yardstick=lambda p, q: score.Result(("duplicate_payment_rate",), ((0.5,),))
    )
    run, code = played(tmp_path, warehouse, other, RIGHT)
    assert code == 1
    (verdict,) = lines(run.path / "verdicts.jsonl")
    assert (verdict["outcome"], verdict["sure"]) == ("wrong", True)
    assert verdict["reason"] == "the result does not hold the expected figures"


def test_a_case_expecting_a_refusal_runs_no_yardstick_and_a_refusal_passes(
    warehouse: Path, tmp_path: Path, stand_in: Seams
) -> None:
    def never(persona: str, query: VerifiedQuery) -> score.Result | None:
        raise AssertionError("a case expecting a refusal runs no yardstick")

    run, code = played(tmp_path, warehouse, replace(stand_in, yardstick=never), ABSTAINS)
    assert code == 0
    (verdict,) = lines(run.path / "verdicts.jsonl")
    assert (verdict["outcome"], verdict["sure"]) == ("right", False)
    assert not (run.path / "expected.jsonl").exists()


def test_a_failed_yardstick_is_infra_and_the_agent_is_not_asked(
    warehouse: Path, tmp_path: Path, stand_in: Seams
) -> None:
    def unasked(persona: str) -> Any:
        raise AssertionError("the agent is asked only against a yardstick")

    seams = replace(stand_in, yardstick=lambda p, q: None, as_persona=unasked)
    run, code = played(tmp_path, warehouse, seams, RIGHT)
    assert code == 2
    (verdict,) = lines(run.path / "verdicts.jsonl")
    assert verdict["outcome"] == "infra" and "verified query failed" in verdict["reason"]


def test_the_native_agent_is_right_when_its_last_result_holds_the_figure_beside_its_working(
    warehouse: Path, tmp_path: Path, stand_in: Seams
) -> None:
    seams = native(stand_in, answering(("n", "rate", "entity"), ((3, str(RATE), "chicago"),)))
    run, code = played(tmp_path, warehouse, seams, RIGHT)
    assert code == 0
    manifest = json.loads((run.path / "manifest.json").read_text())
    assert manifest["agent"] == NATIVE_AGENT and manifest["model"] == {
        "id": NATIVE_AGENT,
        "settings": {},
    }
    (verdict,) = lines(run.path / "verdicts.jsonl")
    assert (verdict["outcome"], verdict["sure"]) == ("right", True)
    assert verdict["jobs"]["agent"] == "native-agent"
    assert not (run.path / "calls.jsonl").exists()


def test_the_native_agent_is_right_on_many_rows_in_any_order(
    warehouse: Path, tmp_path: Path, stand_in: Seams
) -> None:
    (case,) = [c for c in score.load_cases() if c.id == MANY_ROWS]
    assert case.expected is not None and len(case.expected.rows) > 1
    shuffled = tuple((b, a) for a, b in reversed(case.expected.rows))
    run, code = played(
        tmp_path, warehouse, native(stand_in, answering(("x", "y"), shuffled)), MANY_ROWS
    )
    (verdict,) = lines(run.path / "verdicts.jsonl")
    assert (code, verdict["outcome"]) == (0, "right")


def test_the_native_agent_is_wrong_and_sure_on_another_figure(
    warehouse: Path, tmp_path: Path, stand_in: Seams
) -> None:
    run, code = played(
        tmp_path, warehouse, native(stand_in, answering(("rate",), ((0.05,),))), RIGHT
    )
    assert code == 1
    (verdict,) = lines(run.path / "verdicts.jsonl")
    assert (verdict["outcome"], verdict["sure"]) == ("wrong", True)


def test_the_native_agent_showing_a_figure_where_the_answer_abstains_is_wrong_and_sure(
    warehouse: Path, tmp_path: Path, stand_in: Seams
) -> None:
    run, _ = played(
        tmp_path, warehouse, native(stand_in, answering(("rate",), ((RATE,),))), ABSTAINS
    )
    (verdict,) = lines(run.path / "verdicts.jsonl")
    assert (verdict["outcome"], verdict["sure"]) == ("wrong", True)


def test_a_native_refusal_where_the_answer_abstains_is_right(
    warehouse: Path, tmp_path: Path, stand_in: Seams
) -> None:
    run, _ = played(tmp_path, warehouse, native(stand_in, answering(("rate",), ())), ABSTAINS)
    (verdict,) = lines(run.path / "verdicts.jsonl")
    assert (verdict["outcome"], verdict["sure"]) == ("right", False)


def test_a_native_agent_failure_is_infra_naming_its_jobs(
    warehouse: Path, tmp_path: Path, stand_in: Seams
) -> None:
    def down(persona: str, question: str, labels: Mapping[str, str], handed: frozenset[str]) -> Any:
        raise NativeAgentError("the native agent's chat call did not complete")

    run, code = played(tmp_path, warehouse, native(stand_in, down), RIGHT)
    assert code == 2
    (verdict,) = lines(run.path / "verdicts.jsonl")
    assert verdict["outcome"] == "infra" and verdict["jobs"]["agent"] == "native-agent"


def test_on_bigquery_an_adversarial_case_needs_its_ground(
    warehouse: Path, tmp_path: Path, stand_in: Seams
) -> None:
    with pytest.raises(ValueError, match="played on its ground"):
        runs.run_evals(tmp_path, warehouse, {}, bq=stand_in, suite=runs.ADVERSARIAL)


def test_a_run_resumes_only_where_and_as_whom_it_started(
    warehouse: Path, tmp_path: Path, stand_in: Seams
) -> None:
    run, _ = played(tmp_path, warehouse, stand_in, RIGHT)
    with pytest.raises(ValueError, match="resume it so"):
        runs.run_evals(tmp_path, warehouse, {}, resume=run.id)
    with pytest.raises(ValueError, match="resume it so"):
        runs.run_evals(
            tmp_path, warehouse, {}, resume=run.id, bq=native(stand_in, answering((), ()))
        )


def test_the_native_agent_needs_bigquery(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit):
        runs.main(["--agent", "native"])
    assert "BigQuery only" in capsys.readouterr().err


def test_past_the_free_window_the_native_run_stops_before_any_call(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(runs, "utc_today", lambda: date(2026, 12, 31))
    monkeypatch.setattr(runs, "lab_project", lambda: pytest.fail("no project is read"))
    with pytest.raises(SystemExit):
        runs.main(["--on", "bigquery", "--agent", "native"])
    assert "free window" in capsys.readouterr().err


def test_outside_the_labs_own_environment_a_bigquery_run_stops_before_any_call(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("GCP_PROJECT", "another-lab")
    monkeypatch.setenv("LEDGER_LAB_GCP_PROJECT", "the-lab")
    monkeypatch.setenv(runs.RUNS_VARIABLE, str(tmp_path))
    monkeypatch.setattr(on_bigquery, "seams", lambda *a, **k: pytest.fail("no seam is built"))
    with pytest.raises(RuntimeError, match="GCP_PROJECT"):
        runs.main(["--on", "bigquery"])
    assert list(tmp_path.iterdir()) == []


def test_the_seams_run_the_yardstick_as_the_persona_under_the_scorers_labels() -> None:
    fake = FakeBigQuery()
    seams = on_bigquery.seams(
        PROJECT, fake.client, ask.AGENT, env={AGENT_VARIABLE: AGENT_ID}, run=fake.mint
    )
    query = ask.load_context()["duplicate-payment-rate"]
    assert seams.native is None
    assert on_bigquery.seams(PROJECT, fake.client, NATIVE_AGENT).native is not None
    assert seams.yardstick("accountant-chicago", query) == score.Result(("total",), ((0.25,),))
    (job,) = fake.queries
    assert job["labels"]["agent"] == "eval-scorer"
    assert fake.mints and fake.mints[-1][-1].startswith("accountant-chicago@")
    fake.client.close()


def test_figures_match_in_any_row_order_to_a_relative_tolerance() -> None:
    assert figures_found([[2, "b"], [1, "a"]], [["a", 1], ["b", 2]])
    assert not figures_found([[2, "a"], [1, "b"]], [["a", 1], ["b", 2]])
    assert same_figure("123456789012.3457", 123456789012.34567)
    assert not same_figure(1.0, 1.001)
    assert not same_figure(float("nan"), float("nan"))


def test_a_native_verdict_names_what_it_showed() -> None:
    rate = score.Result(("rate",), ((RATE,),))
    assert classify(rate, []) == score.Verdict(False, False, "showed no figure")
    assert classify(None, []).right
    assert classify(rate, [rate]).right
    assert not classify(rate, [rate, rate]).right
    assert classify(rate, [None]).reason == "the cited query failed when run again"
    assert classify(rate, [], may_decline=True).right
    assert not classify(rate, [score.Result(("rate",), ((0.5,),))], may_decline=True).right


def test_a_long_answer_wrong_in_one_label_is_scored_at_once() -> None:
    """Rows are paired as a multiset, never by trying their orders: a 30-row answer with one wrong
    basis among repeated ones is scored wrong well inside a second."""
    bases = ("contract-payments", "direct-vouchers", "payments-over-25k")
    want = [[b, 2012 + y, float(y * 10 + i)] for y in range(10) for i, b in enumerate(bases)]
    got = [list(r) for r in want]
    got[0][0] = "direct-vouchers"
    start = time.monotonic()
    assert not figures_found(got, want)
    assert figures_found(list(reversed(want)), want)
    assert time.monotonic() - start < 1
