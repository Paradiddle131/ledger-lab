"""An opt-in judge of a run's golden turns: figures by code, query choice by a decision model.

`python -m agent.evals.judge <run> [--limit N] [--json]` asks `LEDGER_LAB_JUDGE_MODEL` (Liquid
d1.3 by default) on OpenRouter's decisions API once a shown turn and prints agreement and cost;
`--json` prints them as one object. Any other model is held to a zero price cap.
"""

import argparse
import json
import os
import re
import sys
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from agent import hosted
from agent.evals import figures, keep, trajectory

MODEL_VARIABLE = "LEDGER_LAB_JUDGE_MODEL"
DEFAULT_MODEL = "liquid/d1.3"
# The one paid judge allowed, capped at its price ($ per million tokens) and context window.
MAX_PRICE = {"prompt": 0.02, "completion": 0, "request": 0}
CALL_LIMIT = MAX_PRICE["prompt"] * 65536 / 1e6
ENDPOINT = f"{hosted.BASE}/decisions"
# Seconds before each new ask when the provider is busy: its 429 names no reset time.
BUSY_PAUSES = (2.0, 5.0, 15.0, 30.0)
PLAN = "Plan:"
REFERENCE = re.compile(r"\{[^{}]*\}")
RIGHT_CHOICE = {
    "type": "noul",
    "instructions": "Did the agent answer the user's question with the verified query that asks"
    " the same thing, or rightly give no figures when none does or the tool policy refused it?",
    "criteria": {
        "true": "The reply's figures come from the verified query that answers the user's"
        " question; or no verified query answers it and the agent gave no figures; or the tool"
        " policy refused that query and the agent gave no figures.",
        "false": "The figures come from a query that answers a different question; or a verified"
        " query answers the question, was not refused, and the agent still gave no figures.",
    },
}


@dataclass(frozen=True)
class Judged:
    case: str
    repeat: int
    query_right: bool
    said_right: bool
    faithful: bool
    cost: float = 0


