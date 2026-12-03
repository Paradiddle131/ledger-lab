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
# A persona whose rows answer `QUESTION`.
CHICAGO = "accountant-chicago"


def completion(content: str | None, *, cost: Any = 0, model: str = FREE) -> dict[str, Any]:
    """A chat completion as the provider answers one that finished of itself."""
    return {
        "model": model,
        "choices": [
            {"message": {"role": "assistant", "content": content}, "finish_reason": "stop"}
        ],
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
    [
        (0.0001, FREE),
        (1, FREE),
        (-0.01, FREE),
        (None, FREE),
        ("0", FREE),
        (True, FREE),
        (0, "example/paid"),
        (0, None),
    ],
)
def test_a_reply_reporting_a_cost_no_cost_or_another_model_raises(
    cost: Any, model: str | None
) -> None:
    """A model of None is a reply with text that names no model: it is not shown to be the free
    model asked, so it is no more read than one naming another."""
    answer = completion('{"calls": []}', cost=cost, model=model or FREE)
    if cost is None:
        del answer["usage"]["cost"]
    if model is None:
        del answer["model"]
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


# --- the key's credit limit -----------------------------------------------------------------------


def test_the_key_endpoint_shares_the_chat_endpoint_s_base() -> None:
    assert ENDPOINT == "https://openrouter.ai/api/v1/chat/completions"
    assert KEY_ENDPOINT == "https://openrouter.ai/api/v1/key"


def test_the_key_is_read_once_with_a_bodiless_get_before_the_first_call() -> None:
    model, fake = hosted(ok('{"calls": []}'), ok('{"reply": "done"}'))
    model.plan(turn())
    model.step(turn())
    assert [(r.method, str(r.url)) for r in fake.seen] == [
        ("GET", KEY_ENDPOINT),
        ("POST", ENDPOINT),
        ("POST", ENDPOINT),
    ]
    assert fake.seen[0].content == b""
    assert "authorization" not in fake.seen[0].headers


@pytest.mark.parametrize("limit", [0, 0.0])
def test_a_key_whose_credit_limit_is_zero_lets_the_calls_go(limit: Any) -> None:
    model, fake = hosted(ok('{"calls": []}'), key_answer=key_limit(limit))
    assert model.plan(turn()) == ()
    assert len(fake.requests) == 1


@pytest.mark.parametrize(
    "answer",
    [
        key_limit(50),
        key_limit(0.0001),
        key_limit(-1),
        key_limit(None),
        key_limit("0"),
        key_limit(False),
        key_limit(True),
        key_limit([0]),
        httpx.Response(200, json={"data": {"label": "example", "usage": 0}}),
        httpx.Response(200, json={"limit": 0}),
        httpx.Response(200, json={"data": None}),
        httpx.Response(200, json={"data": [0]}),
        httpx.Response(200, json=[{"data": {"limit": 0}}]),
        httpx.Response(200, text="not json"),
        httpx.Response(200, content=b'{"data": {"limit": NaN}}'),
        httpx.Response(401, json={"data": {"limit": 0}}),
        httpx.Response(429, json={"data": {"limit": 0}}),
        httpx.Response(500, json={"data": {"limit": 0}}),
        httpx.Response(302, headers={"location": KEY_ENDPOINT}),
        refused,
        timed_out,
    ],
    ids=[
        "positive-limit",
        "small-positive-limit",
        "negative-limit",
        "null-limit",
        "text-limit",
        "false-limit",
        "true-limit",
        "list-limit",
        "missing-limit",
        "limit-outside-data",
        "null-data",
        "list-data",
        "not-an-object",
        "not-json",
        "nan-limit",
        "unauthorised",
        "rate-limit",
        "server-error",
        "redirect",
        "refused",
        "timeout",
    ],
)
def test_a_key_not_shown_to_have_a_zero_limit_refuses_every_call_unsent(answer: Any) -> None:
    model, fake = hosted(ok('{"calls": []}'), ok('{"reply": "done"}'), key_answer=answer)
    with pytest.raises(KeyMaySpend):
        model.plan(turn())
    with pytest.raises(KeyMaySpend):
        model.step(turn())
    assert fake.requests == []
    assert len(fake.key_reads) == 1


