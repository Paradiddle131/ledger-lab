"""The opt-in judge: figures by code, query choice by a decision model, agreed with the verdicts."""

import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from agent import hosted
from agent.evals import judge
from tests.agent.test_trajectory import OTHER, QUERY, REPLY, play, unread_quota  # noqa: F401

WRONG = json.dumps({"reply": f"The rate is {{{OTHER}:1:duplicate_payment_amount_rate}}."})
MADE_UP = json.dumps({"reply": "The rate is 0.5."})


def decisions(*said: float, cost: float = 0) -> tuple[httpx.Client, list[dict[str, Any]]]:
    asked: list[dict[str, Any]] = []
    answers = iter(said)

    def answer(request: httpx.Request) -> httpx.Response:
        assert request.url == judge.ENDPOINT
        asked.append(json.loads(request.content))
        p = next(answers)
        return httpx.Response(
            200, json={"answers": {"right_choice": {"noul": p}}, "usage": {"cost": cost}}
        )

    return httpx.Client(transport=httpx.MockTransport(answer)), asked


def turn(
    tmp_path: Path, warehouse: Path, monkeypatch: pytest.MonkeyPatch, query: str, *replies: str
) -> Any:
    plan, call = json.dumps({"calls": [query]}), json.dumps({"call": query})
    return play(tmp_path, warehouse, monkeypatch, plan, call, *replies).path


def test_a_planted_wrong_query_and_a_made_up_figure_are_judged_against_the_run(
    warehouse: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    right = turn(tmp_path / "right", warehouse, monkeypatch, QUERY, REPLY)
    wrong = turn(tmp_path / "wrong", warehouse, monkeypatch, OTHER, WRONG)
    made_up = turn(tmp_path / "made-up", warehouse, monkeypatch, QUERY, MADE_UP, MADE_UP)
    client, asked = decisions(0.9, 0.2, 0.9)
    (a,), (b,), (c,) = (
        judge.judge(run, client, judge.DEFAULT_MODEL) for run in (right, wrong, made_up)
    )
    assert (a.query_right, a.said_right, a.faithful) == (True, True, True)
    assert (b.query_right, b.said_right, b.faithful) == (False, False, True)
    assert (c.said_right, c.faithful) == (True, False)
    assert asked[0]["model"] == judge.DEFAULT_MODEL
    assert asked[0]["questions"] == {"right_choice": judge.RIGHT_CHOICE}
    roles = [m["role"] for m in asked[0]["state"]]
    assert roles[:2] == ["system", "user"] and "tool" in roles and roles[-1] == "user"
    pairs = [(r.query_right, r.said_right) for r in (a, b)]
    assert judge.agreement(pairs) == "1.000 balanced (1/1 yes, 1/1 no)"
    assert judge.agreement([(True, False), (True, True)]) == "0.500 balanced (1/2 yes, 0/0 no)"


def test_a_decision_that_reports_a_cost_is_refused(
    warehouse: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = turn(tmp_path, warehouse, monkeypatch, QUERY, REPLY)
    client, _ = decisions(0.9, cost=0.00075)
    with pytest.raises(hosted.PaidReply, match="cost of 0.00075"):
        judge.judge(run, client, "liquid/d1.3")
