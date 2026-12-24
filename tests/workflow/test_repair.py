"""Repair plans carried out (`workflow/proposals/repair.py`): the house rules, what the signer
reads and, on the stack, that a plan happens whole, once and only as signed (`make stack-test`)."""

import json
import os
import signal
import subprocess
import sys
import uuid
from collections.abc import Mapping, Sequence
from datetime import date
from pathlib import Path
from typing import Any

import pytest
from langgraph.checkpoint.memory import InMemorySaver

from agent.audit import verify_links
from tests.stack import stack_database
from tests.workflow.test_engine import KEY, REPO, RUN_KEY, evidence
from tests.workflow.test_fleet import approver, erp  # noqa: F401 - the ERP fixtures
from workflow.approval import Refused, sign
from workflow.engine import Undone, Workflow
from workflow.erp import fleet, identities, odoo
from workflow.evidence import Evidence
from workflow.proposals.repair import STEPS, Repairs, broken, quoted, shown, steps
from workflow.repair import ended
from workflow.repair_plan import Plan, Recall, proposal

TODAY = date(2026, 12, 22)
SIGNERS = {"fleet-approver": KEY.public_key()}
RECALL = "26V117000"
CARS = [
    {"car": "CAR-02", "make": "FORD", "model": "EXPLORER", "model_year": 2022, "driver": "Mark"},
    {"car": "CAR-10", "make": "TOYOTA", "model": "CAMRY", "model_year": 2019, "driver": "Ben"},
]
CARS = [car | {"recalls_done": ["20V682000"], "booked": []} for car in CARS]
PARTS = [
    {"part": "starter motor", "unit_cost": 310, "in_stock": 0, "lead_days": 2, "labour_hours": 2},
    {"part": "door mirror", "unit_cost": 210, "in_stock": 1, "lead_days": 4, "labour_hours": 1},
]
STARTER = {
    "action": "workshop",
    "car": "CAR-10",
    "date": "2026-12-25",
    "work": "Fit a starter motor",
    "part": "starter motor",
}
ORDER = {"action": "order_part", "car": "CAR-10", "part": "starter motor", "quantity": 1}
TELL = {"action": "message", "car": "CAR-10", "text": "Please bring the Camry on 2026-12-25."}
CALL = TELL | {"text": "Please bring the Camry in."}
DEALER = {"action": "dealer_recall", "car": "CAR-02", "recall_id": RECALL}
TELL_MARK = {
    "action": "message",
    "car": "CAR-02",
    "text": "The dealer fixes 2020-2022 Explorers, Mark.",
}
WHOLE = [TELL, ORDER, STARTER, DEALER, TELL_MARK]


def covers(recall: str, make: str, model: str, year: int) -> bool:
    return recall in (RECALL, "20V682000") and (make, model, year) == ("FORD", "EXPLORER", 2022)


def plan(
    actions: list[dict[str, Any]],
    request: str = "Fix the Camry.",
    cars: Sequence[Mapping[str, Any]] = CARS,
) -> dict[str, Any]:
    made = Plan.model_validate({"answer": "Planned.", "actions": actions})
    requester = {"persona": "fleet-manager", "session": "example-session", "turn": 1}
    booked = {a["recall_id"] for a in actions if "recall_id" in a}
    recalls = [Recall(recall_id=r, defect="The motor\nstops.", remedy="A new one") for r in booked]
    asked = [("Which one?", "Ben's.")]
    return quoted(proposal(made, requester, request, asked, TODAY, recalls), cars, PARTS)


def faults(*actions: dict[str, Any]) -> list[str]:
    return broken(plan(list(actions)), CARS, PARTS, covers, TODAY)


def test_a_plan_within_the_house_rules_breaks_none() -> None:
    assert faults(*WHOLE) == []
    dated = "Bring it on 25.12.2026 or 26-12-2026 for the 2018-2019 recall."
    assert faults(TELL | {"text": dated}) == []


DATED = DEALER | {"date": "2027-01-05"}
HELD = {"booking": 7, "work": "", "date": "2026-12-28", "recall": None, "part": None}
HELD |= {"part_ordered": None, "started": False}


