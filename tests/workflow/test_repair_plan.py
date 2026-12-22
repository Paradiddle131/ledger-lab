"""The shape of a repair plan (`workflow/repair_plan.py`)."""

from datetime import date
from typing import Any

import pytest
import rfc8785
from pydantic import ValidationError

from workflow.repair_plan import Plan, Recall, proposal

STARTER = [
    {"action": "order_part", "car": "CAR-10", "part": "starter motor", "quantity": 1},
    {
        "action": "workshop",
        "car": "CAR-10",
        "date": "2026-12-25",
        "work": "Fit a starter motor",
        "part": "starter motor",
    },
    {"action": "message", "car": "CAR-10", "text": "Please bring the Camry on 25 December."},
]


def test_a_plan_becomes_a_proposal_a_person_can_sign() -> None:
    plan = Plan.model_validate({"answer": "Booked for 25 December.", "actions": STARTER})
    requester = {"persona": "fleet-manager", "session": "s", "turn": 1}
    asked = [("Which Camry?", "Ben's.")]
    recall = Recall(recall_id="26V117000", defect="The motor stops.", remedy="A new motor.")
    made = proposal(plan, requester, "A Camry won't start.", asked, date(2026, 12, 22), [recall])
    assert (made["kind"], made["planned_on"]) == ("repair_plan", "2026-12-22")
    assert made["actions"] == STARTER
    assert made["asked"] == [{"question": "Which Camry?", "reply": "Ben's."}]
    assert rfc8785.dumps(made)


@pytest.mark.parametrize(
    "wrong",
    [
        {"car": "the blue one"},
        {"quantity": 0},
        {"driver": "Ben"},
        {"action": "pay_supplier"},
    ],
)
def test_a_step_of_another_shape_is_refused(wrong: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        Plan.model_validate({"answer": "", "actions": [STARTER[0] | wrong]})
