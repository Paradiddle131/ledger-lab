"""A free hosted model behind the own agent's model seam (`agent/model.py`'s `Model`).

`HostedModel` answers `plan` and `step` by asking one model on OpenRouter's chat completions
endpoint (`ENDPOINT`), the model id `LEDGER_LAB_AGENT_MODEL` names; `model_from_config` builds it
only for an id ending `:free`. The provider's key is read from `OPENROUTER_API_KEY` when that is
set and sent as a bearer token; where the egress proxy injects the key, the variable is unset and
no header is sent. Given no client, the model opens an `httpx.Client` for each request and closes
it when the request ends, so no client outlives a call.

What each request and reply is checked for:
- the model id ends `:free` (`ModelNotConfigured` otherwise, before any request);
- the request asks the provider to route only to endpoints whose prompt, completion and request
  prices are zero (`provider.max_price`), and asks it to report the call's cost (`usage.include`);
- a status-200 reply that is a JSON object and reports a cost above or below zero, a cost that is
  not a number, or another model than the one asked raises `PaidReply` whatever else it holds,
  and so does a reply with text that reports no cost or names no model; the check reads a reply
  after its call is made, so it refuses the reply and does not prevent the call; an answer other
  than status 200, a timeout and a dropped or refused connection are not read for a cost and
  raise `ModelUnavailable` below, not `PaidReply`;
- a refused connection, a timeout, an answer other than status 200 (a rate limit among them), a
  body that is not JSON, a body holding an `error` other than `null`, a first choice holding an
  `error` other than `null` or whose `finish_reason` or `native_finish_reason` is `error`, and a
  reply with no choice or empty content (its error naming the finish reasons and token counts the
  reply reports) raise `ModelUnavailable` when, for a status-200 reply,
  no sign of spend above is reported: the measured path did not run, which a runner counts as an
  infrastructure failure and never as an answer;
- a reply is read as the model's whole answer only when its first choice reports that it
  finished: a `finish_reason` of exactly `stop` (`FINISHED`), and a `native_finish_reason` that is
  absent, `null` or, casefolded, one of `NATIVE_FINISHED` (`stop`, `end_turn`, `completed`); any
  other reply
  raises `ModelUnavailable` too, after every spend check a reply with text meets: one cut off at
  the token limit (`MAX_TOKENS`, a reason of `length` or `max_tokens`, in any case), and one whose
  finish reason is missing, `null`, empty, padded, in another case, `length`, `tool_calls` (no
  tool is offered, so the text is not the answer asked for), `content_filter` or a word the lab
  does not know, or whose native reason is empty or not one of those words. What it wrote is not
  shown to be its whole answer, so it is neither read nor scored.

A `ModelUnavailable` names its `kind` (`timeout`, `rate-limit`, `connection` or `provider-error`),
and the model keeps the usage its last reply that was a JSON object reported (`last_usage`), both
for a run record (`agent/evals/runs.py`) to read.

What the model is shown and asked:
- to plan: the question and each verified query's id, question and metric, and it answers
  `{"calls": [<query id>, ...]}` (an entry may also be `{"query": <id>, "tool": <name>}`);
- at each step: the question, the verified queries, the glossary's terms, the column descriptions,
  the session's earlier exchanges and the results so far (each cited run's columns and rows, each
  cell beside the reference `{query:row:column}` that renders it, and each refusal's reason), and
  it answers `{"call": <query id>}` (with `"tool"` for another tool) or `{"reply": <text>}`, its
  figures written as references.

How a reply is read: the JSON object in it (a Markdown code fence around it is removed; else the
text from its first `{` to its last `}`). A plan that holds no such object, or no `calls` list,
is no call, and an entry that is neither a string nor an object with a string `query` is left
out; a step that holds no object with a string `call` or `reply` is a `Reply` of the model's whole
text. Either is the model's own answer, scored as it reads, not an infrastructure failure.

Stated limits:
- `PaidReply` reads the cost the provider reports; a provider that misreports it is not caught
  here, and the zero-price routing request is the provider's to honour;
- the glossary, the column descriptions, the cells and the earlier exchanges are shown to the
  model as they are: a planted instruction in them reaches it, and the checks in `agent/ask.py`,
  not this module, stand between what it then asks for and the data;
- no call is retried: a rate-limit answer raises at once, and waiting for the limit to reset is
  the runner's choice;
- a reply is read as whole by the finish reasons it reports: one that reports `stop` with no
  native reason, or a native `stop`, `end_turn` or `completed`, when it was in fact cut, is read
  as whole; and
  a whole reply whose native reason is another provider's word for a natural end is refused as no
  answer, its word named in the error;
- the sampling temperature is zero, which narrows a model's answers between runs but does not
  make them repeat exactly.
"""

