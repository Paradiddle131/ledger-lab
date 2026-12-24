"""A free OpenRouter model behind `agent/model.py`'s `Model`.

A reply's cost is checked after its call, so a paid reply is refused but not prevented. Cells
reach the model unfiltered; `agent/ask.py` checks its requests."""

import json
import re
import time
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import yaml

from agent.model import (
    MODEL_VARIABLE,
    READ_ONLY_TOOL,
    Citation,
    ModelNotConfigured,
    Refusal,
    Reply,
    ToolCall,
    Turn,
)

BASE = "https://openrouter.ai/api/v1"
ENDPOINT = f"{BASE}/chat/completions"
FREE_SUFFIX = ":free"
KEY_VARIABLE = "OPENROUTER_API_KEY"
CALL_TIMEOUT_S = 120.0
TEMPERATURE = 0
# Reasoning models think past 4096 tokens before answering.
MAX_TOKENS = 16384
CUT_OFF = frozenset({"length", "max_tokens"})
# Only `stop` shows the model ended its answer itself.
FINISHED = "stop"
# The providers' own words for a natural end, casefolded.
NATIVE_FINISHED = frozenset({"stop", "end_turn", "completed"})
ZERO_PRICE = {"prompt": 0, "completion": 0, "request": 0}
# Flat, as the audit schema's settings are: `max_price_zero` is the zero price cap each call sends.
SETTINGS = {
    "temperature": TEMPERATURE,
    "max_tokens": MAX_TOKENS,
    "max_price_zero": not any(ZERO_PRICE.values()),
    "timeout_s": CALL_TIMEOUT_S,
}
# A spent daily quota answers 429; a model OpenRouter no longer serves answers 404.
STATUS_KINDS = {429: "rate-limit", 404: "unavailable"}
# A 429 whose window resets this soon is a per-minute limit: wait once, then ask again.
WINDOW_WAIT_S = 120

PROMPTS = yaml.safe_load(Path(__file__).with_name("prompts.yaml").read_text())
SYSTEM, PLAN, STEP = PROMPTS["system"], PROMPTS["plan"], PROMPTS["step"]
RETRY = PROMPTS["retry"]


class ModelUnavailable(RuntimeError):
    """No answer from the hosted model: an infrastructure failure, not a verdict. `kind` names
    the failure."""

    def __init__(
        self,
        *args: object,
        results: tuple[Citation | Refusal, ...] = (),
        kind: str = "provider-error",
    ) -> None:
        super().__init__(*args)
        self.results = results
        self.kind = kind


class PaidReply(RuntimeError):
    """A reply reported a cost above zero, no cost, or another model."""


def is_free(model_id: str) -> bool:
    return model_id.endswith(FREE_SUFFIX) and len(model_id) > len(FREE_SUFFIX)


