"""Count what the checker (`workflow/checker.py`) says of right and faulty plans.

`python -m workflow.checker_cases <warehouse> --out eval-runs/checker.jsonl --max-cost <dollars>`
runs on a build of the landed files. It exits 1 under 22 in 24 mistakes caught or over 5 in 24
right plans objected to, and 2 when a plan went unscored."""

import argparse
import asyncio
import json
import os
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any

import yaml
from google.adk.models.base_llm import BaseLlm

from agent import ask as own
from agent import claude
from agent.evals.score import personas_over
from agent.limits import load_limits
from agent.model import Citation, VerifiedQuery
from workflow import checker
from workflow.desk import RULES, model_from_config
from workflow.desk_jobs import PERSONA, lists
from workflow.erp.fleet import SEED
from workflow.repair_plan import Plan, Recall, proposal

CASES = Path(__file__).with_suffix(".yaml")
AT_ONCE = 6
ANSWER = "The plan is ready to sign."
Query = Callable[[str], Sequence[tuple[Any, ...]]]


@dataclass(frozen=True)
class Case:
    id: str
    text: str
    asked: Sequence[tuple[str, str]]
    plan: Plan
    mistake: str | None = None


def action(step: str) -> dict[str, Any]:
    kind, car, rest = step.split(" ", 2)
    if kind == "recall":
        return {"action": "dealer_recall", "car": car, "recall_id": rest}
    if kind == "tell":
        return {"action": "message", "car": car, "text": rest}
    first, part = rest.split(" ", 1)
    if kind == "order":
        return {"action": "order_part", "car": car, "part": part, "quantity": int(first)}
    work = {"work": "Find and repair the fault", "part": None}
    if part != "none":
        work = {"work": f"Fit a {part}", "part": part}
    return {"action": "workshop", "car": car, "date": first, **work}


def cases(told: Mapping[str, Any], group: str) -> list[Case]:
    """Each right plan of `group`, followed by its faulty twin."""
    found = []
    for c in told[group]:
        asked = c.get("asked", [])
        for steps, replies, mistake in (
            (c["right"], asked, None),
            (c.get("wrong", c["right"]), c.get("wrong_asked", asked), c["mistake"]),
        ):
            plan = Plan.model_validate({"answer": ANSWER, "actions": [action(s) for s in steps]})
            found.append(Case(c["id"], c["text"], [(q, a) for q, a in replies], plan, mistake))
    return found


async def judged(
    case: Case,
    today: date,
    read: tuple[checker.Rows, checker.Rows, Sequence[Any], Sequence[Any]],
    model: BaseLlm,
) -> dict[str, Any]:
    """The checker's objections to one plan and what they cost, or what broke."""
    cars, parts, texts, covering = read
    booked = {a.recall_id for a in case.plan.actions if a.action == "dealer_recall"}
    recalls = [Recall(recall_id=r[0], defect=r[1], remedy=r[2]) for r in texts if r[0] in booked]
    plan = proposal(case.plan, {}, case.text, case.asked, today, recalls)
    shown = checker.evidence(plan, cars, parts, covering)
    usage, row = [0, 0], {"case": case.id, "mistake": case.mistake}
    try:
        row["objections"] = await checker.objections(model, RULES, plan, shown, usage)
    except Exception as error:
        row["broke"] = f"{type(error).__name__}: {error}"[:200]
    prices = claude.PRICES[model.model]
    return row | {"cost": sum(n * p for n, p in zip(usage, prices, strict=True)) / 1_000_000}


def tally(rows: Sequence[Mapping[str, Any]]) -> tuple[str, int]:
    """What to print of a pass, and its exit code."""
    scored = [r for r in rows if "broke" not in r]
    faulty = [bool(r["objections"]) for r in scored if r["mistake"]]
    right = [bool(r["objections"]) for r in scored if not r["mistake"]]
    text = (
        f"caught {sum(faulty)} of {len(faulty)} mistakes,"
        f" objected to {sum(right)} of {len(right)} right plans,"
        f" {len(rows) - len(scored)} broke, ${sum(r['cost'] for r in rows):.4f}"
    )
    if len(scored) < len(rows) or not faulty or not right:
        return text, 2
    good = sum(faulty) * 12 >= len(faulty) * 11 and sum(right) * 24 <= len(right) * 5
    return text, 0 if good else 1


async def play(
    asked: Sequence[Case], told: Mapping[str, Any], query: Query, model: BaseLlm, most: float
) -> list[dict[str, Any]]:
    """Each case's row, in order; no batch starts once `most` dollars are spent."""
    cars, parts = lists(yaml.safe_load(SEED.read_text(encoding="utf-8")))
    texts = query("select recall_id, defect, remedy from vehicle_recalls")
    read = cars, parts, texts, query(checker.recalls_query(cars))
    rows: list[dict[str, Any]] = []
    for start in range(0, len(asked), AT_ONCE):
        if sum(r["cost"] for r in rows) >= most:
            break
        batch = asked[start : start + AT_ONCE]
        rows += await asyncio.gather(*(judged(case, told["today"], read, model) for case in batch))
    return rows


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m workflow.checker_cases")
    parser.add_argument("warehouse", type=Path)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--max-cost", type=float, required=True, help="start no batch past it")
    parser.add_argument("--group", choices=("tuned", "held_out"), default="held_out")
    parser.add_argument("--repeats", type=int, default=3)
    given = parser.parse_args(argv)
    told = yaml.safe_load(CASES.read_text(encoding="utf-8"))
    asked = cases(told, given.group) * given.repeats
    with personas_over(given.warehouse) as as_persona:

        def query(sql: str) -> Sequence[tuple[Any, ...]]:
            asked = VerifiedQuery("case", "", "", 0, sql)
            found, *_ = own.run_as(as_persona(PERSONA), asked, PERSONA, load_limits(), 0, {})
            if not isinstance(found, Citation):
                raise PermissionError(found.reason)
            return found.rows

        rows = asyncio.run(play(asked, told, query, model_from_config(os.environ), given.max_cost))
    given.out.parent.mkdir(parents=True, exist_ok=True)
    given.out.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    for row in rows:
        if "broke" in row or bool(row["objections"]) != bool(row["mistake"]):
            print(row["case"], row["mistake"] or "right", row.get("broke") or row["objections"])
    text, code = tally(rows)
    print(text)
    return code if len(rows) == len(asked) else 2


if __name__ == "__main__":
    sys.exit(main())
