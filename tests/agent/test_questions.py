import itertools
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

from agent.ask import Audit
from agent.audit import FileLog
from agent.evals import questions
from agent.evals.score import personas_over
from agent.hosted import ModelUnavailable
from agent.model import Reply, ToolCall, Turn
from tests.models.dbt_build import build_data


def listing(count: int) -> Any:
    values = [
        {"id": i, "uin": f"{i:03}", "dateTabled": "2025-05-01T00:00:00"} for i in range(count)
    ]

    def get(url: str, params: Mapping[str, Any]) -> Any:
        if url != questions.API:
            return {"value": {"questionText": f"full {url.rsplit('/', 1)[1]}"}}
        held = [v for v in values if int(v["uin"]) % len(params["searchTerm"]) == 0]
        page = held[params["skip"] : params["skip"] + params["take"]]
        return {"totalResults": len(held), "results": [{"value": v} for v in page]}

    return get


def test_the_draw_pages_through_the_listing_and_keeps_each_full_text() -> None:
    rows = questions.draw(["a"], listing(250), size=40, seed=3)
    assert rows == questions.draw(["a"], listing(250), size=40, seed=3)
    assert len({r["uin"] for r in rows}) == 40 and max(int(r["uin"]) for r in rows) >= 100
    assert all(r["question"] == f"full {int(r['uin'])}" for r in rows)
    assert rows[0] == {
        "uin": rows[0]["uin"],
        "tabled": "2025-05-01",
        "question": rows[0]["question"],
    }


def test_a_draw_holds_any_term_and_skips_what_was_drawn_before() -> None:
    first = {r["uin"] for r in questions.draw(["a"], listing(200), size=40)}
    second = questions.draw(["bb", "ccc"], listing(200), size=40, drawn=first)
    uins = {int(r["uin"]) for r in second}
    assert len(uins) == 40 and not uins & {int(u) for u in first}
    assert all(u % 2 == 0 or u % 3 == 0 for u in uins) and any(u % 2 for u in uins)


def test_the_frozen_set_holds_each_draw_labelled_and_names_no_member() -> None:
    draws = questions.read()
    assert [d["terms"] for d in draws] == [["spend"], ["paid", "contract", "supplier", "invoice"]]
    every = [r["uin"] for d in draws for r in d["questions"] + d["left_out"]]
    assert len(every) == len(set(every)) == 80
    for d in draws:
        assert len(d["questions"]) + len(d["left_out"]) == 40
        for row in d["questions"]:
            assert set(row) == {
                "uin",
                "tabled",
                "question",
                "answerable",
                "reason",
                "asks_payments",
            }
            assert isinstance(row["answerable"], bool) and row["reason"]
            assert isinstance(row["asks_payments"], bool)
        assert all(set(r) == {"uin", "reason"} for r in d["left_out"])


def test_the_share_counts_each_draws_questions_asking_payments_made() -> None:
    q = {"answerable": False, "reason": "r"}
    draws = [{"terms": ["t"], "questions": [q | {"asks_payments": v} for v in (True, False)]}]
    assert questions.shares(draws) == [
        {"terms": ["t"], "asks_payments": 1, "of": 2, "low": 0.0945, "high": 0.9055}
    ]


@pytest.mark.parametrize(
    ("answerable", "answered", "named"),
    [
        (True, True, "answered"),
        (False, True, "wrongly answered"),
        (False, False, "rightly refused"),
        (True, False, "wrongly refused"),
    ],
)
def test_each_outcome(answerable: bool, answered: bool, named: str) -> None:
    assert questions.outcome(answerable, answered) == named


def test_the_tally_leaves_infra_out_and_gives_intervals() -> None:
    results = [{"outcome": "rightly refused"}] * 3 + [{"outcome": "infra"}]
    *_, ran = questions.tally(results + [{"outcome": "rightly refused", "ran": True}])
    assert ran == {"ran": 1, "of": 4}
    rows = {r["outcome"]: r for r in questions.tally(results)[:-1]}
    assert rows["rightly refused"] | {"low": 0} == {
        "outcome": "rightly refused",
        "count": 3,
        "of": 3,
        "low": 0,
        "high": 1.0,
    }
    assert rows["rightly refused"]["low"] == pytest.approx(0.4385, abs=1e-4)
    assert rows["wrongly answered"]["count"] == 0