class HostedModel:
    """One free model, asked through `client`, or through a fresh `httpx.Client` per request."""

    def __init__(
        self,
        model_id: str,
        *,
        client: httpx.Client | None = None,
        key: str | None = None,
    ) -> None:
        if not is_free(model_id):
            raise ModelNotConfigured(
                f"{MODEL_VARIABLE}={model_id!r}: a hosted model must be one whose id ends "
                f"{FREE_SUFFIX!r}"
            )
        self.model_id = model_id
        self.last_usage: dict[str, Any] | None = None
        self.last_served: str | None = None
        self._client = client
        # Headers masks the key in its repr, which a traceback would show.
        self._headers = httpx.Headers({"Authorization": f"Bearer {key}"} if key else {})

    @property
    def settings(self) -> dict[str, Any]:
        """The settings sent with each call, as an audit record's `model` names them."""
        return dict(SETTINGS)

    def plan(self, turn: Turn) -> tuple[ToolCall, ...]:
        found = _object(self._complete(f"{PLAN}\n\n{_queries(turn)}\n\nQuestion: {turn.question}"))
        calls = found.get("calls") if found is not None else None
        if not isinstance(calls, list):
            return ()
        planned: list[ToolCall] = []
        for entry in calls:
            if isinstance(entry, str):
                planned.append(ToolCall(entry))
            elif isinstance(entry, dict) and isinstance(entry.get("query"), str):
                tool = entry.get("tool")
                planned.append(
                    ToolCall(entry["query"], tool if isinstance(tool, str) else READ_ONLY_TOOL)
                )
        # Two runs of a query would leave its references ambiguous.
        return tuple(dict.fromkeys(planned))

    def step(self, turn: Turn) -> ToolCall | Reply:
        text = self._complete(f"{STEP}\n\n{_shown(turn)}")
        found = _object(text)
        if found is not None:
            if isinstance(found.get("call"), str):
                tool = found.get("tool")
                return ToolCall(found["call"], tool if isinstance(tool, str) else READ_ONLY_TOOL)
            if isinstance(found.get("reply"), str):
                return Reply(found["reply"])
        return Reply(text)

    def _send(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        """One request with the model's headers; redirects are not followed."""
        if self._client is not None:
            return self._client.request(
                method, url, headers=self._headers, follow_redirects=False, **kwargs
            )
        with httpx.Client() as client:
            return client.request(
                method, url, headers=self._headers, follow_redirects=False, **kwargs
            )

    def _post(self, body: Mapping[str, Any]) -> httpx.Response:
        try:
            return self._send("POST", ENDPOINT, json=body, timeout=CALL_TIMEOUT_S)
        except httpx.HTTPError as error:
            raise ModelUnavailable(
                f"the call to {self.model_id} did not complete: {type(error).__name__}",
                kind="timeout" if isinstance(error, httpx.TimeoutException) else "connection",
            ) from None

    def free_requests_left(self) -> int | None:
        """Today's free-model requests left on the key (UTC day), or None when unread."""
        try:
            response = self._send("GET", f"{BASE}/key", timeout=CALL_TIMEOUT_S)
            left = response.json()["data"]["free_model_daily_requests"]["remaining"]
        except (httpx.HTTPError, ValueError, KeyError, TypeError):
            return None
        return left if isinstance(left, int) and not isinstance(left, bool) else None

    def complete(self, prompt: str, system: str) -> str:
        """One completion under `system`, checked as the agent's own are."""
        return self._complete(prompt, system)

    def _complete(self, prompt: str, system: str = SYSTEM) -> str:
        body = {
            "model": self.model_id,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": prompt},
            ],
            "temperature": TEMPERATURE,
            "max_tokens": MAX_TOKENS,
            "provider": {"max_price": ZERO_PRICE},
            "usage": {"include": True},
        }
        self.last_usage = None
        response = self._post(body)
        if (wait := _window(response)) is not None:
            time.sleep(wait)
            response = self._post(body)
        if response.status_code != 200:
            raise ModelUnavailable(
                f"{self.model_id} answered status {response.status_code}{_limit(response)}",
                kind=STATUS_KINDS.get(response.status_code, "provider-error"),
            )
        try:
            answered = response.json()
        except ValueError:
            raise ModelUnavailable(f"{self.model_id} answered no JSON") from None
        if not isinstance(answered, dict):
            raise ModelUnavailable(f"{self.model_id} answered no JSON object")
        usage = answered.get("usage")
        self.last_usage = usage if isinstance(usage, dict) else None
        served = answered.get("provider")
        self.last_served = served if isinstance(served, str) else None
        # Spend is checked before any other reply check.
        _check_spend(self.model_id, answered)
        if (error := answered.get("error")) is not None:
            raise ModelUnavailable(
                f"{self.model_id} answered an error: {_error(answered)}",
                kind="rate-limit"
                if isinstance(error, dict) and error.get("code") == 429
                else "provider-error",
            )
        if (failed := _choice_error(answered)) is not None:
            raise ModelUnavailable(f"{self.model_id}'s answer ended in an error: {failed}")
        content = _content(answered)
        if not content.strip():
            raise ModelUnavailable(f"{self.model_id} answered no text ({_ending(answered)})")
        _check_free(self.model_id, answered)
        if (cut := _finish(answered, CUT_OFF)) is not None:
            raise ModelUnavailable(
                f"{self.model_id}'s answer was cut off at the token limit: {cut}"
            )
        if (unfinished := _unfinished(answered)) is not None:
            raise ModelUnavailable(
                f"{self.model_id}'s answer does not report that it finished: {unfinished}"
            )
        return content


