"""A repair plan: `Plan` is what the desk agent hands in, `proposal` what a person signs."""

from collections.abc import Mapping, Sequence
from datetime import date
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field

Day = date
Car = Annotated[str, Field(pattern=r"^CAR-[0-9]{2}$", description="The car's fleet reference")]


class Step(BaseModel):
    model_config = ConfigDict(extra="forbid")
    car: Car


class DealerRecall(Step):
    action: Literal["dealer_recall"]
    recall_id: str = Field(pattern=r"^[0-9]{2}[A-Z][0-9]{6}$")
    date: Day | None = Field(None, description="Only a day the person asked for, else null")


class Workshop(Step):
    action: Literal["workshop"]
    date: date
    work: str = Field(min_length=1, max_length=200)
    part: str | None


class OrderPart(Step):
    action: Literal["order_part"]
    part: str
    quantity: int = Field(ge=1, le=10)


class Message(Step):
    action: Literal["message"]
    text: str = Field(min_length=1, max_length=1000)


Action = Annotated[DealerRecall | Workshop | OrderPart | Message, Field(discriminator="action")]


class Plan(BaseModel):
    model_config = ConfigDict(extra="forbid")
    answer: str = Field(description="A short answer to the person")
    actions: list[Action]


class Recall(BaseModel):
    """Its words come from `vehicle_recalls`, read by code."""

    model_config = ConfigDict(extra="forbid")
    recall_id: str
    defect: str
    remedy: str


def proposal(
    plan: Plan,
    requester: Mapping[str, Any],
    request: str,
    asked: Sequence[tuple[str, str]],
    planned_on: date,
    recalls: Sequence[Recall],
) -> dict[str, Any]:
    """`asked` holds each question put back and its reply."""
    return {
        "kind": "repair_plan",
        "requester": dict(requester),
        "request": request,
        "asked": [{"question": question, "reply": reply} for question, reply in asked],
        "planned_on": planned_on.isoformat(),
        "recalls": [recall.model_dump() for recall in recalls],
        **plan.model_dump(mode="json"),
    }