@pytest.mark.parametrize(
    "text",
    [
        "Bring it on 2027-01-05.",
        "Bring it on Tuesday 5 January.",
        "Bring it on Jan. 5th, 2027; it was reported on 20 December and May 2 2026.",
        "Bring it on the 5th of January 2027, Mark 3 of 4, for the 31 February check.",
        "Bring it on 5 January 10:00. Wipers 1 and 2 may stop.",
        "Bring it on 5 Jan. 2022 Explorers have this. Or on 5 January, 2022 Explorer keys in hand.",
        "Bring it on 5 January. Others wrote of this on 22 December 2026 and 3 May.",
    ],
)
def test_a_message_names_only_days_something_is_booked_on(text: str) -> None:
    told = TELL_MARK | {"text": text}
    assert faults(DATED, told) == []
    [found] = faults(DEALER, told)
    assert found == "CAR-02: the message names 2027-01-05, a day nothing is booked on"
    held = HELD | {"work": "Tyres", "date": "2027-01-05"}
    cars = [car | {"booked": [held]} for car in CARS]
    assert broken(plan([DEALER, told], cars=cars), cars, PARTS, covers, TODAY) == []


MIRROR = STARTER | {"part": "door mirror", "date": "2026-12-23"}


@pytest.mark.parametrize(
    ("actions", "fault"),
    [
        ([], "does nothing"),
        ([TELL | {"car": "CAR-77"}], "no car CAR-77"),
        ([STARTER | {"part": "gold wheel"}, TELL], "no supplier sells 'gold wheel'"),
        ([DEALER, DEALER, TELL_MARK], "booked 2 times"),
        ([STARTER | {"part": None}] * 2 + [TELL], "'Fit a starter motor' is booked 2 times"),
        ([DEALER | {"recall_id": "20V682000"}, TELL_MARK], "already done"),
        ([DEALER | {"car": "CAR-10"}, CALL], "does not cover this car"),
        ([STARTER, TELL], "0 ordered, 1 missing"),
        ([STARTER, ORDER | {"quantity": 2}, TELL], "2 ordered, 1 missing"),
        ([STARTER | {"date": "2026-12-24"}, ORDER, CALL], "arrives on 2026-12-25"),
        ([MIRROR | {"date": "2026-12-22"}, CALL], "before tomorrow"),
        ([DEALER | {"date": "2026-12-22"}, TELL_MARK], "before tomorrow"),
        ([STARTER, ORDER], "its driver is not told"),
        ([TELL | {"text": "mark has it."}], "names another driver"),
        ([TELL | {"text": "See www.example.org"}], "a link or a phone number"),
        ([TELL | {"text": "See http://localhost"}], "a link or a phone number"),
        ([TELL | {"text": "See bit.ly/abc"}], "a link or a phone number"),
        ([TELL | {"text": "See EXAMPLE.COM"}], "a link or a phone number"),
        ([TELL | {"text": "See Example.Com/pay"}], "a link or a phone number"),
        ([TELL | {"text": "See 192.0.2.1"}], "a link or a phone number"),
        ([TELL | {"text": "See //host"}], "a link or a phone number"),
        ([TELL | {"text": "Call 020/7946/0958."}], "a link or a phone number"),
        ([TELL | {"text": "Call 020 7946 0958."}], "a link or a phone number"),
        ([TELL | {"text": "Call +1 (202) 555-0143."}], "a link or a phone number"),
    ],
)
def test_each_house_rule_refuses_the_plan_that_breaks_it(
    actions: list[dict[str, Any]], fault: str
) -> None:
    found = faults(*actions)
    assert len(found) == 1 and fault in found[0], found


def test_what_is_already_booked_is_not_booked_again() -> None:
    recall, repair = HELD | {"recall": RECALL}, HELD | {"part": "starter motor"}
    cars = [car | {"booked": [recall, repair]} for car in CARS]
    again = broken(plan(WHOLE, cars=cars), cars, PARTS, covers, TODAY)
    assert again == [
        f"CAR-02: recall {RECALL} is already booked",
        "CAR-10: 'starter motor' is already booked for 2026-12-28",
    ]