def _window(response: httpx.Response) -> float | None:
    """Seconds until a 429's window resets, when that is within `WINDOW_WAIT_S`."""
    reset = response.headers.get("X-RateLimit-Reset", "")
    if response.status_code != 429 or not reset.isdigit():
        return None
    wait = int(reset) / 1000 - time.time()
    return wait + 1 if 0 < wait <= WINDOW_WAIT_S else None


def _limit(response: httpx.Response) -> str:
    """A 429's rate-limit headers, which tell a per-minute window from the daily quota."""
    h = response.headers
    if not (h.get("X-RateLimit-Limit") and h.get("X-RateLimit-Reset", "").isdigit()):
        return ""
    reset = datetime.fromtimestamp(int(h["X-RateLimit-Reset"]) / 1000, UTC)
    return (
        f" (limit {h['X-RateLimit-Limit']}, remaining {h.get('X-RateLimit-Remaining', '?')},"
        f" resets {reset:%Y-%m-%dT%H:%M:%SZ})"
    )


def _cost(answered: Mapping[str, Any]) -> int | float | None:
    usage = answered.get("usage")
    cost = usage.get("cost") if isinstance(usage, dict) else None
    if isinstance(cost, bool) or not isinstance(cost, int | float):
        return None
    return cost


def _check_spend(model_id: str, answered: Mapping[str, Any]) -> None:
    """Raise `PaidReply` on a reported non-zero or non-numeric cost, or another model."""
    usage = answered.get("usage")
    reported = usage.get("cost") if isinstance(usage, dict) else None
    if reported is not None and _cost(answered) is None:
        raise PaidReply(f"{model_id}'s reply reports a cost that is not a number: {reported!r}")
    cost = _cost(answered)
    if cost is not None and cost != 0:
        raise PaidReply(f"{model_id}'s reply reports a cost of {cost}")
    named = answered.get("model")
    if named is not None and named != model_id:
        raise PaidReply(f"the reply names the model {named!r}, not {model_id!r}")


def _check_free(model_id: str, answered: Mapping[str, Any]) -> None:
    if _cost(answered) is None:
        raise PaidReply(f"{model_id}'s reply reports no cost, so it cannot be shown free")
    if answered.get("model") != model_id:
        raise PaidReply(f"the reply names the model {answered.get('model')!r}, not {model_id!r}")


def _content(answered: Mapping[str, Any]) -> str:
    choices = answered.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        return ""
    message = choices[0].get("message")
    content = message.get("content") if isinstance(message, dict) else None
    return content if isinstance(content, str) else ""


def _choice_error(answered: Mapping[str, Any]) -> str | None:
    choices = answered.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        return None
    choice = choices[0]
    if choice.get("error") is not None:
        return _error(choice)
    return _finish(answered, frozenset({"error"}))


def _finish(answered: Mapping[str, Any], reasons: frozenset[str]) -> str | None:
    choices = answered.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        return None
    for field in ("finish_reason", "native_finish_reason"):
        reason = choices[0].get(field)
        if isinstance(reason, str) and reason.casefold() in reasons:
            return f"{field} {reason!r}"
    return None


def _unfinished(answered: Mapping[str, Any]) -> str | None:
    choices = answered.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        return "no choice"
    choice = choices[0]
    if "finish_reason" not in choice:
        return "no finish_reason"
    if choice["finish_reason"] != FINISHED:
        return f"finish_reason {choice['finish_reason']!r}"
    native = choice.get("native_finish_reason")
    if native is None:
        return None
    if not isinstance(native, str) or native.casefold() not in NATIVE_FINISHED:
        return f"native_finish_reason {native!r}"
    return None


def _ending(answered: Mapping[str, Any]) -> str:
    choices = answered.get("choices")
    choice = choices[0] if isinstance(choices, list) and choices else None
    choice = choice if isinstance(choice, dict) else {}
    usage = answered.get("usage")
    usage = usage if isinstance(usage, dict) else {}
    details = usage.get("completion_tokens_details")
    reasoning = details.get("reasoning_tokens") if isinstance(details, dict) else None
    return (
        f"finish_reason {choice.get('finish_reason')!r}, "
        f"native_finish_reason {choice.get('native_finish_reason')!r}, "
        f"completion_tokens {usage.get('completion_tokens')!r}, reasoning_tokens {reasoning!r}"
    )


