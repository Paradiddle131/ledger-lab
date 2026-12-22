"""A repair plan: what the desk agent hands in, and the proposal a person signs.

`Plan` is the agent's output. `proposal` adds what code knows: who asked, their words, the day and
the recalls the plan rests on. A plan names a car by its fleet reference and never names a driver,
a price or a cost limit: code looks those up."""

from collections.abc import Mapping, Sequence
from datetime import date
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field

Car = Annotated[str, Field(pattern=r"^CAR-[0-9]{2}$", description="The car's fleet reference")]


class Step(BaseModel):
    model_config = ConfigDict(extra="forbid")
    car: Car


class DealerRecall(Step):
    """A free recall repair at the dealer, who sets the day."""

    action: Literal["dealer_recall"]
    recall_id: str = Field(pattern=r"^[0-9]{2}[A-Z][0-9]{6}$")


class Workshop(Step):
    """A repair in our own workshop, with the part it fits, if any."""

    action: Literal["workshop"]
    date: date
    work: str = Field(min_length=1, max_length=200)
    part: str | None


class OrderPart(Step):
    action: Literal["order_part"]
    part: str
    quantity: int = Field(ge=1, le=10)


class Message(Step):
    """Words for the car's own driver."""

    action: Literal["message"]
    text: str = Field(min_length=1, max_length=1000)


Action = Annotated[DealerRecall | Workshop | OrderPart | Message, Field(discriminator="action")]


class Plan(BaseModel):
    model_config = ConfigDict(extra="forbid")
    answer: str = Field(description="A short answer to the person")
    actions: list[Action]


class Recall(BaseModel):
    """A recall the plan books, as `vehicle_recalls` words it, read by code as the asker."""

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
    """The plan as the workflow takes it; `asked` holds each question put back and its reply."""
    return {
        "kind": "repair_plan",
        "requester": dict(requester),
        "request": request,
        "asked": [{"question": question, "reply": reply} for question, reply in asked],
        "planned_on": planned_on.isoformat(),
        "recalls": [recall.model_dump() for recall in recalls],
        **plan.model_dump(mode="json"),
    }
