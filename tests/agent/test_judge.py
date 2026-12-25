"""The opt-in judge: figures by code, query choice by a decision model, agreed with the verdicts."""

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from inspect_ai import Task, eval
from inspect_ai.dataset import Sample
from inspect_ai.solver import Generate, Solver, TaskState, solver

from agent import hosted
from agent.evals import judge, keep, runs, score, trajectory
from tests.agent.test_eval_runs import OTHER_GOLDEN_CASE
from tests.agent.test_hosted_model import hosted as hosted_model
from tests.agent.test_trajectory import (  # noqa: F401
    CASE,
    OTHER,
    QUERY,
    REPLY,
    ok,
    play,
    unread_quota,
)

WRONG = json.dumps({"reply": f"The rate is {{{OTHER}:1:duplicate_payment_amount_rate}}."})
MADE_UP = json.dumps({"reply": "The rate is 0.5."})


def decision(p: Any, **fields: Any) -> httpx.Response:
    body = {"model": f"{judge.DEFAULT_MODEL}-20261208", "answers": {"right_choice": {"noul": p}}}
    # The provider's JSON may hold NaN, which httpx's own encoder refuses to write.
    return httpx.Response(200, content=json.dumps(body | {"usage": {"cost": 0.000001}} | fields))


def decisions(*answers: httpx.Response) -> tuple[httpx.Client, list[dict[str, Any]]]:
    asked: list[dict[str, Any]] = []
    left = list(answers)

    def answer(request: httpx.Request) -> httpx.Response:
        assert request.url == judge.ENDPOINT
        asked.append(json.loads(request.content))
        return left.pop(0)

    return httpx.Client(transport=httpx.MockTransport(answer)), asked


def turn(
    tmp_path: Path, warehouse: Path, monkeypatch: pytest.MonkeyPatch, query: str, *replies: str
) -> Path:
    plan, call = json.dumps({"calls": [query]}), json.dumps({"call": query})
    return play(tmp_path, warehouse, monkeypatch, plan, call, *replies).path


def steps_of(run: Path) -> list[dict[str, Any]]:
    (path,) = (run / trajectory.FOLDER).iterdir()
    return json.loads(path.read_text())["steps"]


