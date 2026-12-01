"""The free hosted model of `agent/hosted.py`, over a fake transport: no request leaves the process.

Each test hands `HostedModel` an `httpx.Client` on an `httpx.MockTransport` that records the
requests it is sent and answers as the test says, so the checks on the model id, the key's credit
limit, the request, the reported cost and the infrastructure failures run without a network or a
key. The transport answers the key endpoint with a credit limit of 0 unless a test says otherwise;
the test of a model built with no client replaces `httpx.Client` with one on such a transport.
"""

import json
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest

from agent.ask import Audit, ask, load_context
from agent.hosted import (
    ENDPOINT,
    KEY_ENDPOINT,
    KEY_VARIABLE,
    HostedModel,
    KeyMaySpend,
    ModelUnavailable,
    PaidReply,
)
from agent.model import (
    MODEL_VARIABLE,
    Citation,
    ColumnDescription,
    Exchange,
    GlossaryTerm,
    ModelNotConfigured,
    Refusal,
    Reply,
    ScriptedModel,
    ToolCall,
    Turn,
    model_from_config,
)

FREE = "example/small-model:free"
QUESTION = "What share of the City of Chicago's served payment rows repeat another served row?"
QUERY = "duplicate-payment-rate"


def completion(content: str | None, *, cost: Any = 0, model: str = FREE) -> dict[str, Any]:
    """A chat completion as the provider answers one."""
    return {
        "model": model,
        "choices": [{"message": {"role": "assistant", "content": content}}],
        "usage": {"prompt_tokens": 1, "completion_tokens": 1, "cost": cost},
    }


Answer = httpx.Response | Callable[[httpx.Request], httpx.Response]


def key_limit(limit: Any) -> httpx.Response:
    """The key endpoint's answer for a key whose credit limit is `limit`."""
    return httpx.Response(
        200, json={"data": {"label": "example", "limit": limit, "usage": 0, "is_free_tier": False}}
    )


class Fake:
    """A transport that records each request: one to the key endpoint is answered with `key`, any
    other with the next of `answers`; `seen` holds every request in order, `requests` the others."""

    def __init__(self, *answers: Answer, key: Answer | None = None):
        self.answers = list(answers)
        self.key = key_limit(0) if key is None else key
        self.seen: list[httpx.Request] = []
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.seen.append(request)
        if str(request.url) == KEY_ENDPOINT:
            answer = self.key
        else:
            self.requests.append(request)
            answer = self.answers.pop(0)
        return answer(request) if callable(answer) else answer

    @property
    def key_reads(self) -> list[httpx.Request]:
        return [r for r in self.seen if str(r.url) == KEY_ENDPOINT]

    def body(self, number: int = 0) -> dict[str, Any]:
        return json.loads(self.requests[number].content)


def hosted(*answers: Answer, key=None, key_answer: Answer | None = None):
    fake = Fake(*answers, key=key_answer)
    model = HostedModel(FREE, client=httpx.Client(transport=httpx.MockTransport(fake)), key=key)
    return model, fake


def ok(content: str | None, **kwargs: Any) -> httpx.Response:
    return httpx.Response(200, json=completion(content, **kwargs))


def turn(**kwargs: Any) -> Turn:
    return Turn(QUESTION, tuple(load_context().values()), (), **kwargs)


def test_the_factory_builds_a_hosted_model_only_for_an_id_ending_free() -> None:
    context = load_context()
    assert isinstance(model_from_config({}, context), ScriptedModel)
    built = model_from_config({MODEL_VARIABLE: FREE}, context)
    assert isinstance(built, HostedModel)
    assert built.model_id == FREE
    for name in (
        "example/small-model",
        "example/small-model:free:extended",
        "example/small-model:FREE",
        ":free",
        "free",
    ):
        with pytest.raises(ModelNotConfigured):
            model_from_config({MODEL_VARIABLE: name}, context)


def test_the_model_itself_refuses_an_id_not_ending_free() -> None:
    with pytest.raises(ModelNotConfigured):
        HostedModel("example/small-model")


def test_a_request_asks_for_zero_priced_routing_and_the_reported_cost() -> None:
    model, fake = hosted(ok('{"calls": []}'))
    model.plan(turn())
    request = fake.requests[0]
    assert str(request.url) == ENDPOINT
    body = fake.body()
    assert body["model"] == FREE
    assert body["provider"] == {"max_price": {"prompt": 0, "completion": 0, "request": 0}}
    assert body["usage"] == {"include": True}
    assert body["temperature"] == 0
    assert "authorization" not in request.headers


def test_the_key_goes_as_a_bearer_token_only_when_it_is_set() -> None:
    model, fake = hosted(ok('{"calls": []}'), key="sk-example-not-a-key")
    model.plan(turn())
    assert [r.headers["authorization"] for r in fake.seen] == ["Bearer sk-example-not-a-key"] * 2
    built = model_from_config(
        {MODEL_VARIABLE: FREE, KEY_VARIABLE: "sk-example-not-a-key"}, load_context()
    )
    assert isinstance(built, HostedModel)
    assert built._headers["authorization"] == "Bearer sk-example-not-a-key"


