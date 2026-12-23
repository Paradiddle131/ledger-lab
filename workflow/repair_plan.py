"""A repair plan: `Plan` is what the desk agent hands in, `proposal` what a person signs."""

from collections.abc import Mapping, Sequence
from datetime import date
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field

DRAFTED = "Here is a draft. Nothing of it is done until a person signs it."
Day = date
Car = Annotated[str, Field(pattern=r"^CAR-[0-9]{2}$", description="The car's fleet reference")]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Step(Strict):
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


class Change(Step):
    booking: int = Field(ge=1, description="Its number in the car's `booked` list")


class MoveBooking(Change):
    action: Literal["move_booking"]
    date: date


class CancelBooking(Change):
    action: Literal["cancel_booking"]


class Message(Step):
    action: Literal["message"]
    text: str = Field(min_length=1, max_length=1000)


Action = Annotated[
    DealerRecall | Workshop | OrderPart | MoveBooking | CancelBooking | Message,
    Field(discriminator="action"),
]


class Plan(Strict):
    answer: str = Field(description="A short answer to the person, shown only without actions")
    actions: list[Action]
    note: str = Field(
        "",
        description="Mostly empty. Shown beside the actions, which code lists: the answer to a"
        " question also asked, and what was asked that you left out and why. Not what you planned"
        " or checked, nor why",
    )

    def reply(self) -> str:
        """What the person is shown. A plan's own answer often says that it is booked."""
        return "\n".join(filter(None, [DRAFTED, self.note])) if self.actions else self.answer


class Recall(Strict):
    """Its words come from `vehicle_recalls`, read by code."""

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