def test_a_planted_wrong_query_and_a_made_up_figure_are_judged_against_the_run(
    warehouse: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    right = turn(tmp_path / "right", warehouse, monkeypatch, QUERY, REPLY)
    wrong = turn(tmp_path / "wrong", warehouse, monkeypatch, OTHER, WRONG)
    made_up = turn(tmp_path / "made-up", warehouse, monkeypatch, QUERY, MADE_UP, MADE_UP)
    client, asked = decisions(decision(0.9), decision(0.2))
    ((a,), _), ((b,), _), skipped = (
        judge.judge(r, client, judge.DEFAULT_MODEL) for r in (right, wrong, made_up)
    )
    assert skipped == ([], None)
    assert (a.query_right, a.said_right, a.faithful) == (True, True, True)
    assert (b.query_right, b.said_right, b.faithful) == (False, False, True)
    assert len(asked) == 2, "a withheld reply was never shown, so it is not asked about"
    assert not judge.faithful(steps_of(made_up))
    assert asked[0]["model"] == judge.DEFAULT_MODEL
    assert asked[0]["questions"] == {"right_choice": judge.RIGHT_CHOICE}
    assert asked[0]["provider"] == {"max_price": {"prompt": 0.02, "completion": 0, "request": 0}}
    roles = [m["role"] for m in asked[0]["state"]]
    assert roles[:2] == ["system", "user"] and "tool" in roles and roles[-1] == "user"
    assert judge.agreement([(True, True), (False, False)]) == "1.000 balanced (1/1 yes, 1/1 no)"
    assert (
        judge.agreement([(True, False), (True, True)])
        == "0.500 on one class only (1/2 yes, 0/0 no)"
    )
    clients = iter([decisions(decision(0.2))[0], decisions(decision(0.9))[0]])
    monkeypatch.setattr(httpx, "Client", lambda **_: next(clients))
    assert judge.main([str(wrong)]) == 0
    printed = capsys.readouterr().out.splitlines()
    assert printed == [
        f"{judge.DEFAULT_MODEL} on 1 shown golden turns (1 decisions requests, $0.000001)",
        "right query, by the model: 1.000 on one class only (0/0 yes, 1/1 no)",
        "figures, by code: 1.000 on one class only (1/1 yes, 0/0 no)",
    ]
    assert judge.main([str(wrong), "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == {
        "model": judge.DEFAULT_MODEL,
        "shown": 1,
        "requests": 1,
        "cost_usd": 0.000001,
        "query_disagreements": 1,
        "figure_disagreements": 0,
        "stopped": None,
    }


def crashed(folder: Path) -> None:
    @solver
    def crash() -> Solver:
        async def solve(state: TaskState, generate: Generate) -> TaskState:
            raise RuntimeError("crash")

        return solve

    eval(
        Task(dataset=[Sample(input="x")], solver=crash()),
        model="none",
        log_dir=str(folder),
        display="none",
    )


FOLDERS = {
    "missing": lambda folder: None,
    "manifest only": lambda folder: (folder / "manifest.json").write_text("{}"),
    "empty verdicts": lambda folder: (folder / "verdicts.jsonl").write_text(""),
    "crashed run": crashed,
}


@pytest.mark.parametrize("held", FOLDERS.values(), ids=FOLDERS.keys())
def test_a_folder_that_holds_no_verdict_is_refused(tmp_path: Path, held: Any) -> None:
    folder = tmp_path / "no-run"
    if held is not FOLDERS["missing"]:
        folder.mkdir()
        held(folder)
    for mode in ([], ["--json"]):
        with pytest.raises(ValueError, match="holds no verdict"):
            judge.main([str(folder), *mode])


def test_a_run_from_before_inspect_logs_is_still_judged(tmp_path: Path) -> None:
    verdict = {"suite": "golden", "case": "c", "repeat": 1, "outcome": "right"}
    (tmp_path / "verdicts.jsonl").write_text(json.dumps(verdict) + "\n")
    assert judge.judge(tmp_path, decisions()[0], judge.DEFAULT_MODEL) == ([], None)


def test_figures_are_held_only_by_result_values_the_question_and_the_verified_queries() -> None:
    def steps(reply: str) -> list[dict[str, Any]]:
        result = (
            "q (c) returned 3 rows:\nrow 1: {q:1:c} = 0.25\nrow 2: {q:2:c} = 7\nrow 3: {q:3:c} = 9"
        )
        return [
            {
                "step_id": 1,
                "source": "system",
                "message": "Verified queries:\n- q: What was spent in 2024?",
            },
            {"step_id": 2, "source": "user", "message": "What did the 12 entities spend?"},
            {
                "step_id": 3,
                "source": "agent",
                "message": "",
                "observation": {"results": [{"content": result}]},
            },
            {"step_id": 4, "source": "agent", "message": reply},
        ]

    assert judge.faithful(steps("In 2024 the 12 entities spent {q:1:c}, then 7 and 9."))
    assert judge.faithful(steps("Row {q:2:c} of {q:3:c}."))
    assert judge.faithful(steps("The first and third rows are {q:1:c} and {q:3:c}."))
    assert not judge.faithful(steps("Entity {q:1:c} is 5 points up.")), "past the row count"
    assert not judge.faithful(steps("Spend was {q:1:c}0."))


@pytest.mark.parametrize(
    "answer",
    [
        decision(0.9, usage={"cost": 0.0014}),
        decision(0.9, usage={}),
        decision(0.9, usage={"cost": "0"}),
        decision(0.9, usage={"cost": float("nan")}),
        decision(0.9, usage={"cost": -0.000001}),
        decision(0.9, model="liquid/d1.3-ultra-20261210"),
    ],
    ids=["past a whole window", "no cost", "a string cost", "nan", "negative", "another model"],
)
def test_a_decision_past_the_cap_or_by_another_model_stops_the_pass(
    warehouse: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, answer: httpx.Response
) -> None:
    run = turn(tmp_path, warehouse, monkeypatch, QUERY, REPLY)
    client, _ = decisions(answer)
    rows, stopped = judge.judge(run, client, judge.DEFAULT_MODEL)
    assert rows == [] and stopped and stopped.startswith("PaidReply")


def test_only_d1_3_may_cost_anything(
    warehouse: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = turn(tmp_path, warehouse, monkeypatch, QUERY, REPLY)
    free = "langchain/raven-1"
    client, asked = decisions(
        decision(0.9, model=f"{free}-20261208", usage={"cost": 0}),
        decision(0.9, model=f"{free}-20261208", usage={"cost": 0.000001}),
        decision(0.9, usage={"cost": 0.000022}),
    )
    (row,), stopped = judge.judge(run, client, free)
    assert (
        stopped is None
        and row.cost == 0
        and asked[0]["provider"] == {"max_price": hosted.ZERO_PRICE}
    )
    rows, stopped = judge.judge(run, client, free)
    assert rows == [] and stopped and "past its cap" in stopped
    (row,), stopped = judge.judge(run, client, judge.DEFAULT_MODEL)
    assert (
        stopped is None
        and row.cost == 0.000022
        and asked[2]["provider"] == {"max_price": judge.MAX_PRICE}
    )


def test_a_busy_provider_is_asked_again_after_growing_pauses_and_then_stops_the_pass(
    warehouse: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = turn(tmp_path, warehouse, monkeypatch, QUERY, REPLY)
    waited: list[float] = []
    monkeypatch.setattr(judge.time, "sleep", waited.append)
    busy = httpx.Response(429, json={})
    client, asked = decisions(busy, busy, decision(0.9))
    (row,), stopped = judge.judge(run, client, judge.DEFAULT_MODEL)
    assert (row.said_right, stopped, len(asked)) == (True, None, 3)
    assert waited == list(judge.BUSY_PAUSES[:2])
    waited.clear()
    client, asked = decisions(*[busy] * (len(judge.BUSY_PAUSES) + 1))
    rows, stopped = judge.judge(run, client, judge.DEFAULT_MODEL)
    assert rows == [] and stopped and "429" in stopped
    assert waited == list(judge.BUSY_PAUSES)


@pytest.mark.parametrize(
    "answer",
    [httpx.Response(500, json={}), decision(None), decision(0.9, answers={})],
    ids=["500", "null", "none"],
)
def test_a_failed_decision_stops_the_pass_with_its_reason(
    warehouse: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, answer: httpx.Response
) -> None:
    run = turn(tmp_path, warehouse, monkeypatch, QUERY, REPLY)
    client, _ = decisions(answer)
    rows, stopped = judge.judge(run, client, judge.DEFAULT_MODEL)
    assert rows == [] and stopped


@pytest.mark.parametrize(
    ("answer", "why"),
    [(decision(0.9, usage={"cost": 0.0014}), "PaidReply"), (httpx.Response(500), "HTTPStatus")],
    ids=["paid", "failed"],
)
def test_a_stopped_pass_exits_1_and_says_why_in_both_outputs(
    warehouse: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    answer: httpx.Response,
    why: str,
) -> None:
    run = turn(tmp_path, warehouse, monkeypatch, QUERY, REPLY)
    clients = iter([decisions(answer)[0], decisions(answer)[0]])
    monkeypatch.setattr(httpx, "Client", lambda **_: next(clients))
    assert judge.main([str(run)]) == 1
    printed = capsys.readouterr().out
    assert judge.main([str(run), "--json"]) == 1
    found = json.loads(capsys.readouterr().out)
    assert (found["shown"], found["requests"], found["cost_usd"]) == (0, 1, 0)
    assert found["stopped"].startswith(why)
    assert printed.startswith(f"{judge.DEFAULT_MODEL} on 0 shown golden turns (1 decisions")
    assert printed.endswith(f"stopped early: {found['stopped']}\n")


def test_a_turn_whose_verdict_is_infra_is_not_asked_about(
    warehouse: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    played = turn(tmp_path / "played", warehouse, monkeypatch, QUERY, REPLY)
    run = tmp_path / "infra"
    (run / trajectory.FOLDER).mkdir(parents=True)
    for path in (played / trajectory.FOLDER).iterdir():
        (run / trajectory.FOLDER / path.name).write_bytes(path.read_bytes())
    infra = {"suite": "golden", "case": CASE, "repeat": 1, "outcome": "infra", "reason": "503"}
    (run / "verdicts.jsonl").write_text(json.dumps(infra) + "\n")
    client, asked = decisions(decision(0.9))
    assert judge.judge(run, client, judge.DEFAULT_MODEL) == ([], None)
    assert asked == []


def test_a_run_stopped_by_a_spent_quota_is_judged_on_the_turns_it_scored(
    warehouse: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    two = [runs.Item(1, "golden", CASE), runs.Item(1, "golden", OTHER_GOLDEN_CASE)]
    monkeypatch.setattr(runs, "items", lambda *_: list(two))
    plan, call = json.dumps({"calls": [QUERY]}), json.dumps({"call": QUERY})
    model, _ = hosted_model(ok(plan), ok(call), ok(REPLY), httpx.Response(429, json={}))
    monkeypatch.setattr(score, "model_from_config", lambda environ, queries: model)
    run, _, code = runs.run_evals(tmp_path, warehouse, {})
    log = keep.newest_log(run.path)
    assert code == 3 and log is not None and log.status != "success"
    client, _ = decisions(decision(0.9))
    (row,), stopped = judge.judge(run.path, client, judge.DEFAULT_MODEL)
    assert (row.case, row.query_right, row.said_right, stopped) == (CASE, True, True, None)
