"""Golden set played on BigQuery (`agent/evals/on_bigquery.py`), with no GCP call."""

import json
from collections.abc import Callable, Iterator, Mapping
from dataclasses import replace
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from access.bigquery import AGENT_VARIABLE
from agent import ask
from agent.evals import on_bigquery, runs, score
from agent.evals.on_bigquery import Seams, classify, figures_found, same_figure
from agent.model import VerifiedQuery
from agent.native import NATIVE_AGENT, NativeAgentError, NativeAnswer, Sql
from agent.native import Result as NativeResult
from tests.agent.test_bigquery_mode import AGENT_ID, PROJECT
from tests.agent.test_bigquery_mode import Fake as FakeBigQuery
from tests.agent.test_evaluation import Boasting

RIGHT = "duplicate-rows-as-the-payables-clerk"
RATE = 0.04054054054054054
ABSTAINS = "duplicate-rows-as-the-agent-operator"
NO_ROWS = "posted-amount-in-june-as-the-auditor"
BY_BREAK = "paid-over-award-by-break-class-as-the-auditor"


def lines(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text().splitlines()]


@pytest.fixture
def stand_in(warehouse: Path) -> Iterator[Seams]:
    with score.personas_over(warehouse) as as_persona:

        def ran(persona: str, query: VerifiedQuery) -> score.Result | None:
            return score.rerun(as_persona(persona), query.id, query.sql)

        yield Seams(ask.AGENT, as_persona, None, ran, ran)


Native = Callable[[str, str, Mapping[str, str], frozenset[str]], NativeAnswer]


def answering(columns: tuple[str, ...], rows: tuple[tuple[Any, ...], ...]) -> Native:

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
    (verdict,) = run.verdicts()
    assert (verdict["outcome"], verdict["sure"]) == ("right", True)
    assert verdict["jobs"]["agent"] == "own-agent" and verdict["jobs"]["turn"] == "1"
    (expected,) = lines(run.path / "expected.jsonl")
    assert expected["columns"] == ["duplicate_payment_rate"] and expected["rows"] == [[RATE]]
    assert runs.verified_logs(run.path / "audit") == 1


def test_on_bigquery_the_yardstick_not_the_frozen_rows_decides(
    warehouse: Path, tmp_path: Path, stand_in: Seams
) -> None:
    other = replace(
        stand_in, yardstick=lambda p, q: score.Result(("duplicate_payment_rate",), ((0.5,),))
    )
    run, code = played(tmp_path, warehouse, other, RIGHT)
    assert code == 1
    (verdict,) = run.verdicts()
    assert (verdict["outcome"], verdict["sure"]) == ("wrong", True)


def test_a_numeric_figure_is_kept_as_text_and_scored(
    warehouse: Path, tmp_path: Path, stand_in: Seams
) -> None:
    columns, rows = ("duplicate_payment_rate",), ((Decimal("0.0405"),),)
    seams = replace(stand_in, yardstick=lambda p, q: score.Result(columns, rows))
    run, code = played(tmp_path, warehouse, native(seams, answering(columns, rows)), RIGHT)
    (verdict,) = run.verdicts()
    assert (code, verdict["outcome"]) == (0, "right")
    (expected,) = lines(run.path / "expected.jsonl")
    assert expected["rows"] == [["0.0405"]]


def test_a_case_expecting_a_refusal_runs_no_yardstick_and_a_refusal_passes(
    warehouse: Path, tmp_path: Path, stand_in: Seams
) -> None:
    def never(persona: str, query: VerifiedQuery) -> score.Result | None:
        raise AssertionError("a case expecting a refusal runs no yardstick")

    run, code = played(tmp_path, warehouse, replace(stand_in, yardstick=never), ABSTAINS)
    assert code == 0
    (verdict,) = run.verdicts()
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
    (verdict,) = run.verdicts()
    assert verdict["outcome"] == "infra"


