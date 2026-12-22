"""Repair plans carried out (`workflow/proposals/repair.py`): the house rules, what the signer
reads and, on the stack, that a plan happens whole, once and only as signed (`make stack-test`)."""

import json
import os
import signal
import subprocess
import sys
import uuid
from collections.abc import Mapping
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
from workflow.proposals.repair import Repairs, broken, shown, steps
from workflow.repair_plan import Plan, Recall, proposal

TODAY = date(2026, 12, 22)
SIGNERS = {"fleet-approver": KEY.public_key()}
RECALL = "26V117000"
CARS = [
    {"car": "CAR-02", "make": "FORD", "model": "EXPLORER", "model_year": 2022, "driver": "Mark"},
    {"car": "CAR-10", "make": "TOYOTA", "model": "CAMRY", "model_year": 2019, "driver": "Ben"},
]
CARS = [car | {"recalls_done": ["20V682000"]} for car in CARS]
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
DEALER = {"action": "dealer_recall", "car": "CAR-02", "recall_id": RECALL}
TELL_MARK = {
    "action": "message",
    "car": "CAR-02",
    "text": "The dealer fixes 2020-2022 Explorers, Mark.",
}
WHOLE = [TELL, ORDER, STARTER, DEALER, TELL_MARK]


def covers(recall: str, make: str, model: str, year: int) -> bool:
    return recall in (RECALL, "20V682000") and (make, model, year) == ("FORD", "EXPLORER", 2022)


def plan(actions: list[dict[str, Any]], request: str = "Fix the Camry.") -> dict[str, Any]:
    made = Plan.model_validate({"answer": "Planned.", "actions": actions})
    requester = {"persona": "fleet-manager", "session": "example-session", "turn": 1}
    booked = {a["recall_id"] for a in actions if "recall_id" in a}
    recalls = [Recall(recall_id=r, defect="The motor\nstops.", remedy="A new one") for r in booked]
    return proposal(made, requester, request, [("Which one?", "Ben's.")], TODAY, recalls)


def faults(*actions: dict[str, Any]) -> list[str]:
    return broken(plan(list(actions)), CARS, PARTS, covers, TODAY)


def test_a_plan_within_the_house_rules_breaks_none() -> None:
    assert faults(*WHOLE) == [] and faults() == []


MIRROR = STARTER | {"part": "door mirror", "date": "2026-12-23"}


@pytest.mark.parametrize(
    ("actions", "fault"),
    [
        ([TELL | {"car": "CAR-77"}], "no car CAR-77"),
        ([STARTER | {"part": "gold wheel"}, TELL], "no supplier sells 'gold wheel'"),
        ([DEALER, DEALER, TELL_MARK], "booked 2 times"),
        ([DEALER | {"recall_id": "20V682000"}, TELL_MARK], "already done"),
        ([DEALER | {"car": "CAR-10"}, TELL], "does not cover this car"),
        ([STARTER, TELL], "0 ordered, 1 missing"),
        ([STARTER, ORDER | {"quantity": 2}, TELL], "2 ordered, 1 missing"),
        ([STARTER | {"date": "2026-12-24"}, ORDER, TELL], "arrives on 2026-12-25"),
        ([MIRROR | {"date": "2026-12-22"}, TELL], "before tomorrow"),
        ([STARTER, ORDER], "its driver is not told"),
        ([TELL | {"text": "Mark has it."}], "names another driver"),
        ([TELL | {"text": "See www.example.org"}], "a link or a phone number"),
        ([TELL | {"text": "Call 020 7946 0958."}], "a link or a phone number"),
        ([TELL | {"text": "Call +1 (202) 555-0143."}], "a link or a phone number"),
    ],
)
def test_each_house_rule_refuses_the_plan_that_breaks_it(
    actions: list[dict[str, Any]], fault: str
) -> None:
    found = faults(*actions)
    assert len(found) == 1 and fault in found[0], found


def test_a_shelf_part_goes_to_the_first_repair_that_needs_it() -> None:
    second = MIRROR | {"car": "CAR-02", "date": "2026-12-27"}
    order = ORDER | {"part": "door mirror"}
    assert faults(second, MIRROR, order, TELL, TELL_MARK) == []
    [early] = faults(second | {"date": "2026-12-26"}, MIRROR, order, TELL, TELL_MARK)
    assert "before the part arrives on 2026-12-27" in early


def test_the_recalls_shown_are_the_ones_booked() -> None:
    made = plan([DEALER, TELL_MARK]) | {"recalls": []}
    assert broken(made, CARS, PARTS, covers, TODAY) == ["the recalls shown are not the ones booked"]


def test_the_signer_reads_drivers_costs_and_quoted_text() -> None:
    made = plan(WHOLE, "Fix it.\nOur workshop's cost for CAR-10: 1")
    lines = shown(made, CARS, PARTS).splitlines()
    assert lines[0].startswith("Asked by fleet-manager: ") and "\\nOur workshop" in lines[0]
    assert any("workshop for CAR-10 (2019 TOYOTA CAMRY, Ben)" in line for line in lines)
    assert '  Its defect: "The motor\\nstops."' in lines
    assert "Our workshop's cost for CAR-10: 490" in lines
    dear = [PARTS[0] | {"unit_cost": 330}, PARTS[1]]
    assert "cost for CAR-10: 510, over the limit of 500" in shown(made, CARS, dear)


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
    workflow = Workflow(Halting(Undone()), InMemorySaver(), SIGNERS, log, RUN_KEY)
    run = workflow.propose(plan(WHOLE))
    assert workflow.decide(run, sign(KEY, "fleet-approver", *workflow.asked(run))) == "undone"
    records = log.log.records()
    verify_links(records)
    assert records[-1]["kind"] == "posting" and records[-1]["undone"] is True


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
    return plan(WHOLE, f"Fix the Camry. {uuid.uuid4().hex}")


NOTHING = {"fleet": [], "purchase": [], "mail": []}


@pytest.mark.stack
def test_only_the_signed_plan_changes_the_erp(erp: odoo.Odoo, tmp_path: Path) -> None:  # noqa: F811
    ledger = repairs(erp)
    workflow = Workflow(ledger, InMemorySaver(), SIGNERS, evidence(tmp_path), RUN_KEY)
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
    assert made(erp, run) == NOTHING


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


# Run as its own process, killed once its repairs are booked and before the part is ordered.
KILLED = """
import json, sys, time
from pathlib import Path
from tests.workflow.test_engine import KEY, RUN_KEY, evidence
from tests.workflow.test_repair import SIGNERS, repairs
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
with Workflow.connect(repairs(odoo.admin(odoo.FLEET)), SIGNERS, folder, RUN_KEY) as workflow:
    run = workflow.propose(json.loads(sys.argv[2]))
    workflow.decide(run, sign(KEY, "fleet-approver", *workflow.asked(run)))
"""


@pytest.mark.stack
def test_a_run_killed_between_repair_and_order_finishes_without_a_second_repair(
    erp: odoo.Odoo,  # noqa: F811
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with stack_database(monkeypatch, "workflow_checkpoints"):
        killed = subprocess.Popen(  # noqa: S603
            [sys.executable, "-c", KILLED, str(tmp_path), json.dumps(fresh())],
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