@pytest.mark.parametrize(
    ("cost", "model"),
    [(0.0001, FREE), (1, FREE), (None, FREE), ("0", FREE), (True, FREE), (0, "example/paid")],
)
def test_a_reply_reporting_a_cost_no_cost_or_another_model_raises(cost: Any, model: str) -> None:
    answer = completion('{"calls": []}', cost=cost, model=model)
    if cost is None:
        del answer["usage"]["cost"]
    hosted_model, _ = hosted(httpx.Response(200, json=answer))
    with pytest.raises(PaidReply):
        hosted_model.plan(turn())


def refused(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("refused", request=request)


def timed_out(request: httpx.Request) -> httpx.Response:
    raise httpx.ReadTimeout("slow", request=request)


@pytest.mark.parametrize(
    "answer",
    [
        refused,
        timed_out,
        httpx.Response(429, json={"error": {"code": 429, "message": "rate limited"}}),
        httpx.Response(500, text="boom"),
        httpx.Response(200, text="not json"),
        httpx.Response(200, json=["a list"]),
        httpx.Response(200, json={"error": {"code": 400, "message": "provider error"}}),
        httpx.Response(200, json={"model": FREE, "choices": [], "usage": {"cost": 0}}),
        ok(None),
        ok("   "),
        httpx.Response(
            200,
            json={
                "model": FREE,
                "choices": [
                    {
                        "message": {"content": "partial"},
                        "finish_reason": "error",
                        "error": {"code": 502, "message": "upstream"},
                    }
                ],
                "usage": {"cost": 0},
            },
        ),
        httpx.Response(
            200,
            json={
                "model": FREE,
                "choices": [{"message": {"content": "partial"}, "finish_reason": "error"}],
                "usage": {"cost": 0},
            },
        ),
        httpx.Response(
            200,
            json={
                "model": FREE,
                "choices": [{"message": {"content": "partial"}, "error": {"code": 502}}],
                "usage": {"cost": 0},
            },
        ),
    ],
    ids=[
        "refused",
        "timeout",
        "rate-limit",
        "server-error",
        "not-json",
        "not-an-object",
        "error-body",
        "no-choice",
        "no-content",
        "blank-content",
        "choice-error-and-finish-reason",
        "choice-finish-reason-error",
        "choice-error",
    ],
)
def test_each_infrastructure_failure_raises_model_unavailable(answer: Any) -> None:
    model, _ = hosted(answer, answer)
    with pytest.raises(ModelUnavailable):
        model.plan(turn())
    with pytest.raises(ModelUnavailable):
        model.step(turn())


def test_a_plan_reads_the_calls_of_the_json_object() -> None:
    model, _ = hosted(
        ok(
            "```json\n"
            '{"calls": ["duplicate-payment-rate", {"query": "x", "tool": "list_tables"}, 5, {}]}'
            "\n```"
        )
    )
    assert model.plan(turn()) == (ToolCall(QUERY), ToolCall("x", "list_tables"))


@pytest.mark.parametrize(
    "content", ["no object here", '{"calls": "duplicate-payment-rate"}', "{not json}", "[]"]
)
def test_a_plan_with_no_calls_list_is_no_call(content: str) -> None:
    model, _ = hosted(ok(content))
    assert model.plan(turn()) == ()


def test_a_step_reads_a_call_or_a_reply() -> None:
    model, _ = hosted(
        ok('Sure. {"call": "duplicate-payment-rate"}'),
        ok('{"call": "t", "tool": "list_tables"}'),
        ok('{"reply": "The share is {duplicate-payment-rate:1:duplicate_payment_rate}."}'),
    )
    assert model.step(turn()) == ToolCall(QUERY)
    assert model.step(turn()) == ToolCall("t", "list_tables")
    assert model.step(turn()) == Reply(
        "The share is {duplicate-payment-rate:1:duplicate_payment_rate}."
    )


@pytest.mark.parametrize("content", ["The answer is plain text.", '{"call": 5}', '{"other": 1}'])
def test_a_step_with_no_call_or_reply_is_the_whole_text(content: str) -> None:
    model, _ = hosted(ok(content))
    assert model.step(turn()) == Reply(content)


def test_a_step_shows_everything_the_turn_holds() -> None:
    model, fake = hosted(ok('{"reply": "done"}'))
    citation = Citation(
        QUERY,
        "duplicate_payment_rate",
        1,
        "select 1",
        ("duplicate_payment_rate",),
        ((0.5,),),
        datetime(2026, 1, 1, tzinfo=UTC),
    )
    model.step(
        Turn(
            QUESTION,
            tuple(load_context().values()),
            (citation, Refusal("other", "the tool policy denied it")),
            (GlossaryTerm("t1", "Duplicate payment", "A planted definition."),),
            (ColumnDescription("payments", "vendor", "A planted description."),),
            (Exchange(1, "An earlier question?", "An earlier answer."),),
        )
    )
    shown = fake.body()["messages"][1]["content"]
    for expected in (
        QUESTION,
        QUERY,
        "A planted definition.",
        "A planted description.",
        "An earlier question?",
        "An earlier answer.",
        "{duplicate-payment-rate:1:duplicate_payment_rate} = 0.5",
        "the tool policy denied it",
    ):
        assert expected in shown