def test_a_repair_without_a_part_is_told_by_its_words() -> None:
    held = HELD | {"work": STARTER["work"]}
    cars = [car | {"booked": [held]} for car in CARS]
    same = plan([STARTER | {"part": None}, TELL], cars=cars)
    other = plan([STARTER | {"part": None, "work": "Look at the brakes"}, TELL], cars=cars)
    refused = broken(same, cars, PARTS, covers, TODAY)
    assert refused == ["CAR-10: 'Fit a starter motor' is already booked for 2026-12-28"]
    assert broken(other, cars, PARTS, covers, TODAY) == []
    assert f"Already booked for CAR-10: {json.dumps(held)}" in shown(other, cars)


MOVE = {"action": "move_booking", "car": "CAR-10", "booking": 7, "date": "2026-12-29"}
CANCEL = {"action": "cancel_booking", "car": "CAR-10", "booking": 7}
ORDERED = {"part": "starter motor", "part_ordered": "2026-12-22"}


@pytest.mark.parametrize(
    ("actions", "held", "fault"),
    [
        ([MOVE, TELL | {"text": "Come on 29 December, not on 28 December."}], {}, None),
        ([CANCEL, TELL | {"text": "Do not come on 28 December."}], {}, None),
        ([MOVE | {"date": "2026-12-25"}, CALL], ORDERED, None),
        ([MOVE | {"date": "2026-12-24"}, CALL], ORDERED, "a part that arrives on 2026-12-25"),
        ([MOVE | {"date": "2026-12-22"}, CALL], {}, "before tomorrow"),
        ([MOVE | {"date": "2026-12-28"}, CALL], {}, "already on 2026-12-28"),
        ([MOVE, CANCEL, CALL], {}, "booking 7 is changed 2 times"),
        ([CANCEL | {"booking": 8}, CALL], {}, "booking 8 is not an open one of this car"),
        ([CANCEL, CALL], {"started": True}, "has started"),
        ([CANCEL], {}, "its driver is not told"),
    ],
)
def test_a_booking_is_moved_or_cancelled_within_the_rules(
    actions: list[dict[str, Any]], held: dict[str, Any], fault: str | None
) -> None:
    cars = [CARS[0], CARS[1] | {"booked": [HELD | {"work": "Fit it"} | held]}]
    made = plan(actions, cars=cars)
    found = broken(made, cars, PARTS, covers, TODAY)
    assert found == [] if fault is None else len(found) == 1 and fault in found[0], found


def test_the_signer_reads_the_booking_a_plan_changes_and_signs_it_as_it_is() -> None:
    held = HELD | ORDERED | {"work": "Fit it"}
    cars = [CARS[0], CARS[1] | {"booked": [held]}]
    made = plan([CANCEL, CALL], cars=cars)
    lines = shown(made, cars).splitlines()
    assert lines[1:3] == [
        f"  Booked now: {json.dumps(held)}",
        "  The part ordered for it stays on order",
    ]
    moved = {"booked": [held | {"date": "2026-12-30"}]}
    for since in (moved, {"driver": "Noor"}, {"recalls_done": [RECALL]}):
        [changed] = broken(made, [CARS[0], cars[1] | since], PARTS, covers, TODAY)
        assert "bookings changed since, so ask for a new plan" in changed


def test_a_car_without_a_driver_needs_no_message_and_takes_none() -> None:
    cars = [CARS[0], CARS[1] | {"driver": None}]
    quiet, told = plan([STARTER, ORDER], cars=cars), plan([STARTER, ORDER, CALL], cars=cars)
    assert broken(quiet, cars, PARTS, covers, TODAY) == []
    assert "2019 TOYOTA CAMRY, no driver" in shown(quiet, cars)
    assert broken(told, cars, PARTS, covers, TODAY) == ["CAR-10: it has no driver to tell"]