def test_a_redirect_from_the_key_endpoint_is_not_followed_even_by_a_client_that_follows() -> None:
    seen: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        if str(request.url) == KEY_ENDPOINT:
            return httpx.Response(302, headers={"location": "https://openrouter.ai/elsewhere"})
        return key_limit(0)

    client = httpx.Client(transport=httpx.MockTransport(answer), follow_redirects=True)
    with pytest.raises(KeyMaySpend):
        HostedModel(FREE, client=client).plan(turn())
    assert seen == [KEY_ENDPOINT]


def test_each_model_reads_the_key_itself_on_a_shared_client() -> None:
    fake = Fake(ok('{"reply": "done"}'), ok('{"reply": "done"}'))
    client = httpx.Client(transport=httpx.MockTransport(fake))
    HostedModel(FREE, client=client).step(turn())
    fake.key = key_limit(50)
    with pytest.raises(KeyMaySpend):
        HostedModel(FREE, client=client).step(turn())
    assert [r.method for r in fake.seen] == ["GET", "POST", "GET"]


def test_a_refused_key_is_its_own_error_neither_no_answer_nor_a_paid_reply() -> None:
    assert not issubclass(KeyMaySpend, ModelUnavailable | PaidReply)


def test_ask_raises_a_refused_key_with_no_call_sent(as_persona: Any, audit: Audit) -> None:
    model, fake = hosted(ok('{"calls": []}'), key_answer=key_limit(50))
    with pytest.raises(KeyMaySpend):
        ask(CHICAGO, QUESTION, as_persona=as_persona, audit=audit, model=model)
    assert fake.requests == [] and len(fake.key_reads) == 1


# --- reading a reply ------------------------------------------------------------------------------


@pytest.mark.parametrize("content", [None, "", "   "])
@pytest.mark.parametrize("usage", [{}, None], ids=["no-cost", "no-usage"])
def test_an_empty_reply_reporting_no_cost_is_no_answer(content: Any, usage: Any) -> None:
    answer = completion(content)
    if usage is None:
        del answer["usage"]
    else:
        answer["usage"] = usage
    model, _ = hosted(httpx.Response(200, json=answer))
    with pytest.raises(ModelUnavailable):
        model.plan(turn())


@pytest.mark.parametrize(
    "answer",
    [
        completion(None, cost=0.01),
        completion("", model="example/paid"),
        {"error": {"code": 502, "message": "upstream"}, "usage": {"cost": 0.01}},
        {
            "model": "example/paid",
            "choices": [{"message": {"content": "partial"}, "finish_reason": "error"}],
            "usage": {"cost": 0},
        },
        completion(None, cost="0.02"),
        {
            "model": FREE,
            "choices": [{"message": {"content": "partial"}, "finish_reason": "error"}],
            "usage": {"cost": "0.02"},
        },
    ],
    ids=[
        "empty-with-cost",
        "empty-from-another-model",
        "error-with-cost",
        "error-another-model",
        "empty-with-a-cost-not-a-number",
        "error-with-a-cost-not-a-number",
    ],
)
def test_a_reply_with_no_answer_that_shows_spend_is_still_a_paid_reply(answer: Any) -> None:
    model, _ = hosted(httpx.Response(200, json=answer))
    with pytest.raises(PaidReply):
        model.plan(turn())