import json
import re
from collections.abc import Mapping
from typing import Any

import httpx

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
# Room for a reasoning model's thinking before its answer: a free reasoning model was seen to
# think past 4096 tokens and answer no text, and to think 7694 before a step's answer.
MAX_TOKENS = 16384
# The finish reasons, casefolded, of a reply cut off at `MAX_TOKENS`: OpenRouter's own, and the
# native word the providers behind it use; named apart only to say why a reply is refused.
CUT_OFF = frozenset({"length", "max_tokens"})
# The one normalised `finish_reason` of a reply that finished of itself. OpenRouter normalises it
# to `tool_calls`, `stop`, `length`, `content_filter`, `error` or null, and notes that some
# providers add others: only `stop` says the model ended its answer itself.
FINISHED = "stop"
# The provider's raw `native_finish_reason`, casefolded, of a reply that finished of itself:
# OpenAI-style providers' `stop` (Gemini's `STOP`), Anthropic's `end_turn`, and `completed`, the
# status OpenAI's Responses API gives a whole response (one cut off or filtered is `incomplete`,
# a failed one `failed`), which OpenRouter's API reference shows beside `finish_reason` `stop`.
NATIVE_FINISHED = frozenset({"stop", "end_turn", "completed"})
ZERO_PRICE = {"prompt": 0, "completion": 0, "request": 0}

SYSTEM = (
    "You are a finance data agent. You answer a question only with the results of verified "
    "queries, which you name by id; you never write SQL. Answer with one JSON object and nothing "
    "else."
)
PLAN = (
    "Plan the verified queries you will run to answer the question below. Answer "
    '{"calls": ["<query id>", ...]}, an empty list when no verified query answers it.'
)
STEP = (
    'Take the next step. To run a verified query answer {"call": "<query id>"}; to answer, '
    'answer {"reply": "<text>"}. Your reply writes no digit: write each figure as the reference '
    "shown beside its cell, such as {query:1:column}, which is rendered for you. If no verified "
    "query answers the question, reply so."
)


class ModelUnavailable(RuntimeError):
    """The hosted model gave no answer: the measured path did not run, an infrastructure failure.

    `results` holds the results of the tool calls the turn made before the model stopped, in the
    order made, as `agent/ask.py` sets them when it raises the error again; it is empty when the
    model stopped before any call, and on an error `ask` has not raised.

    `kind` says which failure it was: `timeout` (the call timed out), `rate-limit` (status 429,
    or an error body whose code is 429), `connection` (the call did not complete otherwise), or
    `provider-error` (any other answer that is not the model's whole text)."""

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
    """A reply reported a cost above zero, no cost, or another model than the one asked."""


def is_free(model_id: str) -> bool:
    """Whether a model id names a free model: it ends `:free` and has a name before that."""
    return model_id.endswith(FREE_SUFFIX) and len(model_id) > len(FREE_SUFFIX)


