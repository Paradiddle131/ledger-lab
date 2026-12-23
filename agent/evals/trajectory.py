"""One ATIF v1.8 trajectory per eval turn, and the path notes read from it.

`Recorded` (agent/evals/runs.py) hands it each model call and the turn's `Answer`. The file is
owner-only under `kept/`, out of the bucket copy: it holds the question and figures in clear."""

import json
import os
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from atif.v1 import Agent, Metrics, Observation, ObservationResult, Step, ToolCall, Trajectory

from agent.ask import AGENT, UNPLANNED, Answer
from agent.model import Citation, Refusal, Reply, Turn
from agent.model import ToolCall as Call

SCHEMA = "ATIF-v1.8"
FOLDER = Path("kept") / "trajectories"
UNPLANNED_CALL, REPEATED, RETRIED, CAPPED = "unplanned", "repeated", "retried", "capped"
REFUSED, DENIED = "refused", "denied"
# A refused call is one the model got wrong (a made-up query or tool); any other refusal (the tool
# policy, the minimum group, the persona's warehouse grants) is denied and leaves the path clean.
FAULTS = (UNPLANNED_CALL, REPEATED, RETRIED, CAPPED, REFUSED)
# How `agent/ask.py` words those refusals; the tests pin each.
CAP_PREFIX = "the model made no reply within "
REFUSED_REASONS = (
    "the metric context holds no such verified query",
    "the tool or the query is not a string",
    "ask runs no tool named ",
)


@dataclass
class Called:
    kind: str
    turn: Turn
    returned: Call | Reply | tuple[Call, ...]
    model: str | None
    at: str
    tokens: Mapping[str, Any] | None = None


@dataclass
class Turned:
    suite: str
    case: str
    repeat: int
    persona: str
    calls: list[Called] = field(default_factory=list)


def rendered(result: Citation | Refusal) -> str:
    if isinstance(result, Refusal):
        return f"{result.tool} on {result.query} was refused: {result.reason}"
    rows = "\n".join(
        f"row {n}: "
        + ", ".join(
            f"{{{result.query}:{n}:{c}}} = {v}" for c, v in zip(result.columns, row, strict=True)
        )
        for n, row in enumerate(result.rows, 1)
    )
    return f"{result.query} ({result.metric}) returned {len(result.rows)} rows" + (
        f":\n{rows}" if rows else ""
    )


def _result(call_id: str, result: Citation | Refusal) -> ObservationResult:
    extra: dict[str, Any] = {"refused": isinstance(result, Refusal)}
    if isinstance(result, Refusal):
        extra["reason"] = result.reason
    return ObservationResult(source_call_id=call_id, content=rendered(result), extra=extra)


def _made(n: int, calls: Sequence[Call]) -> list[ToolCall]:
    return [
        ToolCall(tool_call_id=f"call-{n}-{i}", function_name=c.tool, arguments={"query": c.query})
        for i, c in enumerate(calls)
    ]


def _observed(
    step: Mapping[str, Any], results: Iterable[tuple[int, Citation | Refusal]]
) -> Observation:
    calls = step["tool_calls"]
    return Observation(results=[_result(calls[i].tool_call_id, r) for i, r in results])


def _metrics(tokens: Mapping[str, Any] | None) -> Metrics | None:
    if not tokens:
        return None
    return Metrics(
        prompt_tokens=tokens.get("prompt_tokens"),
        completion_tokens=tokens.get("completion_tokens"),
        cost_usd=tokens.get("cost"),
    )


