"""The fallback chain of `agent/model.py`, the Claude model of `agent/claude.py`, and a run that
moves along the chain in `agent/evals/runs.py`."""

import json
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import anthropic
import httpx
import httpx2
import pytest

from agent import audit_load, claude, model
from agent import hosted as hosted_module
from agent.evals import runs, score
from agent.hosted import ModelUnavailable
from agent.model import ModelNotConfigured, Reply, ToolCall, Turn
from operations import drift, release
from tests.agent.test_hosted_model import completion, hosted, turn

GOLDEN_CASE = "duplicate-rows-as-the-payables-clerk"
CHAIN = "first/model:free,second/model:free"


@pytest.fixture(autouse=True)
def unspent(monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setattr(hosted_module.HostedModel, "free_requests_left", lambda self: None)
    model.SPENT.clear()
    yield
    model.SPENT.clear()


@pytest.mark.parametrize(
    "named",
    [
        "a:free,a:free",
        "a:free,",
        "scripted,a:free",
        "claude-haiku-5-5,a:free",
        "a:free,claude-opus-5-5",
        "a:free,claude-haiku-5-5,b:free",
        "x/paid,claude-haiku-5-5",
    ],
)
def test_a_chain_naming_a_model_twice_an_empty_one_or_scripted_with_a_fallback_is_refused(
    named: str,
) -> None:
    """Claude is refused before a free model, after a paid one, or unpriced."""
    with pytest.raises(ModelNotConfigured):
        model.chain({model.MODEL_VARIABLE: named})


def test_the_current_model_is_the_chains_first_one_not_spent() -> None:
    environ = {model.MODEL_VARIABLE: CHAIN}
    assert model.current(environ) == "first/model:free"
    model.SPENT.add("first/model:free")
    assert model.current(environ) == "second/model:free"
    model.SPENT.add("second/model:free")
    assert model.current(environ) is None


def test_claude_is_accepted_alone_or_as_the_fallback_of_free_models() -> None:
    assert model.chain({model.MODEL_VARIABLE: "claude-haiku-5-5"}) == ("claude-haiku-5-5",)
    assert model.chain({model.MODEL_VARIABLE: "a:free,claude-haiku-5-5"})[-1] == "claude-haiku-5-5"


def test_a_claude_model_needs_its_own_key_variable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "ambient")
    model.SPENT.add("a:free")
    with pytest.raises(ModelNotConfigured, match=claude.KEY_VARIABLE):
        model.model_from_config({model.MODEL_VARIABLE: "a:free,claude-haiku-5-5"}, {})


def test_a_claude_client_ignores_the_ambient_key_and_base_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "ambient")
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://elsewhere.example")
    # The literal name: ANTHROPIC_API_KEY would put Claude Code's own traffic on the lab's key
    built = claude.client_from_config({"LEDGER_LAB_ANTHROPIC_KEY": "test-key"})
    assert (built.api_key, str(built.base_url).rstrip("/")) == ("test-key", claude.API_BASE)


class Messages:
    def __init__(self, *answers: Any) -> None:
        self.answers = list(answers)
        self.asked: list[dict[str, Any]] = []

    def create(self, **asked: Any) -> Any:
        self.asked.append(asked)
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


def message(text: str, stop: str = "end_turn") -> Any:
    usage = SimpleNamespace(
        input_tokens=1000,
        cache_creation_input_tokens=0,
        cache_read_input_tokens=None,
        output_tokens=200,
    )
    blocks = [
        SimpleNamespace(type="thinking", thinking=""),
        SimpleNamespace(type="text", text=text),
    ]
    return SimpleNamespace(content=blocks, stop_reason=stop, usage=usage, model="claude-haiku-5-5")


def asked(*answers: Any) -> tuple[claude.ClaudeModel, Messages]:
    messages = Messages(*answers)
    return claude.ClaudeModel("claude-haiku-5-5", SimpleNamespace(messages=messages)), messages


def test_a_claude_model_plans_from_the_shared_prompts_at_low_effort_and_prices_its_tokens() -> None:
    found, messages = asked(message('{"calls": ["duplicate-payment-rate"]}'))
    assert found.plan(turn()) == (ToolCall("duplicate-payment-rate"),)
    (sent,) = messages.asked
    assert (sent["system"], sent["output_config"]) == (hosted_module.SYSTEM, {"effort": "low"})
    assert "temperature" not in sent
    assert found.last_usage == {"prompt_tokens": 1000, "completion_tokens": 200, "cost": 0.0002}
    assert found.last_served == "claude-haiku-5-5"


def failure(status: int, words: str) -> anthropic.APIStatusError:
    request = httpx2.Request("POST", "https://api.anthropic.com/v1/messages")
    return anthropic.APIStatusError(
        words, response=httpx2.Response(status, request=request), body=None
    )


@pytest.mark.parametrize(
    ("answer", "kind"),
    [
        (failure(429, "rate limited"), "rate-limit"),
        (failure(400, "Your credit balance is too low"), "rate-limit"),
        (failure(404, "model not found"), "unavailable"),
        (failure(529, "overloaded"), "provider-error"),
        (message("", stop="refusal"), "refusal"),
    ],
)
def test_a_claude_failure_names_its_kind(answer: Any, kind: str) -> None:
    found, _ = asked(answer)
    with pytest.raises(ModelUnavailable) as raised:
        found.step(turn())
    assert raised.value.kind == kind