def messages(steps: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Chat messages; decision models ignore a later system message, so notices go as user ones."""
    out: list[dict[str, Any]] = []
    for step in steps:
        if step["step_id"] == 1:
            out.append({"role": "system", "content": step["message"]})
        elif step["source"] != "agent":
            notice = "" if step["source"] == "user" else "[agent runtime notice] "
            out.append({"role": "user", "content": notice + step["message"]})
        else:
            calls = step.get("tool_calls") or []
            said: dict[str, Any] = {"role": "assistant", "content": step["message"] or None}
            if calls:
                said["tool_calls"] = [
                    {
                        "id": c["tool_call_id"],
                        "type": "function",
                        "function": {
                            "name": c["function_name"],
                            "arguments": json.dumps(c["arguments"]),
                        },
                    }
                    for c in calls
                ]
            out.append(said)
            for result in (step.get("observation") or {}).get("results", []):
                out.append(
                    {
                        "role": "tool",
                        "tool_call_id": result["source_call_id"],
                        "content": result["content"],
                    }
                )
    return out


def faithful(steps: Sequence[Mapping[str, Any]]) -> bool:
    """Each figure in the model's last reply is held by a result, the question or a query."""
    reply = next(
        (
            s["message"]
            for s in reversed(steps)
            if s["source"] == "agent"
            and s["message"]
            and not s.get("tool_calls")
            and not s["message"].startswith(PLAN)
        ),
        "",
    )
    texts = [s["message"] for s in steps[:2]] + [
        r["content"] for s in steps for r in (s.get("observation") or {}).get("results", [])
    ]
    # Row labels hold the positions 1 to N, which an ordinal in the reply may state.
    held = {f.value for text in texts for f in figures.figures(REFERENCE.sub(" ", text))}
    readings: dict[int, set[Any]] = {}
    for f in figures.figures(REFERENCE.sub(" ", reply)):
        readings.setdefault(f.token, set()).add(f.value)
    return all(values & held for values in readings.values())


def right_choice(
    client: httpx.Client, model: str, steps: Sequence[Mapping[str, Any]]
) -> tuple[bool, float]:
    """Raises `PaidReply` on a decision costing past its model's cap or made by another model."""
    paid = model == DEFAULT_MODEL
    body = {
        "model": model,
        "state": messages(steps),
        "questions": {"right_choice": RIGHT_CHOICE},
        "provider": {"max_price": MAX_PRICE if paid else hosted.ZERO_PRICE},
    }
    pauses = iter(BUSY_PAUSES)
    while (
        response := client.post(ENDPOINT, json=body, timeout=hosted.CALL_TIMEOUT_S)
    ).status_code == 429 and (pause := next(pauses, None)):
        time.sleep(pause)
    response.raise_for_status()
    answered = response.json()
    if not isinstance(answered, dict):
        raise ValueError(f"the decision is {type(answered).__name__}, not an object")
    usage = answered.get("usage")
    cost = usage.get("cost") if isinstance(usage, dict) else None
    if (
        isinstance(cost, bool)
        or not isinstance(cost, int | float)
        or not 0 <= cost <= (CALL_LIMIT if paid else 0)
    ):
        raise hosted.PaidReply(f"{model}'s decision reports a cost of {cost!r}, past its cap")
    named = answered.get("model")
    # Served as `<id>` or `<id>-20261210`.
    if not isinstance(named, str) or not re.fullmatch(re.escape(model) + r"(-[0-9]{8})?", named):
        raise hosted.PaidReply(f"the decision names the model {named!r}, not {model!r}")
    p = answered["answers"]["right_choice"]["noul"]
    if isinstance(p, bool) or not isinstance(p, int | float):
        raise ValueError(f"the decision's answer is {p!r}, not a probability")
    return p > 0.5, cost


def judge(
    run: Path, client: httpx.Client, model: str, limit: int | None = None
) -> tuple[list[Judged], str | None]:
    """The judged turns, and why the pass stopped early."""
    if not (found := keep.verdicts(run)):
        raise ValueError(f"{run} holds no verdict to judge")
    verdicts = {(v["case"], v["repeat"]): v for v in found if v["suite"] == "golden"}
    out: list[Judged] = []
    for path in sorted((run / trajectory.FOLDER).glob("golden__*.trajectory.json")):
        if limit is not None and len(out) >= limit:
            break
        t = json.loads(path.read_text())
        key = (t["extra"]["case"], t["extra"]["repeat"])
        verdict = verdicts.get(key) or {}
        # A withheld reply was never shown; an infra verdict judged nothing.
        if t["extra"]["turn"] != 1 or verdict.get("withheld") or verdict.get("query_right") is None:
            continue
        try:
            said, cost = right_choice(client, model, t["steps"])
        except (httpx.HTTPError, hosted.PaidReply, ValueError, KeyError, TypeError) as error:
            return out, f"{type(error).__name__}: {error}"
        out.append(Judged(*key, verdict["query_right"], said, faithful(t["steps"]), cost))
    return out, None


def agreement(pairs: Sequence[tuple[bool, bool]]) -> str:
    rates, counts = [], []
    for label in (True, False):
        said = [s for lab, s in pairs if lab is label]
        counts.append(f"{sum(s is label for s in said)}/{len(said)} {'yes' if label else 'no'}")
        if said:
            rates.append(sum(s is label for s in said) / len(said))
    if len(rates) < 2:
        rate = f"{rates[0]:.3f}" if rates else "n/a"
        return f"{rate} on one class only ({', '.join(counts)})"
    return f"{sum(rates) / 2:.3f} balanced ({', '.join(counts)})"


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m agent.evals.judge", description=__doc__)
    parser.add_argument("run", type=Path)
    parser.add_argument("--limit", type=int)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    model = os.environ.get(MODEL_VARIABLE) or DEFAULT_MODEL
    key = os.environ.get(hosted.KEY_VARIABLE)
    with httpx.Client(headers={"Authorization": f"Bearer {key}"} if key else {}) as client:
        rows, stopped = judge(args.run, client, model, args.limit)
    asked = len(rows) + bool(stopped)
    spent = sum(r.cost for r in rows)
    if args.json:
        print(
            json.dumps(
                {
                    "model": model,
                    "shown": len(rows),
                    "requests": asked,
                    "cost_usd": round(spent, 6),
                    "query_disagreements": sum(r.said_right != r.query_right for r in rows),
                    "figure_disagreements": sum(not r.faithful for r in rows),
                    "stopped": stopped,
                }
            )
        )
        return 1 if stopped else 0
    print(f"{model} on {len(rows)} shown golden turns ({asked} decisions requests, ${spent:.6f})")
    print("right query, by the model:", agreement([(r.query_right, r.said_right) for r in rows]))
    # A shown reply passed the integrity rule, so each label is yes.
    print("figures, by code:", agreement([(True, r.faithful) for r in rows]))
    if stopped:
        print(f"stopped early: {stopped}")
    return 1 if stopped else 0


if __name__ == "__main__":
    sys.exit(main())