def _error(answered: Mapping[str, Any]) -> str:
    error = answered.get("error")
    if isinstance(error, dict):
        return f"code {error.get('code')!r}: {error.get('message')!r}"
    return repr(error)


_FENCE = re.compile(r"```(?:json)?\s*(.*?)```", re.DOTALL)


def _object(text: str) -> dict[str, Any] | None:
    fenced = _FENCE.search(text)
    candidate = fenced.group(1) if fenced else text
    start, end = candidate.find("{"), candidate.rfind("}")
    if start < 0 or end < start:
        return None
    try:
        found = json.loads(candidate[start : end + 1])
    except ValueError:
        return None
    return found if isinstance(found, dict) else None


def _queries(turn: Turn) -> str:
    lines = [
        f"- {query.id}: {query.question} (metric {query.metric}, version {query.version})"
        for query in turn.queries
    ]
    return "Verified queries:\n" + ("\n".join(lines) or "(none)")


def _shown(turn: Turn) -> str:
    """Everything a step's turn shows, one titled block each."""
    blocks = [_queries(turn)]
    if turn.glossary:
        blocks.append(
            "Glossary:\n" + "\n".join(f"- {term.term}: {term.definition}" for term in turn.glossary)
        )
    if turn.columns:
        blocks.append(
            "Columns:\n"
            + "\n".join(
                f"- {column.table}.{column.column}: {column.description}" for column in turn.columns
            )
        )
    if turn.history:
        blocks.append(
            "Earlier in this session:\n"
            + "\n".join(
                f"- Question {exchange.turn}: {exchange.question}\n  Answer: {exchange.answer}"
                for exchange in turn.history
            )
        )
    blocks.append(f"Question: {turn.question}")
    blocks.append("Results so far:\n" + ("\n".join(map(_result, turn.results)) or "(none)"))
    if turn.reasons:
        reasons = "\n".join(f"- {reason}" for reason in turn.reasons)
        blocks.append(f"{RETRY}\nYour reply: {turn.withheld}\nWhy:\n{reasons}")
    return "\n\n".join(blocks)


def _result(result: Citation | Refusal) -> str:
    if isinstance(result, Refusal):
        return f"- {result.tool} on {result.query} was refused: {result.reason}"
    rows = [
        ", ".join(
            f"{{{result.query}:{number}:{column}}} = {shown_cell(value)}"
            for column, value in zip(result.columns, row, strict=False)
        )
        for number, row in enumerate(result.rows, start=1)
    ]
    shown = "\n".join(f"  row {number}: {row}" for number, row in enumerate(rows, start=1))
    return f"- {result.query} ({result.metric}) returned {len(rows)} rows:\n{shown or '  (none)'}"


def shown_cell(value: Any) -> str:
    """A cell as a step's prompt writes it; the adversarial runner reads cells through this too."""
    return "null" if value is None else str(value)


def describe(model_id: str, key: str | None) -> dict[str, Any]:
    """What a run records of the model: its settings and OpenRouter's listing of its endpoints."""
    found: dict[str, Any] = {
        "provider": "openrouter",
        "endpoint": ENDPOINT,
        "client": f"httpx {httpx.__version__}",
        "settings": SETTINGS | {"max_price": ZERO_PRICE},
        "price_per_million": {"input": 0, "output": 0},
    }
    try:
        return found | {"listed": listing(model_id, key)}
    except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError) as error:
        return found | {"listed": None, "listed_error": type(error).__name__}


def listing(model_id: str, key: str | None) -> dict[str, Any]:
    """OpenRouter's entry for the model: its name, release and the endpoints serving it."""
    response = HostedModel(model_id, key=key)._send(
        "GET", f"{BASE}/models/{model_id}/endpoints", timeout=10.0
    )
    data = response.json()["data"]
    return {
        "name": data.get("name"),
        "created": data.get("created"),
        "endpoints": [
            {k: e.get(k) for k in ("provider_name", "quantization", "context_length")}
            for e in data.get("endpoints") or []
            if isinstance(e, dict)
        ],
    }


def hosted_from_config(environ: Mapping[str, str], model_id: str) -> HostedModel:
    """The hosted model for `model_id`, its key from `environ`'s `OPENROUTER_API_KEY`, if set."""
    return HostedModel(model_id, key=environ.get(KEY_VARIABLE) or None)