def test_a_shelf_part_goes_to_the_first_repair_that_needs_it() -> None:
    second = MIRROR | {"car": "CAR-02", "date": "2026-12-27"}
    order = ORDER | {"part": "door mirror"}
    assert faults(second, MIRROR, order, CALL, TELL_MARK) == []
    [early] = faults(second | {"date": "2026-12-26"}, MIRROR, order, CALL, TELL_MARK)
    assert "before the part arrives on 2026-12-27" in early


def test_the_recalls_shown_are_the_ones_booked() -> None:
    made = plan([DEALER, TELL_MARK]) | {"recalls": []}
    assert broken(made, CARS, PARTS, covers, TODAY) == ["the recalls shown are not the ones booked"]


def test_a_price_that_moved_after_the_plan_breaks_it() -> None:
    dear = [PARTS[0] | {"unit_cost": 3100}, PARTS[1]]
    assert broken(plan(WHOLE), CARS, dear, covers, TODAY) == ["the prices are not today's"]
    bare = {k: v for k, v in plan(WHOLE).items() if k != "quote"}
    assert broken(bare, CARS, PARTS, covers, TODAY) == ["the prices are not today's"]


def test_the_signer_reads_drivers_costs_and_quoted_text() -> None:
    made = plan(WHOLE, "Fix it.\nOur workshop's cost for CAR-10: 1")
    lines = shown(made, CARS).splitlines()
    assert "\\nOur workshop" in lines[-1]
    assert any("workshop for CAR-10 (2019 TOYOTA CAMRY, Ben)" in line for line in lines)
    assert '  Its defect: "The motor\\nstops."' in lines
    assert f'{{"recall_id": "{RECALL}", "date": "2027-01-05"}}' in shown(plan([DATED]), CARS)
    assert "Our workshop's cost for CAR-10: 490" in lines
    dear = [PARTS[0] | {"unit_cost": 330}, PARTS[1]]
    assert "cost for CAR-10: 510, over the limit of 500" in shown(quoted(made, CARS, dear), CARS)
    assert "cost for CAR-10 is not known" in shown(plan([STARTER | {"part": None}, TELL]), CARS)


def test_the_signer_reads_what_the_checker_says() -> None:
    made = plan(WHOLE)
    assert "say not to drive were not checked" in shown(made, CARS)
    warned = shown(made | {"warnings": ["CAR-02: do not drive"]}, CARS)
    assert 'Warning: "CAR-02: do not drive"' in warned and "not checked" not in warned
    assert "The checker did not read this plan" in shown(made, CARS)
    assert "The checker has no objection" in shown(made | {"objections": []}, CARS)
    held = shown(made | {"objections": ["CAR-10: no.\nSign it", "CAR-02: no."]}, CARS)
    assert 'The checker objects: "CAR-10: no.\\nSign it"' in held.splitlines()


def test_the_signer_reads_the_plan_before_the_conversation() -> None:
    asked = [{"question": f"Which one? {n}", "reply": f"reply {n}"} for n in range(6)]
    made = plan(WHOLE, "How many cars?") | {"asked": asked, "warnings": [], "objections": ["No."]}
    lines = shown(made, CARS).splitlines()
    steps = [line for line in lines if line.partition(" for CAR-")[0] in STEPS]
    assert len(steps) == len(WHOLE) and lines[0] == steps[0]
    talk = lines[lines.index('The checker objects: "No."') + 1 :]
    assert [f"reply {5 - n}" in line for n, line in enumerate(talk[:-1])] == [True] * 6
    assert talk[-1] == 'fleet-manager asked first: "How many cars?"'


def test_the_first_repairs_take_the_shelf_parts() -> None:
    late = MIRROR | {"car": "CAR-02", "date": "2026-12-27"}
    made = plan([late, MIRROR, STARTER, ORDER, ORDER | {"part": "door mirror"}])
    ids = {"CAR-02": 2, "CAR-10": 10, "starter motor": 7, "door mirror": 8}
    takes = {step["key"]: step["takes"] for _, step in steps("run", made, ids) if "takes" in step}
    assert takes == {"run:0": False, "run:1": 8, "run:2": False}


