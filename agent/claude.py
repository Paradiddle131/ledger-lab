"""A Claude model on `agent/hosted.py`'s prompts, paid from the owner's credits under the
Console's spend limit. Its key and base URL are its own: Claude Code reads `ANTHROPIC_*`."""

from collections.abc import Mapping, Sequence
from typing import Any

import anthropic

from agent.hosted import CALL_TIMEOUT_S, MAX_TOKENS, SYSTEM, HostedModel, ModelUnavailable
from agent.model import MODEL_VARIABLE, ModelNotConfigured

KEY_VARIABLE = "LEDGER_LAB_ANTHROPIC_KEY"
API_BASE = "https://api.anthropic.com"
EFFORT = "low"
SETTINGS = {"max_tokens": MAX_TOKENS, "effort": EFFORT, "thinking": "adaptive"}
# Dollars per million tokens in and out under 100K, from platform.claude.com pricing.
PRICES = {"claude-haiku-5-5": (0.10, 0.50)}
# Spent credits answer 400 with these words.
SPENT_WORDS = ("credit balance", "spend limit", "usage limit")


class ClaudeModel(HostedModel):
    def __init__(self, model_id: str, client: Any) -> None:
        self.model_id = model_id
        self.last_usage: dict[str, Any] | None = None
        self.last_served: str | None = None
        self._claude = client

    @property
    def settings(self) -> dict[str, Any]:
        return dict(SETTINGS)

    def free_requests_left(self) -> int | None:
        return None

    def _complete(self, prompt: str, system: str = SYSTEM) -> str:
        self.last_usage = None
        try:
            answered = self._claude.messages.create(
                model=self.model_id,
                max_tokens=MAX_TOKENS,
                system=system,
                messages=[{"role": "user", "content": prompt}],
                thinking={"type": "adaptive"},
                output_config={"effort": EFFORT},
            )
        except anthropic.APITimeoutError:
            raise ModelUnavailable(
                f"the call to {self.model_id} timed out", kind="timeout"
            ) from None
        except anthropic.APIConnectionError:
            raise ModelUnavailable(
                f"the call to {self.model_id} did not complete", kind="connection"
            ) from None
        except anthropic.APIStatusError as error:
            raise ModelUnavailable(
                f"{self.model_id} answered status {error.status_code}", kind=_kind(error)
            ) from None
        self.last_usage = _usage(self.model_id, answered.usage)
        self.last_served = answered.model
        if answered.stop_reason == "refusal":
            raise ModelUnavailable(f"{self.model_id} declined the request", kind="refusal")
        if answered.stop_reason == "max_tokens":
            raise ModelUnavailable(f"{self.model_id}'s answer was cut off at the token limit")
        text = "".join(block.text for block in answered.content if block.type == "text")
        if not text.strip():
            raise ModelUnavailable(f"{self.model_id} answered no text ({answered.stop_reason})")
        return text


def _kind(error: anthropic.APIStatusError) -> str:
    if error.status_code == 429 or (
        error.status_code == 400 and any(w in str(error.message).lower() for w in SPENT_WORDS)
    ):
        return "rate-limit"
    return "unavailable" if error.status_code == 404 else "provider-error"


def dollars(model_id: str, tokens: Sequence[int]) -> float:
    """The price of tokens read and written."""
    return sum(n * price for n, price in zip(tokens, PRICES[model_id], strict=True)) / 1_000_000


def _usage(model_id: str, usage: Any) -> dict[str, Any]:
    read = sum(
        getattr(usage, f, None) or 0
        for f in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")
    )
    wrote = usage.output_tokens
    cost = dollars(model_id, (read, wrote)) if model_id in PRICES else None
    return {"prompt_tokens": read, "completion_tokens": wrote, "cost": cost}


def describe(model_id: str, client: Any) -> dict[str, Any]:
    found: dict[str, Any] = {
        "provider": "anthropic",
        "endpoint": API_BASE,
        "client": f"anthropic {anthropic.__version__}",
        "settings": dict(SETTINGS),
        "price_per_million": dict(zip(("input", "output"), PRICES[model_id], strict=True))
        if model_id in PRICES
        else None,
    }
    try:
        entry = client.models.retrieve(model_id)
    except anthropic.APIError as error:
        return found | {"listed": None, "listed_error": type(error).__name__}
    return found | {
        "listed": {
            "display_name": entry.display_name,
            "created_at": entry.created_at.isoformat(),
            "max_input_tokens": getattr(entry, "max_input_tokens", None),
            "max_tokens": getattr(entry, "max_tokens", None),
        }
    }


def client_from_config(environ: Mapping[str, str]) -> anthropic.Anthropic:
    key = environ.get(KEY_VARIABLE, "").strip()
    if not key:
        raise ModelNotConfigured(
            f"{MODEL_VARIABLE} names a Claude model but {KEY_VARIABLE} is unset"
        )
    return anthropic.Anthropic(
        api_key=key, base_url=API_BASE, timeout=CALL_TIMEOUT_S, max_retries=2
    )


def claude_from_config(environ: Mapping[str, str], model_id: str) -> ClaudeModel:
    return ClaudeModel(model_id, client_from_config(environ))