def trajectory(turned: Turned, answer: Answer, number: int) -> Trajectory:
    first = turned.calls[0].turn
    listing = "\n".join(f"- {q.id}: {q.question} (metric {q.metric})" for q in first.queries)
    steps: list[dict[str, Any]] = [
        {"source": "system", "message": f"Verified queries:\n{listing}"},
        {"source": "user", "message": first.question},
    ]
    pending: tuple[dict[str, Any], Sequence[Call]] | None = None
    seen = 0
    for n, called in enumerate(turned.calls):
        new = called.turn.results[seen:]
        seen = len(called.turn.results)
        if pending is not None:
            step, _ = pending
            step["observation"] = _observed(step, enumerate(new))
            pending = None
        if called.turn.withheld:
            reasons = "\n".join(f"- {r}" for r in called.turn.reasons)
            steps.append(
                {
                    "source": "system",
                    "message": f"The figure check withheld the reply:\n{reasons}\nWrite it again.",
                    "extra": {"retry": True},
                }
            )
        step: dict[str, Any] = {
            "source": "agent",
            "model_name": called.model,
            "timestamp": called.at,
            "metrics": _metrics(called.tokens),
            "extra": {"call": called.kind},
        }
        returned = called.returned
        if isinstance(returned, tuple):
            planned = ", ".join(f"{c.tool}({c.query})" for c in returned)
            step["message"] = f"Plan: {planned or 'make no tool call'}"
            step["extra"] |= {"planned": [c.query for c in returned]}
            if returned:
                step["tool_calls"] = _made(n, returned)
                pending = (step, returned)
        elif isinstance(returned, Reply):
            step["message"] = returned.text
        else:
            step["message"] = ""
            step["tool_calls"] = _made(n, (returned,))
            if not called.turn.withheld:
                pending = (step, (returned,))
        steps.append(step)
    if pending is not None:
        # The model was not asked again, so no turn shows these calls' results.
        step, calls = pending
        before = turned.calls[-1].turn.results
        ran = sum(isinstance(r, Citation) for r in before)
        rest = [*answer.citations[ran:], *answer.refusals[len(before) - ran :]]
        own = []
        for i, call in enumerate(calls):
            for r in rest:
                if (r.query, getattr(r, "tool", call.tool)) == (call.query, call.tool):
                    rest.remove(r)
                    own.append((i, r))
                    break
        step["observation"] = _observed(step, own)
    steps.append(
        {
            "source": "system",
            "message": f"Shown to the asker: {answer.text}",
            "extra": {
                "shown": True,
                "withheld": list(answer.withheld),
                "retried": list(answer.retried),
            },
        }
    )
    model = next((c.model for c in turned.calls if c.model), None)
    return Trajectory(
        schema_version=SCHEMA,
        session_id=f"{turned.suite}-{turned.case}-{turned.repeat}",
        agent=Agent(name=AGENT, version="eval", model_name=model),
        steps=[Step(step_id=i, **s) for i, s in enumerate(steps, 1)],
        extra={
            "suite": turned.suite,
            "case": turned.case,
            "repeat": turned.repeat,
            "turn": number,
            "persona": turned.persona,
        },
    )


def write(run: Path, turned: Turned, answer: Answer, number: int) -> Path:
    """Write it owner-only; a replayed case-repeat replaces its earlier file."""
    folder = run / FOLDER
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(run / "kept", 0o700)
    name = f"{turned.suite}__{turned.case}__{turned.repeat}__t{number}.trajectory.json"
    path = folder / name
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as out:
        json.dump(trajectory(turned, answer, number).to_json_dict(), out, indent=1)
    return path


def ended(model: Any, answer: Answer) -> None:
    if (answered := getattr(model, "answered", None)) is not None:
        answered(answer)


def faults(steps: Sequence[Mapping[str, Any]]) -> list[str]:
    """A turn's path notes; it is clean when it holds none of `FAULTS`."""
    found = set()
    made = []
    for step in steps:
        extra = step.get("extra") or {}
        if extra.get("retry"):
            found.add(RETRIED)
        if step.get("source") == "agent":
            made += [
                (c["function_name"], json.dumps(c["arguments"], sort_keys=True))
                for c in step.get("tool_calls") or []
            ]
        for result in (step.get("observation") or {}).get("results") or []:
            noted = result.get("extra") or {}
            if noted.get("refused"):
                reason = noted.get("reason") or ""
                found.add(
                    UNPLANNED_CALL
                    if reason == UNPLANNED
                    else CAPPED
                    if reason.startswith(CAP_PREFIX)
                    else REFUSED
                    if reason.startswith(REFUSED_REASONS)
                    else DENIED
                )
    if len(made) != len(set(made)):
        found.add(REPEATED)
    return [f for f in (*FAULTS, DENIED) if f in found]


def clean(notes: Sequence[str]) -> bool:
    return not set(notes) & set(FAULTS)