def test_a_cut_off_claude_answer_is_no_answer() -> None:
    found, _ = asked(message('{"reply": "par', stop="max_tokens"))
    with pytest.raises(ModelUnavailable, match="cut off"):
        found.step(turn())


def test_a_per_minute_limit_waits_for_its_window_and_asks_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    waited: list[float] = []
    monkeypatch.setattr(hosted_module.time, "sleep", waited.append)
    soon = str(int((hosted_module.time.time() + 30) * 1000))
    found, _ = hosted(
        httpx.Response(429, headers={"X-RateLimit-Limit": "20", "X-RateLimit-Reset": soon}),
        httpx.Response(200, json=completion('{"calls": ["duplicate-payment-rate"]}')),
    )
    assert found.plan(turn()) == (ToolCall("duplicate-payment-rate"),)
    assert len(waited) == 1 and 0 < waited[0] <= hosted_module.WINDOW_WAIT_S + 1


def test_a_daily_limit_is_a_spent_quota_with_no_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    waited: list[float] = []
    monkeypatch.setattr(hosted_module.time, "sleep", waited.append)
    tomorrow = str(int((hosted_module.time.time() + 36_000) * 1000))
    found, _ = hosted(
        httpx.Response(429, headers={"X-RateLimit-Limit": "1000", "X-RateLimit-Reset": tomorrow})
    )
    with pytest.raises(ModelUnavailable) as raised:
        found.plan(turn())
    assert (raised.value.kind, waited) == ("rate-limit", [])


def test_a_model_openrouter_no_longer_serves_is_unavailable() -> None:
    found, _ = hosted(httpx.Response(404))
    with pytest.raises(ModelUnavailable) as raised:
        found.plan(turn())
    assert raised.value.kind == "unavailable"


def test_a_claude_description_records_provider_settings_price_and_listing() -> None:
    entry = SimpleNamespace(
        display_name="Claude Haiku 5.5",
        created_at=datetime(2026, 10, 7, tzinfo=UTC),
        max_input_tokens=1_000_000,
        max_tokens=128_000,
    )
    client = SimpleNamespace(models=SimpleNamespace(retrieve=lambda model_id: entry))
    found = claude.describe("claude-haiku-5-5", client)
    assert found["provider"] == "anthropic"
    assert found["settings"]["effort"] == "low"
    assert found["price_per_million"] == {"input": 0.10, "output": 0.50}
    assert found["listed"]["display_name"] == "Claude Haiku 5.5"


class Spent:
    """A model of the chain whose quota is spent."""

    def __init__(self, model_id: str) -> None:
        self.model_id = model_id

    def plan(self, turn: Turn) -> tuple[ToolCall, ...]:
        raise ModelUnavailable(f"{self.model_id} answered status 429", kind="rate-limit")

    def step(self, turn: Turn) -> ToolCall | Reply:
        raise ModelUnavailable("unused")


def lines(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text().splitlines()]


def test_a_spent_model_hands_the_case_whole_to_the_next_and_each_line_names_its_model(
    warehouse: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    scripted = model.model_from_config({}, score.load_context())

    def built(environ: Any, queries: Any) -> Any:
        name = model.current({model.MODEL_VARIABLE: CHAIN})
        if name == "first/model:free":
            return Spent(name)
        scripted.model_id = name  # type: ignore[attr-defined]
        return scripted

    monkeypatch.setattr(score, "model_from_config", built)
    run, text, code = runs.run_evals(
        tmp_path, warehouse, {model.MODEL_VARIABLE: CHAIN}, GOLDEN_CASE
    )
    assert code == 0
    assert "model moved: first/model:free spent at golden/" in text
    found = json.loads((run.path / "manifest.json").read_text())
    assert [m["id"] for m in found["chain"]] == ["first/model:free", "second/model:free"]
    assert found["chain"][0]["provider"] == "openrouter"
    calls = lines(run.path / "calls.jsonl")
    assert (calls[0]["model"], calls[0]["kind"]) == ("first/model:free", "rate-limit")
    assert {c["model"] for c in calls[1:]} == {"second/model:free"}
    (verdict,) = lines(run.path / "verdicts.jsonl")
    assert (verdict["model"], verdict["outcome"]) == ("second/model:free", "right")
    row = drift.row(run.path)
    assert (row["model"], list(row["by_model"])) == ("second/model:free", ["second/model:free"])
    assert row["by_model"]["second/model:free"]["golden"]["rate"] == 1.0
    (score_row,) = audit_load.score_rows(run.path)
    assert json.loads(score_row["verdict"])["model"] == "second/model:free"
    shipped = {"model": "first/model:free", "golden_bar": 0.0}
    assert "the run asked second/model:free, not first/model:free" in release.blocked(
        shipped, run.path, found["commit"], []
    )


def test_a_run_stops_once_every_model_of_the_chain_is_spent(
    warehouse: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        score,
        "model_from_config",
        lambda environ, queries: Spent(str(model.current({model.MODEL_VARIABLE: CHAIN}))),
    )
    run, text, code = runs.run_evals(
        tmp_path, warehouse, {model.MODEL_VARIABLE: CHAIN}, GOLDEN_CASE
    )
    assert code == 3
    assert f"resume with RESUME={run.id}" in text
    assert [c["model"] for c in lines(run.path / "calls.jsonl")] == [
        "first/model:free",
        "second/model:free",
    ]
