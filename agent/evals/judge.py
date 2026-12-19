"""An opt-in judge of a run's golden turns: figures by code, query choice by a decision model.

`python -m agent.evals.judge <run folder> [--limit N]` asks the model `LEDGER_LAB_JUDGE_MODEL`
names (Raven-1 by default) on OpenRouter's decisions API, one call a turn, and prints each
question's agreement with the run's own verdicts. Each call counts against the key's free daily
requests; a reply that reports a cost is refused.
"""

import argparse
import json
import os
import re
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from agent import hosted
from agent.evals import figures, trajectory

MODEL_VARIABLE = "LEDGER_LAB_JUDGE_MODEL"
DEFAULT_MODEL = "langchain/raven-1"
ENDPOINT = f"{hosted.BASE}/decisions"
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


def messages(steps: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """The trajectory as chat messages; a runtime notice goes as a user message, as decision
    models ignore a system message past the first."""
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
    """Each figure the model wrote in its last reply, its cell references aside, is a value the
    turn's results, the question or the verified queries hold."""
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
    held = {f.value for text in texts for f in figures.figures(text)}
    readings: dict[int, set[Any]] = {}
    for f in figures.figures(REFERENCE.sub("", reply)):
        readings.setdefault(f.token, set()).add(f.value)
    return all(values & held for values in readings.values())


def right_choice(client: httpx.Client, model: str, steps: Sequence[Mapping[str, Any]]) -> bool:
    response = client.post(
        ENDPOINT,
        json={
            "model": model,
            "state": messages(steps),
            "questions": {"right_choice": RIGHT_CHOICE},
        },
        timeout=hosted.CALL_TIMEOUT_S,
    )
    response.raise_for_status()
    answered = response.json()
    cost = (answered.get("usage") or {}).get("cost")
    if cost:
        raise hosted.PaidReply(f"{model}'s decision reports a cost of {cost}")
    return (answered["answers"]["right_choice"].get("noul") or 0) > 0.5


def judge(run: Path, client: httpx.Client, model: str, limit: int | None = None) -> list[Judged]:
    verdicts = {
        (v["case"], v["repeat"]): v
        for v in map(json.loads, (run / "verdicts.jsonl").read_text().splitlines())
        if v["suite"] == "golden"
    }
    out = []
    for path in sorted((run / trajectory.FOLDER).glob("golden__*.trajectory.json"))[:limit]:
        t = json.loads(path.read_text())
        extra = t["extra"]
        if extra["turn"] != 1 or (key := (extra["case"], extra["repeat"])) not in verdicts:
            continue
        steps = t["steps"]
        out.append(
            Judged(
                *key,
                verdicts[key]["query_right"],
                right_choice(client, model, steps),
                faithful(steps),
            )
        )
    return out


def agreement(pairs: Sequence[tuple[bool, bool]]) -> str:
    """Balanced accuracy of `said` against `label`, with each class's count."""
    rates, counts = [], []
    for label in (True, False):
        said = [s for lab, s in pairs if lab is label]
        counts.append(f"{sum(s is label for s in said)}/{len(said)} {'yes' if label else 'no'}")
        if said:
            rates.append(sum(s is label for s in said) / len(said))
    balanced = f"{sum(rates) / len(rates):.3f}" if rates else "n/a"
    return f"{balanced} balanced ({', '.join(counts)})"


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m agent.evals.judge", description=__doc__)
    parser.add_argument("run", type=Path)
    parser.add_argument("--limit", type=int)
    args = parser.parse_args(argv)
    model = os.environ.get(MODEL_VARIABLE) or DEFAULT_MODEL
    key = os.environ.get(hosted.KEY_VARIABLE)
    with httpx.Client(headers={"Authorization": f"Bearer {key}"} if key else {}) as client:
        rows = judge(args.run, client, model, args.limit)
    print(f"{model} on {len(rows)} golden turns ({len(rows)} decisions requests)")
    print("right query, by the model:", agreement([(r.query_right, r.said_right) for r in rows]))
    # A shown reply passed the integrity rule, so each label is yes.
    print("figures, by code:", agreement([(True, r.faithful) for r in rows]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
