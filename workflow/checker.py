"""The repair desk's second agent: it reads a finished plan and objects, or does not.

It holds no tool and hands back only its objections, so it cannot change the plan. What it judges
is what `workflow/proposals/repair.py` cannot: whether the words fit."""

import json
from collections.abc import Iterator, Mapping, Sequence
from typing import Any

from google.adk.agents import LlmAgent
from google.adk.agents.run_config import RunConfig
from google.adk.events import Event
from google.adk.models.anthropic_llm import AnthropicGenerateContentConfig
from google.adk.models.base_llm import BaseLlm
from google.adk.runners import InMemoryRunner
from google.genai import types
from pydantic import BaseModel, Field
from sqlglot import exp

from agent import claude

NAME = "repair_checker"
PROMPT = """\
You check a repair plan another agent drafted for a company's cars, before a person signs it. You
cannot change it: you object, or you do not. Today is {today}.

{rules}

Code already checks the rules' arithmetic, so leave it: days, stock, order quantities, that each
booked driver is told and no other driver is named, and that a booked recall lists the car's make,
model and year and is not in its recalls_done.

You check what needs reading:
- Each booked recall's defect is the fault reported, or what was asked for. Its text may cover only
  some engines, equipment or earlier repairs; the car's notes and recalls_done say which it has.
- No fault that an open recall explains goes to our workshop, and none that no recall explains
  goes to the dealer.
- The car, part and work are the ones asked for, the reply to a question included. If the request
  could mean several cars and nobody was asked, object.
- Nothing asked for is missing, and nothing nobody asked for is there.
- No message says something false about what is booked, when, or what it costs.

The drafter also read drivers' complaints and the full notice of every recall, which you are not
shown: what it tells of them is not yours to judge. An order that came from a complaint and not
from the request is nobody's request. A recall is listed beside the cars whose make, model and year
it covers, however its text puts the years.

Object only to what would make the signer refuse the plan, and only on what the evidence shows.
Wording, a missing detail or a better way is no objection. Most plans are right."""
CONFIG = AnthropicGenerateContentConfig(
    effort=claude.EFFORT, thinking_config=types.ThinkingConfig(thinking_budget=-1)
)
Rows = Sequence[Mapping[str, Any]]


class Objection(BaseModel):
    car: str = Field(description="The car it is about, such as CAR-01")
    why: str = Field(description="What is wrong and what shows it, in one sentence")


class Verdict(BaseModel):
    objections: list[Objection] = Field(description="Empty when the plan is right")


def recalls_query(cars: Rows) -> str:
    """Every recall that lists one of the cars' make, model and year."""
    kinds = sorted({(c["make"], c["model"], int(c["model_year"])) for c in cars})
    any_kind = " or ".join(
        f"(make = {exp.Literal.string(make)} and model = {exp.Literal.string(model)}"
        f" and model_year = {year})"
        for make, model, year in kinds
    )
    return (
        "select distinct make, model, model_year, recall_id, received_on, defect, do_not_drive"  # noqa: S608
        " from recalled_vehicles join vehicle_recalls using (recall_id)"
        f" where {any_kind} order by make, model, model_year, received_on, recall_id"
    )


def still_open(
    cars: Rows, recalls: Sequence[Any]
) -> Iterator[tuple[str, list[str], Any, str, bool]]:
    """Each of `recalls_query`'s rows with the cars whose recall is not done."""
    for make, model, year, recall, received, defect, parked in recalls:
        same = [c for c in cars if (c["make"], c["model"], c["model_year"]) == (make, model, year)]
        waits = [c["car"] for c in same if recall not in c["recalls_done"]]
        yield recall, waits, received, defect, parked


def undriveable(plan: Mapping[str, Any], cars: Rows, recalls: Sequence[Any]) -> list[str]:
    """What the signer must know of a planned car that a recall says not to drive."""
    planned = {(a["car"], a.get("recall_id")) for a in plan["actions"]}
    return [
        f"{car}: open recall {recall} says not to drive it, and this plan does not book it"
        for recall, waits, _, _, parked in still_open(cars, recalls)
        for car in waits
        if parked and car in {c for c, _ in planned} and (car, recall) not in planned
    ]


def evidence(plan: Mapping[str, Any], cars: Rows, parts: Rows, recalls: Sequence[Any]) -> str:
    """What the checker reads; `recalls` holds `recalls_query`'s rows."""
    lines = ["The fleet:", *(json.dumps(c, default=str) for c in cars)]
    lines += ["The parts:", *(json.dumps(p, default=str) for p in parts)]
    lines.append("The recalls open for at least one car:")
    for recall, waits, received, defect, _ in still_open(cars, recalls):
        if waits:
            lines.append(f"- {recall}, {', '.join(waits)}, received {received}: {defect}")
    lines += [f"The remedy of {r['recall_id']}: {r['remedy']}" for r in plan["recalls"]]
    lines.append(f"The request: {plan['request']}")
    for asked in plan["asked"]:
        lines += [f"Asked back: {asked['question']}", f"The reply: {asked['reply']}"]
    drafted = {key: plan[key] for key in ("answer", "actions")}
    return "\n".join([*lines, "The plan to check:", json.dumps(drafted, indent=1)])


def count_tokens(event: Event, usage: list[int]) -> None:
    if used := event.usage_metadata:
        usage[0] += used.prompt_token_count or 0
        usage[1] += (used.candidates_token_count or 0) + (used.thoughts_token_count or 0)


def words_of(event: Event) -> str:
    """What the model says outside any tool."""
    parts = (event.content.parts if event.content else None) or []
    if event.author == "user" or any(p.function_call or p.function_response for p in parts):
        return ""
    return "".join(p.text or "" for p in parts if not p.thought).strip()


async def objections(
    model: BaseLlm, rules: str, plan: Mapping[str, Any], shown: str, usage: list[int]
) -> list[str]:
    """What the model holds against `plan` on the evidence `shown`."""
    prompt = PROMPT.format(today=plan["planned_on"], rules=rules)
    agent = LlmAgent(
        name=NAME,
        model=model,
        instruction=lambda _: prompt,
        output_schema=Verdict,
        generate_content_config=CONFIG,
    )
    runner = InMemoryRunner(agent, app_name=NAME)
    session = await runner.session_service.create_session(app_name=NAME, user_id=NAME)
    said = ""
    async for event in runner.run_async(
        user_id=NAME,
        session_id=session.id,
        new_message=types.Content(role="user", parts=[types.Part(text=shown)]),
        run_config=RunConfig(max_llm_calls=1),
    ):
        count_tokens(event, usage)
        said = words_of(event) or said
    return [f"{o.car}: {o.why}" for o in Verdict.model_validate_json(said).objections]