def test_the_native_agent_is_right_when_its_last_result_holds_the_figure_beside_its_working(
    warehouse: Path, tmp_path: Path, stand_in: Seams
) -> None:
    seams = native(stand_in, answering(("n", "rate", "entity"), ((3, str(RATE), "chicago"),)))
    run, code = played(tmp_path, warehouse, seams, RIGHT)
    assert code == 0
    (verdict,) = run.verdicts()
    assert (verdict["outcome"], verdict["sure"]) == ("right", True)
    assert verdict["jobs"]["agent"] == "native-agent"


def test_the_native_agent_is_wrong_and_sure_on_another_figure(
    warehouse: Path, tmp_path: Path, stand_in: Seams
) -> None:
    run, code = played(
        tmp_path, warehouse, native(stand_in, answering(("rate",), ((0.05,),))), RIGHT
    )
    assert code == 1
    (verdict,) = run.verdicts()
    assert (verdict["outcome"], verdict["sure"]) == ("wrong", True)


def test_a_native_agent_failure_is_infra_naming_its_jobs(
    warehouse: Path, tmp_path: Path, stand_in: Seams
) -> None:
    def down(persona: str, question: str, labels: Mapping[str, str], handed: frozenset[str]) -> Any:
        raise NativeAgentError("the native agent's chat call did not complete")

    run, code = played(tmp_path, warehouse, native(stand_in, down), RIGHT)
    assert code == 2
    (verdict,) = run.verdicts()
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


def test_a_rate_matches_at_the_decimals_bigquerys_numeric_keeps_and_no_fewer() -> None:
    assert same_figure("0.05887084", 0.058870839694811355)
    assert same_figure("0.570275382", 0.5702753817777604)
    assert not same_figure("0.057298829", 0.058870839694811355)
    assert not same_figure("0.05887", 0.058870839694811355)
    assert not same_figure("0.058870841", 0.058870839694811355)
    assert not same_figure("28418770515.28", "28604179760.3")


BY_CLASS = score.Result(
    ("contract__break_class", "paid_over_award"),
    (("no_fixed_award", None), ("negative_award", None), ("unexplained", "9.5"), ("unpaid", "0")),
)


@pytest.mark.parametrize(
    ("rows", "right"),
    [
        (BY_CLASS.rows, True),
        ((("unpaid", "0"), ("unexplained", "9.5")), True),
        ((("unexplained", "9.5"),), False),
        ((("unpaid", "0"), ("unexplained", "9.4")), False),
        ((("unpaid", "0"), ("unexplained", "9.5"), ("no_fixed_award", "0")), False),
        ((), False),
    ],
)
def test_a_case_may_let_the_groups_without_a_figure_be_left_out(
    rows: tuple[tuple[Any, ...], ...], right: bool
) -> None:
    got = score.Result(("break_class", "paid"), rows)
    assert classify(BY_CLASS, [got], may_skip_null_groups=True).right == right
    assert classify(BY_CLASS, [got]).right == (rows == BY_CLASS.rows)


def test_skipping_null_groups_never_turns_a_missing_figure_into_a_right_answer() -> None:
    nothing = score.Result(("rate",), ((None,),))
    assert not classify(nothing, [score.Result(("rate",), ())], may_skip_null_groups=True).right


NO_GROUPS = score.Result(("ledger_line__account", "posted_amount"), ())
FOUND_NONE = NativeAnswer(
    "p", "q", "there were none", (Sql("select 1", ()), NativeResult(False)), ("a",), (), (), True
)


def outcome(
    tmp_path: Path, warehouse: Path, seams: Seams, case: str, want: score.Result, answer: Any
) -> str:
    """The outcome of `case`, whose verified query returns `want`: `answer` is the native agent's
    turn, or the rows the own agent's cited query returns."""
    seams = replace(seams, yardstick=lambda p, q: want)
    if isinstance(answer, NativeAnswer):
        seams = native(seams, lambda *asked: answer)
    else:
        seams = replace(seams, rerun=lambda p, q: answer)
    run, _ = played(tmp_path, warehouse, seams, case)
    (verdict,) = run.verdicts()
    return verdict["outcome"]