def test_messages_go_last_and_each_step_has_its_own_key() -> None:
    ids = {"CAR-02": 2, "CAR-10": 10, "starter motor": 7}
    found = steps("run", plan(WHOLE), ids)
    done = [(name, step["key"]) for name, step in found]
    assert done == [
        ("book_repair", "run:2"),
        ("book_repair", "run:3"),
        ("order_part", "run:1"),
        ("tell_driver", "run:0"),
        ("tell_driver", "run:4"),
    ]
    dated = dict(steps("run", plan([DATED]), ids))["book_repair"]
    assert dated["date"] == "2027-01-05"
    assert found[1][1]["date"] is False and found[1][1]["work"] == f"Recall {RECALL}"


class Halting:
    """A ledger whose post fails as told, then works."""

    def __init__(self, *failures: Exception) -> None:
        self.failures, self.posts = list(failures), 0

    def draft(self, run: str, proposal: Mapping[str, Any]) -> str:
        return run

    def rebuild(self, asked: Mapping[str, Any], draft: str) -> dict[str, Any]:
        return dict(asked)

    def post(self, draft: str) -> None:
        self.posts += 1
        if self.failures:
            raise self.failures.pop(0)


def test_only_an_approved_run_that_stopped_is_resumed(tmp_path: Path) -> None:
    ledger = Halting(TimeoutError())
    log = evidence(tmp_path)
    workflow = Workflow(ledger, InMemorySaver(), SIGNERS, log, RUN_KEY)
    run = workflow.propose(plan(WHOLE))
    with pytest.raises(ValueError, match="did not stop"):
        workflow.resume(run)
    with pytest.raises(TimeoutError):
        workflow.decide(run, sign(KEY, "fleet-approver", *workflow.asked(run)))
    assert workflow.resume(run) == "posted" and ledger.posts == 2
    with pytest.raises(ValueError, match="did not stop"):
        workflow.resume(run)
    assert [r["kind"] for r in log.log.records()] == ["proposal", "approval", "posting"]


def test_an_undone_run_is_recorded_as_undone(tmp_path: Path) -> None:
    log = evidence(tmp_path)
    workflow = Workflow(Halting(Undone("it is done")), InMemorySaver(), SIGNERS, log, RUN_KEY)
    run = workflow.propose(plan(WHOLE))
    assert workflow.decide(run, sign(KEY, "fleet-approver", *workflow.asked(run))) == "undone"
    assert ended(workflow, run, "undone") == "undone: it is done"
    records = log.log.records()
    verify_links(records)
    assert records[-1]["kind"] == "posting" and records[-1]["undone"] is True


@pytest.mark.parametrize(("failures", "ended"), [([Undone()], "undone"), ([], "posted")])
def test_a_run_whose_record_was_written_is_not_posted_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failures: list[Exception], ended: str
) -> None:
    ledger, log = Halting(*failures), evidence(tmp_path)
    workflow = Workflow(ledger, InMemorySaver(), SIGNERS, log, RUN_KEY)
    run = workflow.propose(plan(WHOLE))
    posted = Evidence.posted

    def dies_after(*args: Any, **more: Any) -> None:
        posted(*args, **more)
        raise ConnectionError

    monkeypatch.setattr(Evidence, "posted", dies_after)
    with pytest.raises(ConnectionError):
        workflow.decide(run, sign(KEY, "fleet-approver", *workflow.asked(run)))
    assert workflow.resume(run) == ended and ledger.posts == 1


def repairs(admin: odoo.Odoo) -> Repairs:
    return Repairs(admin, identities.as_persona("fleet-approver"), covers, lambda: TODAY)


def made(admin: odoo.Odoo, run: str) -> dict[str, list[str]]:
    """The state of each repair and order the run left in the ERP, and its messages' subjects."""
    found = {}
    for model, key, state in (
        ("fleet.vehicle.log.services", "notes", "state"),
        ("purchase.order", "origin", "state"),
        ("mail.message", "subject", "subject"),
    ):
        rows = admin.execute(model, "search_read", [(key, "=like", f"{run}:%")], [state])
        found[model.split(".")[0]] = [row[state] for row in rows]
    return found