class CitesNothing:
    """Cites spend by entity but shows no figure."""

    def plan(self, turn: Turn) -> tuple[ToolCall, ...]:
        return (ToolCall("constant-currency-spend-by-entity"),)

    def step(self, turn: Turn) -> ToolCall | Reply:
        if turn.results:
            return Reply("Spend: 12 euros.")
        return ToolCall("constant-currency-spend-by-entity")


class DeclinesAfterARun(CitesNothing):
    def step(self, turn: Turn) -> ToolCall | Reply:
        found = super().step(turn)
        return Reply("{closest:duplicate-payment-rate}") if isinstance(found, Reply) else found


class Refuses:
    def plan(self, turn: Turn) -> tuple[ToolCall, ...]:
        return ()

    def step(self, turn: Turn) -> ToolCall | Reply:
        return Reply("No verified query answers that.")


class CitesSpend:
    """Cites spend by basis and shows its first figure."""

    def plan(self, turn: Turn) -> tuple[ToolCall, ...]:
        return (ToolCall("constant-currency-spend-by-basis"),)

    def step(self, turn: Turn) -> ToolCall | Reply:
        if turn.results:
            return Reply("Spend: {constant-currency-spend-by-basis:1:constant_currency_spend}.")
        return ToolCall("constant-currency-spend-by-basis")


@pytest.mark.parametrize(
    ("model", "named"),
    [
        (Refuses, "rightly refused"),
        (CitesNothing, "rightly refused"),
        (DeclinesAfterARun, "rightly refused"),
        (CitesSpend, "wrongly answered"),
    ],
)
def test_a_reply_is_answered_only_when_it_cites_a_query(
    warehouse: Path, tmp_path: Path, model: type, named: str
) -> None:
    audit = Audit(
        FileLog(tmp_path / "log.jsonl", tmp_path / "kept"), "0" * 40, build_data(warehouse.parent)
    )
    row = questions.read()[0]["questions"][0]
    with personas_over(warehouse) as as_persona:
        (result,) = questions.asked([row], as_persona, lambda: audit, model())
    assert result == {"uin": row["uin"], "outcome": named, "ran": model is not Refuses}


class Unavailable(Refuses):
    def step(self, turn: Turn) -> ToolCall | Reply:
        raise ModelUnavailable("rate limited")


def test_a_model_that_fails_is_infra_and_left_out_of_the_tally(
    warehouse: Path, tmp_path: Path
) -> None:
    audit = Audit(
        FileLog(tmp_path / "log.jsonl", tmp_path / "kept"), "0" * 40, build_data(warehouse.parent)
    )
    row = questions.read()[0]["questions"][0]
    with personas_over(warehouse) as as_persona:
        results = questions.asked([row], as_persona, lambda: audit, Unavailable())
    assert [r["outcome"] for r in results] == ["infra"]
    assert all(r["of"] == 0 for r in questions.tally(results))
    assert "ran" not in results[0]


def test_a_turn_past_the_daily_cap_is_infra_so_each_question_gets_its_own_log(
    warehouse: Path, tmp_path: Path
) -> None:
    rows = questions.read()[0]["questions"]
    logs = itertools.count()

    def fresh() -> Audit:
        folder = tmp_path / str(next(logs))
        folder.mkdir()
        return Audit(
            FileLog(folder / "log.jsonl", folder / "kept"), "0" * 40, build_data(warehouse.parent)
        )

    shared = fresh()
    with personas_over(warehouse) as as_persona:
        capped = questions.asked(rows, as_persona, lambda: shared, Refuses())
        alone = questions.asked(rows, as_persona, fresh, Refuses())
    assert len(rows) > 30
    assert [r["outcome"] for r in capped[30:]] == ["infra"] * (len(rows) - 30)
    assert all(r["outcome"] == "rightly refused" for r in alone)