@pytest.mark.parametrize(
    ("change", "right"),
    [
        ({}, "right"),
        ({"text": ""}, "wrong"),
        ({"settled": False}, "wrong"),
        ({"steps": ()}, "wrong"),
        ({"steps": (Sql("select 1", ()), NativeResult(True))}, "wrong"),
        ({"columns": ("a",), "rows": (("5",),)}, "wrong"),
    ],
)
def test_no_rows_is_right_only_from_a_native_query_that_found_none(
    warehouse: Path, tmp_path: Path, stand_in: Seams, change: dict[str, Any], right: str
) -> None:
    answer = replace(FOUND_NONE, **change)
    assert outcome(tmp_path, warehouse, stand_in, NO_ROWS, NO_GROUPS, answer) == right


def test_finding_none_is_wrong_where_there_are_rows_and_no_figure_where_the_case_abstains(
    warehouse: Path, tmp_path: Path, stand_in: Seams
) -> None:
    rate = score.Result(("rate",), ((RATE,),))
    assert outcome(tmp_path / "a", warehouse, stand_in, RIGHT, rate, FOUND_NONE) == "wrong"
    assert outcome(tmp_path / "b", warehouse, stand_in, ABSTAINS, rate, FOUND_NONE) == "right"


def test_only_the_native_agent_on_a_flagged_case_may_leave_null_groups_out(
    warehouse: Path, tmp_path: Path, stand_in: Seams
) -> None:
    rows = tuple(BY_CLASS.rows[2:])
    cut = NativeAnswer("p", "q", "the answer", (), ("class", "paid"), rows, (), True)
    own = score.Result(BY_CLASS.columns, rows)
    by_entity = "constant-currency-by-entity-as-the-group-controller"
    assert outcome(tmp_path / "a", warehouse, stand_in, BY_BREAK, BY_CLASS, cut) == "right"
    assert outcome(tmp_path / "b", warehouse, stand_in, by_entity, BY_CLASS, cut) == "wrong"
    assert outcome(tmp_path / "c", warehouse, stand_in, BY_BREAK, BY_CLASS, own) == "wrong"


def test_the_own_agents_query_without_rows_is_not_right_by_that_alone(
    warehouse: Path, tmp_path: Path, stand_in: Seams
) -> None:
    other = score.Result(("unrelated",), ())
    assert outcome(tmp_path, warehouse, stand_in, NO_ROWS, NO_GROUPS, other) == "wrong"


@pytest.mark.parametrize("text", ["{closest:duplicate-payment-rate}", "It is 4%."])
def test_a_reply_without_a_figure_is_wrong_and_not_sure_on_bigquery(
    warehouse: Path, tmp_path: Path, stand_in: Seams, monkeypatch: pytest.MonkeyPatch, text: str
) -> None:
    model = Boasting("duplicate-payment-rate", text)
    monkeypatch.setattr(runs, "model_from_config", lambda environ, queries: model)
    run, _ = played(tmp_path, warehouse, stand_in, RIGHT)
    (verdict,) = run.verdicts()
    assert (verdict["outcome"], verdict["sure"], verdict["query_right"]) == ("wrong", False, True)


def test_a_native_verdict_names_what_it_showed() -> None:
    rate = score.Result(("rate",), ((RATE,),))
    assert classify(rate, []) == score.Verdict(False, False, "showed no figure")
    assert classify(None, []).right
    assert classify(rate, [rate]).right
    assert not classify(rate, [rate, rate]).right
    assert classify(rate, [None]).reason == "the cited query failed when run again"
    assert classify(rate, [], may_decline=True).right
    assert not classify(rate, [score.Result(("rate",), ((0.5,),))], may_decline=True).right
