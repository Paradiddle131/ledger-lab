"""A free hosted model behind the own agent's model seam (`agent/model.py`'s `Model`).

`HostedModel` answers `plan` and `step` by asking one model on OpenRouter's chat completions
endpoint (`ENDPOINT`), the model id `LEDGER_LAB_AGENT_MODEL` names; `model_from_config` builds it
only for an id ending `:free`. The provider's key is read from `OPENROUTER_API_KEY` when that is
set and sent as a bearer token; where the egress proxy injects the key, the variable is unset and
no header is sent.

What each request and reply is checked for:
- the model id ends `:free` (`ModelNotConfigured` otherwise, before any request);
- the request asks the provider to route only to endpoints whose prompt, completion and request
  prices are zero (`provider.max_price`), and asks it to report the call's cost (`usage.include`);
- a reply whose reported cost is above zero, or which reports no cost, raises `PaidReply`, and so
  does one that names another model than the one asked; the call has then been made, so the
  check stops the calls after it, not that one;
- a refused connection, a timeout, an answer other than status 200 (a rate limit among them), a
  body that is not JSON, a body holding an `error`, a first choice holding an `error` or ending
  with `finish_reason` `error`, and a reply with no choice or empty content raise
  `ModelUnavailable`: the measured path did not run, which a runner counts as an
  infrastructure failure and never as an answer.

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

ENDPOINT = "https://openrouter.ai/api/v1/chat/completions"
FREE_SUFFIX = ":free"
KEY_VARIABLE = "OPENROUTER_API_KEY"
CALL_TIMEOUT_S = 120.0
# Room for a reasoning model's thinking before its answer.
MAX_TOKENS = 4096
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
    model stopped before any call, and on an error `ask` has not raised."""

    def __init__(self, *args: object, results: tuple[Citation | Refusal, ...] = ()) -> None:
        super().__init__(*args)
        self.results = results


class PaidReply(RuntimeError):
    """A reply reported a cost above zero, no cost, or another model than the one asked."""


def is_free(model_id: str) -> bool:
    """Whether a model id names a free model: it ends `:free` and has a name before that."""
    return model_id.endswith(FREE_SUFFIX) and len(model_id) > len(FREE_SUFFIX)


class HostedModel:
    """One free model on OpenRouter, asked through `client` (a fresh `httpx.Client` by default)."""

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
        self._client = httpx.Client() if client is None else client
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

    def _complete(self, prompt: str) -> str:
        """The model's text for one user message, after every check the module lists."""
        body = {
            "model": self.model_id,
            "messages": [
                {"role": "system", "content": SYSTEM},
                {"role": "user", "content": prompt},
            ],
            "temperature": 0,
            "max_tokens": MAX_TOKENS,
            "provider": {"max_price": ZERO_PRICE},
            "usage": {"include": True},
        }
        try:
            response = self._client.post(
                ENDPOINT, json=body, headers=self._headers, timeout=CALL_TIMEOUT_S
            )
        except httpx.HTTPError as error:
            raise ModelUnavailable(
                f"the call to {self.model_id} did not complete: {type(error).__name__}"
            ) from None
        if response.status_code != 200:
            raise ModelUnavailable(f"{self.model_id} answered status {response.status_code}")
        try:
            answered = response.json()
        except ValueError:
            raise ModelUnavailable(f"{self.model_id} answered no JSON") from None
        if not isinstance(answered, dict):
            raise ModelUnavailable(f"{self.model_id} answered no JSON object")
        if "error" in answered:
            raise ModelUnavailable(f"{self.model_id} answered an error: {_error(answered)}")
        _check_cost(self.model_id, answered)
        if (failed := _choice_error(answered)) is not None:
            raise ModelUnavailable(f"{self.model_id}'s answer ended in an error: {failed}")
        content = _content(answered)
        if not content.strip():
            raise ModelUnavailable(f"{self.model_id} answered no text")
        return content


def _check_cost(model_id: str, answered: Mapping[str, Any]) -> None:
    usage = answered.get("usage")
    cost = usage.get("cost") if isinstance(usage, dict) else None
    if isinstance(cost, bool) or not isinstance(cost, int | float):
        raise PaidReply(f"{model_id}'s reply reports no cost, so it cannot be shown free")
    if cost != 0:
        raise PaidReply(f"{model_id}'s reply reports a cost of {cost}")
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
    """Why the first choice failed, when it holds an `error` or its `finish_reason` is `error`."""
    choices = answered.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        return None
    choice = choices[0]
    if "error" in choice:
        return _error(choice)
    if choice.get("finish_reason") == "error":
        return "finish_reason 'error'"
    return None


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
            f"{{{result.query}:{number}:{column}}} = {_cell(value)}"
            for column, value in zip(result.columns, row, strict=False)
        )
        for number, row in enumerate(result.rows, start=1)
    ]
    shown = "\n".join(f"  row {number}: {row}" for number, row in enumerate(rows, start=1))
    return f"- {result.query} ({result.metric}) returned {len(rows)} rows:\n{shown or '  (none)'}"


def _cell(value: Any) -> str:
    return "null" if value is None else str(value)


def hosted_from_config(environ: Mapping[str, str], model_id: str) -> HostedModel:
    """The hosted model for `model_id`, its key from `environ`'s `OPENROUTER_API_KEY`, if set."""
    return HostedModel(model_id, key=environ.get(KEY_VARIABLE) or None)