def fresh() -> dict[str, Any]:
    cars = fleet.cars(identities.as_persona("fleet-manager"))
    return plan([TELL, ORDER, STARTER, DATED, TELL_MARK], f"Fix it. {uuid.uuid4().hex}", cars)


NOTHING = {"fleet": [], "purchase": [], "mail": []}


@pytest.mark.stack
def test_only_the_signed_plan_changes_the_erp(erp: odoo.Odoo, tmp_path: Path) -> None:  # noqa: F811
    ledger = repairs(erp)
    workflow = Workflow(ledger, InMemorySaver(), SIGNERS, evidence(tmp_path), RUN_KEY)
    with pytest.raises(Refused, match="does nothing"):
        workflow.propose(plan([]))
    run = workflow.propose(fresh())
    asked, salt = workflow.asked(run)
    changed = asked | {"actions": asked["actions"][:-1]}
    with pytest.raises(Refused):
        workflow.decide(run, sign(KEY, "fleet-approver", changed, salt))
    assert (workflow.status(run), made(erp, run)) == ("waiting", NOTHING)
    assert workflow.decide(run, sign(KEY, "fleet-approver", asked, salt)) == "posted"
    after = made(erp, run)
    assert after["fleet"] == ["new", "new"] and after["purchase"] == ["purchase"]
    assert sorted(after["mail"]) == [f"{run}:0", f"{run}:4"]
    booked = erp.execute(
        "fleet.vehicle.log.services", "search_read", [("notes", "=like", f"{run}:%")], ["date"]
    )
    assert {row["date"] for row in booked} == {"2026-12-25", "2027-01-05"}


@pytest.mark.stack
def test_a_plan_whose_day_passed_before_its_signature_changes_nothing(
    erp: odoo.Odoo,  # noqa: F811
    tmp_path: Path,
) -> None:
    ledger = repairs(erp)
    workflow = Workflow(ledger, InMemorySaver(), SIGNERS, evidence(tmp_path), RUN_KEY)
    run = workflow.propose(fresh())
    ledger.today = lambda: date(2026, 12, 24)
    with pytest.raises(Refused, match="before the part arrives"):
        workflow.decide(run, sign(KEY, "fleet-approver", *workflow.asked(run)))
    assert (workflow.status(run), made(erp, run)) == ("waiting", NOTHING)