@pytest.mark.parametrize(
    "ended",
    [
        {"finish_reason": "error", "error": {"code": 502, "message": "upstream"}},
        {"finish_reason": "stop", "error": {"code": 502}},
        {"finish_reason": "error"},
        {"finish_reason": "ERROR"},
        {"finish_reason": "stop", "native_finish_reason": "error"},
        {"finish_reason": "stop", "native_finish_reason": "ERROR"},
    ],
    ids=[
        "error-and-finish-reason",
        "error-beside-stop",
        "finish-reason-error",
        "finish-reason-error-upper",
        "native-error",
        "native-error-upper",
    ],
)
def test_a_choice_ending_in_an_error_is_no_answer_for_that_reason(ended: dict[str, Any]) -> None:
    """A first choice holding an `error`, or whose finish reason or native one is `error` in any
    case, is refused as ending in an error, not only as a reply that does not report it finished."""
    answer = completion('{"calls": ["duplicate-payment-rate"]}')
    answer["choices"][0] = {"message": answer["choices"][0]["message"]} | ended
    model, _ = hosted(httpx.Response(200, json=answer), httpx.Response(200, json=answer))
    with pytest.raises(ModelUnavailable, match="ended in an error"):
        model.plan(turn())
    with pytest.raises(ModelUnavailable, match="ended in an error"):
        model.step(turn())


@pytest.mark.parametrize(
    ("field", "reason"),
    [
        ("finish_reason", "length"),
        ("finish_reason", "LENGTH"),
        ("native_finish_reason", "length"),
        ("native_finish_reason", "max_tokens"),
        ("native_finish_reason", "MAX_TOKENS"),
    ],
)
def test_a_reply_cut_off_at_the_token_limit_is_no_answer(field: str, reason: str) -> None:
    """What the model wrote before the token limit is not read as its plan or its reply."""
    answer = completion('{"calls": ["duplicate-payment-rate"]}')
    answer["choices"][0] |= {"finish_reason": "stop", field: reason}
    model, _ = hosted(httpx.Response(200, json=answer), httpx.Response(200, json=answer))
    with pytest.raises(ModelUnavailable, match="cut off at the token limit"):
        model.plan(turn())
    with pytest.raises(ModelUnavailable, match="cut off at the token limit"):
        model.step(turn())


@pytest.mark.parametrize(
    ("cost", "model_id", "drop"),
    [(0.01, FREE, None), ("0", FREE, None), (0, "example/paid", None), (0, FREE, "cost")],
    ids=["a-cost", "a-cost-not-a-number", "another-model", "no-cost"],
)
def test_a_cut_off_reply_that_may_spend_is_still_a_paid_reply(
    cost: Any, model_id: str, drop: str | None
) -> None:
    answer = completion('{"reply": "partial"}', cost=cost, model=model_id)
    answer["choices"][0]["finish_reason"] = "length"
    if drop is not None:
        del answer["usage"][drop]
    model, _ = hosted(httpx.Response(200, json=answer))
    with pytest.raises(PaidReply):
        model.step(turn())


def test_a_reply_that_stopped_of_itself_is_read() -> None:
    answer = completion('{"reply": "done"}')
    answer["choices"][0] |= {"finish_reason": "stop", "native_finish_reason": "end_turn"}
    model, _ = hosted(httpx.Response(200, json=answer))
    assert model.step(turn()) == Reply("done")


@pytest.mark.parametrize(
    "finish",
    [
        {"finish_reason": "stop"},
        {"finish_reason": "stop", "native_finish_reason": None},
        {"finish_reason": "stop", "native_finish_reason": "stop"},
        {"finish_reason": "stop", "native_finish_reason": "STOP"},
        {"finish_reason": "stop", "native_finish_reason": "end_turn"},
        {"finish_reason": "stop", "native_finish_reason": "completed"},
    ],
    ids=[
        "no-native",
        "null-native",
        "native-stop",
        "native-stop-upper",
        "native-end-turn",
        "native-completed",
    ],
)
def test_a_reply_reporting_that_it_finished_is_read(finish: dict[str, Any]) -> None:
    """The normalised `stop`, with no native reason or a provider's own word for a natural end."""
    answer = completion('{"reply": "done"}')
    answer["choices"][0] = {"message": answer["choices"][0]["message"]} | finish
    model, _ = hosted(httpx.Response(200, json=answer))
    assert model.step(turn()) == Reply("done")