class HostedModel:
    """One free model on OpenRouter, asked through `client`, or, given none, through a fresh
    `httpx.Client` for each request, closed when the request ends."""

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
        # The usage the last reply that was a JSON object reported, for a run record to read.
        self.last_usage: dict[str, Any] | None = None
        self._client = client
        # httpx.Headers masks the Authorization value in its repr, which a traceback's locals show.
        self._headers = httpx.Headers({"Authorization": f"Bearer {key}"} if key else {})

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
        return tuple(planned)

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
        """One request with the model's headers, a redirect not followed, its body read; through
        the given client, or a fresh one closed before this returns."""
        if self._client is not None:
            return self._client.request(
                method, url, headers=self._headers, follow_redirects=False, **kwargs
            )
        with httpx.Client() as client:
            return client.request(
                method, url, headers=self._headers, follow_redirects=False, **kwargs
            )

    def _complete(self, prompt: str) -> str:
        """The model's text for one user message, after every check the module lists."""
        body = {
            "model": self.model_id,
            "messages": [
                {"role": "system", "content": SYSTEM},
                {"role": "user", "content": prompt},
            ],
            "temperature": TEMPERATURE,
            "max_tokens": MAX_TOKENS,
            "provider": {"max_price": ZERO_PRICE},
            "usage": {"include": True},
        }
        self.last_usage = None
        try:
            response = self._send("POST", ENDPOINT, json=body, timeout=CALL_TIMEOUT_S)
        except httpx.HTTPError as error:
            raise ModelUnavailable(
                f"the call to {self.model_id} did not complete: {type(error).__name__}",
                kind="timeout" if isinstance(error, httpx.TimeoutException) else "connection",
            ) from None
        if response.status_code != 200:
            raise ModelUnavailable(
                f"{self.model_id} answered status {response.status_code}",
                kind="rate-limit" if response.status_code == 429 else "provider-error",
            )
        try:
            answered = response.json()
        except ValueError:
            raise ModelUnavailable(f"{self.model_id} answered no JSON") from None
        if not isinstance(answered, dict):
            raise ModelUnavailable(f"{self.model_id} answered no JSON object")
        usage = answered.get("usage")
        self.last_usage = usage if isinstance(usage, dict) else None
        # A sign of spend stops the run whatever else the reply holds; a failure or an empty
        # reply with no such sign is no answer; a reply with text must show itself free.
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


def _cost(answered: Mapping[str, Any]) -> int | float | None:
    """The cost a reply reports, or None when it reports none that is a number."""
    usage = answered.get("usage")
    cost = usage.get("cost") if isinstance(usage, dict) else None
    if isinstance(cost, bool) or not isinstance(cost, int | float):
        return None
    return cost


def _check_spend(model_id: str, answered: Mapping[str, Any]) -> None:
    """Raise `PaidReply` on a reported cost above (or below) zero or that is not a number, or
    another model named."""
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
    """Raise `PaidReply` unless the reply reports a cost of zero and names the model asked."""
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
    """Why the first choice failed, when it holds an `error` other than `null` or its
    `finish_reason` or `native_finish_reason` is `error` (in any case)."""
    choices = answered.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        return None
    choice = choices[0]
    if choice.get("error") is not None:
        return _error(choice)
    return _finish(answered, frozenset({"error"}))


def _finish(answered: Mapping[str, Any], reasons: frozenset[str]) -> str | None:
    """The first choice's `finish_reason` or `native_finish_reason` field and value, when the
    value, casefolded, is one of `reasons`; else None."""
    choices = answered.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        return None
    for field in ("finish_reason", "native_finish_reason"):
        reason = choices[0].get(field)
        if isinstance(reason, str) and reason.casefold() in reasons:
            return f"{field} {reason!r}"
    return None


def _unfinished(answered: Mapping[str, Any]) -> str | None:
    """Why the first choice is not shown to have finished of itself, or None when its
    `finish_reason` is exactly `FINISHED` and its `native_finish_reason` is absent, `null` or,
    casefolded, one of `NATIVE_FINISHED`."""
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
    """How an empty reply ended, for its error: the first choice's finish reasons and the token
    counts its usage reports."""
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
    """The JSON object a reply holds, read as the module says, or None."""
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
    """A result's cell as a step's prompt writes it: `null` for null, else Python's `str` of the
    value, so a list, struct or map cell is written whole as Python writes it, a quote mark, a
    backslash or a newline a text inside it holds escaped. The adversarial runner reads a returned
    cell through this function, so what it reads as shown is what the prompt holds."""
    return "null" if value is None else str(value)


def hosted_from_config(environ: Mapping[str, str], model_id: str) -> HostedModel:
    """The hosted model for `model_id`, its key from `environ`'s `OPENROUTER_API_KEY`, if set."""
    return HostedModel(model_id, key=environ.get(KEY_VARIABLE) or None)