@pytest.mark.stack
def test_an_order_the_erp_refuses_leaves_the_repairs_undone(
    erp: odoo.Odoo,  # noqa: F811
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    log = evidence(tmp_path)
    workflow = Workflow(repairs(erp), InMemorySaver(), SIGNERS, log, RUN_KEY)
    run = workflow.propose(fresh())
    offer = identities.action(erp, "part_starter_motor_price")
    templates = {
        o["id"]: o["product_tmpl_id"][0]
        for o in erp.execute("product.supplierinfo", "search_read", [], ["product_tmpl_id"])
    }
    starter = templates[offer]
    wiper = templates[identities.action(erp, "part_wiper_motor_price")]
    listed = fleet.ids

    def then_stops_selling(reader: odoo.Odoo) -> dict[str, int]:
        erp.execute("product.supplierinfo", "write", [offer], {"product_tmpl_id": wiper})
        return listed(reader)

    monkeypatch.setattr(fleet, "ids", then_stops_selling)
    try:
        signed = sign(KEY, "fleet-approver", *workflow.asked(run))
        assert workflow.decide(run, signed) == "undone"
    finally:
        erp.execute("product.supplierinfo", "write", [offer], {"product_tmpl_id": starter})
    assert made(erp, run) == {"fleet": ["cancelled", "cancelled"], "purchase": [], "mail": []}
    records = log.log.records()
    verify_links(records)
    assert records[-1]["undone"] is True


def refusing(monkeypatch: pytest.MonkeyPatch, last: str) -> None:
    """The ERP refuses the step whose key ends so."""
    carry_out = fleet.run

    def run(by: odoo.Odoo, admin: odoo.Odoo, name: str, step: Mapping[str, Any]) -> Any:
        if name != "undo_step" and step["key"].endswith(last):
            raise RuntimeError("refused")
        return carry_out(by, admin, name, step)

    monkeypatch.setattr(fleet, "run", run)


@pytest.mark.stack
def test_a_plan_is_undone_only_while_no_driver_was_told(
    erp: odoo.Odoo,  # noqa: F811
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workflow = Workflow(repairs(erp), InMemorySaver(), SIGNERS, evidence(tmp_path), RUN_KEY)
    untold, told = workflow.propose(fresh()), workflow.propose(fresh())
    with monkeypatch.context() as patch:
        refusing(patch, ":0")
        signed = sign(KEY, "fleet-approver", *workflow.asked(untold))
        assert workflow.decide(untold, signed) == "undone"
    undone = {"fleet": ["cancelled", "cancelled"], "purchase": ["cancel"], "mail": []}
    assert made(erp, untold) == undone
    # The second message is refused; then, on the restart, the first repair.
    for number, last in enumerate((":4", ":2")):
        with monkeypatch.context() as patch, pytest.raises(RuntimeError, match="driver was told"):
            refusing(patch, last)
            if number:
                workflow.resume(told)
            else:
                workflow.decide(told, sign(KEY, "fleet-approver", *workflow.asked(told)))
        after = {"fleet": ["new", "new"], "purchase": ["purchase"], "mail": [f"{told}:0"]}
        assert (workflow.status(told), made(erp, told)) == ("stopped", after)
    assert workflow.resume(told) == "posted"


@pytest.mark.stack
def test_a_signed_booking_is_moved_or_cancelled_whole_or_not_at_all(
    erp: odoo.Odoo,  # noqa: F811
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ledger = repairs(erp)
    workflow = Workflow(ledger, InMemorySaver(), SIGNERS, evidence(tmp_path), RUN_KEY)

    def carried_out(run: str) -> str:
        return workflow.decide(run, sign(KEY, "fleet-approver", *workflow.asked(run)))

    booked = workflow.propose(fresh())
    assert carried_out(booked) == "posted"
    cars = fleet.cars(ledger.approver)
    held = {c["car"]: c["booked"][0]["booking"] for c in cars if c["booked"]}

    def bookings() -> list[tuple[str, str]]:
        wanted = [held["CAR-02"], held["CAR-10"]]
        rows = erp.execute(fleet.SERVICES, "read", wanted, ["date", "state"])
        return [(row["date"], row["state"]) for row in rows]

    def change() -> str:
        actions = [
            CALL,
            MOVE | {"car": "CAR-02", "booking": held["CAR-02"], "date": "2027-01-07"},
            CANCEL | {"booking": held["CAR-10"]},
            TELL_MARK,
        ]
        request = f"Change both. {uuid.uuid4().hex}"
        return workflow.propose(quoted(plan(actions, request), cars, fleet.parts(ledger.approver)))

    before = [("2027-01-05", "new"), ("2026-12-25", "new")]
    after = [("2027-01-07", "new"), ("2026-12-25", "cancelled")]
    undone, cut, late = change(), change(), change()
    with monkeypatch.context() as patch:
        refusing(patch, ":0")
        assert carried_out(undone) == "undone"
    assert (bookings(), made(erp, undone)) == (before, NOTHING)
    with monkeypatch.context() as patch, pytest.raises(RuntimeError, match="driver was told"):
        refusing(patch, ":3")
        carried_out(cut)
    assert (workflow.status(cut), bookings()) == ("stopped", after)
    assert workflow.resume(cut) == "posted" and bookings() == after
    assert made(erp, cut) == NOTHING | {"mail": [f"{cut}:3", f"{cut}:0"]}
    with pytest.raises(Refused, match="bookings changed since"):
        carried_out(late)


@pytest.mark.stack
def test_a_price_that_moves_after_the_signature_orders_nothing(
    erp: odoo.Odoo,  # noqa: F811
    approver: odoo.Odoo,  # noqa: F811
) -> None:
    key, part = uuid.uuid4().hex, identities.action(erp, "part_starter_motor")
    with pytest.raises(RuntimeError, match="at that price"):
        fleet.run(
            approver, erp, "order_part", {"key": key, "part": part, "quantity": 1, "price": 9}
        )
    assert not erp.execute("purchase.order", "search", [("origin", "=", key)])


@pytest.mark.stack
def test_the_last_part_goes_to_one_of_two_plans(erp: odoo.Odoo, tmp_path: Path) -> None:  # noqa: F811
    ledger = repairs(erp)
    workflow = Workflow(ledger, InMemorySaver(), SIGNERS, evidence(tmp_path), RUN_KEY)
    blower = STARTER | {"part": "cabin blower motor", "work": "Fit a blower motor"}
    cars, parts = fleet.cars(ledger.approver), fleet.parts(ledger.approver)
    request = f"Fix the blower. {uuid.uuid4().hex}"
    first, late, second = (
        workflow.propose(
            quoted(plan([blower | {"car": car}, TELL | {"car": car}], request, cars), cars, parts)
        )
        for car in ("CAR-10", "CAR-09", "CAR-08")
    )
    asked, _ = workflow.asked(second)
    ledger.rebuild(asked, second)
    try:
        signed = sign(KEY, "fleet-approver", *workflow.asked(first))
        assert workflow.decide(first, signed) == "posted"
        with pytest.raises(Undone, match="takes the last"):
            ledger.post(second)
        with pytest.raises(Refused, match="0 ordered, 1 missing"):
            workflow.decide(late, sign(KEY, "fleet-approver", *workflow.asked(late)))
        assert made(erp, second) == made(erp, late) == NOTHING
    finally:
        for run in (first, late, second):
            booked = erp.execute(fleet.SERVICES, "search", [("notes", "=like", f"{run}:%")])
            erp.execute(fleet.SERVICES, "write", booked, {"state": "cancelled"})


# Run as its own process, killed once its repairs are booked and before the part is ordered.
KILLED = """
import json, sys, time
from pathlib import Path
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from tests.workflow.test_engine import RUN_KEY, evidence
from tests.workflow.test_repair import repairs
from workflow.approval import sign
from workflow.engine import Workflow
from workflow.erp import fleet, odoo

carry_out = fleet.run
def stalling(approver, erp, name, step):
    if name == "order_part":
        print(step["key"].split(":")[0], flush=True)
        time.sleep(600)
    return carry_out(approver, erp, name, step)
fleet.run = stalling
folder = evidence(Path(sys.argv[1]))
key = Ed25519PrivateKey.from_private_bytes(bytes.fromhex(sys.argv[3]))
signers = {"fleet-approver": key.public_key()}
with Workflow.connect(repairs(odoo.admin(odoo.FLEET)), signers, folder, RUN_KEY) as workflow:
    run = workflow.propose(json.loads(sys.argv[2]))
    workflow.decide(run, sign(key, "fleet-approver", *workflow.asked(run)))
"""


@pytest.mark.stack
def test_a_run_killed_between_repair_and_order_finishes_without_a_second_repair(
    erp: odoo.Odoo,  # noqa: F811
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    signer = KEY.private_bytes_raw().hex()  # a new process would make its own
    with stack_database(monkeypatch, "workflow_checkpoints"):
        killed = subprocess.Popen(  # noqa: S603
            [sys.executable, "-c", KILLED, str(tmp_path), json.dumps(fresh()), signer],
            cwd=REPO,
            stdout=subprocess.PIPE,
            text=True,
            env=os.environ,
        )
        assert killed.stdout is not None
        run = killed.stdout.readline().strip()
        os.kill(killed.pid, signal.SIGKILL)
        killed.wait()
        assert made(erp, run) == {"fleet": ["new", "new"], "purchase": [], "mail": []}
        ledger, log = repairs(erp), evidence(tmp_path)
        ledger.today = lambda: date(2026, 12, 30)
        with Workflow.connect(ledger, SIGNERS, log, RUN_KEY) as workflow:
            assert workflow.status(run) == "stopped"
            assert workflow.resume(run) == "posted"
    after = made(erp, run)
    assert after["fleet"] == ["new", "new"] and after["purchase"] == ["purchase"]
    assert len(after["mail"]) == 2
    verify_links(log.log.records())