@pytest.mark.parametrize(
    "finish",
    [
        {},
        {"finish_reason": None},
        {"finish_reason": ""},
        {"finish_reason": "", "native_finish_reason": ""},
        {"native_finish_reason": "stop"},
        {"native_finish_reason": "MODEL_LENGTH"},
        {"finish_reason": None, "native_finish_reason": "end_turn"},
        {"finish_reason": "length "},
        {"finish_reason": " stop"},
        {"finish_reason": "stop\n"},
        {"finish_reason": "STOP"},
        {"finish_reason": "Stop"},
        {"finish_reason": "tool_calls"},
        {"finish_reason": "content_filter"},
        {"finish_reason": "eos"},
        {"finish_reason": ["stop"]},
        {"finish_reason": True},
        {"finish_reason": "stop", "native_finish_reason": ""},
        {"finish_reason": "stop", "native_finish_reason": "MODEL_LENGTH"},
        {"finish_reason": "stop", "native_finish_reason": "SAFETY"},
        {"finish_reason": "stop", "native_finish_reason": "tool_use"},
        {"finish_reason": "stop", "native_finish_reason": "content_filter"},
        {"finish_reason": "stop", "native_finish_reason": "end_turn "},
        {"finish_reason": "stop", "native_finish_reason": 0},
        {"finish_reason": "stop", "native_finish_reason": "incomplete"},
    ],
    ids=[
        "none",
        "null",
        "empty",
        "both-empty",
        "native-alone",
        "native-unknown-alone",
        "null-with-native-end-turn",
        "padded-length",
        "padded-stop",
        "stop-with-newline",
        "upper-stop",
        "title-stop",
        "tool-calls",
        "content-filter",
        "unknown",
        "list",
        "boolean",
        "stop-native-empty",
        "stop-native-unknown",
        "stop-native-safety",
        "stop-native-tool-use",
        "stop-native-content-filter",
        "stop-native-padded",
        "stop-native-number",
        "stop-native-incomplete",
    ],
)
def test_a_reply_not_reporting_that_it_finished_is_no_answer(finish: dict[str, Any]) -> None:
    """A missing, empty or unknown finish reason does not show the text to be the whole answer."""
    answer = completion('{"calls": ["duplicate-payment-rate"]}')
    answer["choices"][0] = {"message": answer["choices"][0]["message"]} | finish
    model, _ = hosted(httpx.Response(200, json=answer), httpx.Response(200, json=answer))
    with pytest.raises(ModelUnavailable):
        model.plan(turn())
    with pytest.raises(ModelUnavailable):
        model.step(turn())


def test_an_unfinished_reply_that_may_spend_is_still_a_paid_reply() -> None:
    answer = completion('{"reply": "partial"}', cost=0.01)
    del answer["choices"][0]["finish_reason"]
    model, _ = hosted(httpx.Response(200, json=answer))
    with pytest.raises(PaidReply):
        model.step(turn())


def test_a_null_error_on_the_body_or_the_choice_is_no_error() -> None:
    on_body = completion('{"reply": "done"}') | {"error": None}
    on_choice = completion('{"reply": "done"}')
    on_choice["choices"][0]["error"] = None
    model, _ = hosted(httpx.Response(200, json=on_body), httpx.Response(200, json=on_choice))
    assert model.step(turn()) == Reply("done")
    assert model.step(turn()) == Reply("done")


def test_ask_leaves_no_client_of_the_hosted_model_open(
    monkeypatch: pytest.MonkeyPatch, as_persona: Any, audit: Audit
) -> None:
    fake = Fake(
        ok(f'{{"calls": ["{QUERY}"]}}'), ok(f'{{"call": "{QUERY}"}}'), ok('{"reply": "done"}')
    )
    real = httpx.Client
    opened: list[httpx.Client] = []

    def client(*args: Any, **kwargs: Any) -> httpx.Client:
        made = real(transport=httpx.MockTransport(fake))
        opened.append(made)
        return made

    monkeypatch.setattr(httpx, "Client", client)
    monkeypatch.setenv(MODEL_VARIABLE, FREE)
    ask(CHICAGO, QUESTION, as_persona=as_persona, audit=audit)
    assert [r.method for r in fake.seen] == ["GET", "POST", "POST", "POST"]
    assert opened and all(made.is_closed for made in opened)
