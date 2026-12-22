"""The fleet in the stack's ERP (`workflow/erp/fleet.py`): who reads it, and what a signed plan's
steps do there (`make stack-test`)."""

import uuid
from typing import Any

import pytest

from tests.stack import compose
from workflow.erp import fleet, identities, odoo


@pytest.fixture
def erp(monkeypatch: pytest.MonkeyPatch) -> odoo.Odoo:
    monkeypatch.setenv("LEDGER_LAB_ERP_URL", f"http://{compose('port', 'erp', '8069')}")
    return odoo.admin()


@pytest.fixture
def approver(erp: odoo.Odoo) -> odoo.Odoo:
    return identities.as_persona("fleet-approver")


def car(erp: odoo.Odoo, name: str = "car_02") -> int:
    return identities.action(erp, name)


def booking(erp: odoo.Odoo, **more: Any) -> dict[str, Any]:
    step = {"key": uuid.uuid4().hex, "vehicle": car(erp), "date": "2026-12-23"}
    return step | {"recall": "26V117000", "work": "Wiper motor recall"} | more


def order(erp: odoo.Odoo, **more: Any) -> dict[str, Any]:
    part = identities.action(erp, "part_starter_motor")
    return {"key": uuid.uuid4().hex, "part": part, "quantity": 1} | more


@pytest.mark.stack
def test_the_fleet_manager_reads_cars_repairs_and_stock_and_changes_nothing(
    erp: odoo.Odoo,
) -> None:
    manager = identities.as_persona("fleet-manager")
    cars = {c["car"]: c for c in fleet.cars(manager)}
    assert len(cars) == 10
    assert cars["CAR-08"] == {
        "car": "CAR-08",
        "make": "HONDA",
        "model": "ACCORD",
        "model_year": 2018,
        "driver": "Jon",
        "colour": "white",
        "notes": "gasoline, 1.5L",
        "recalls_done": ["18V629000", "20V771000"],
    }
    parts = {p["part"]: p for p in fleet.parts(manager)}
    assert parts["front door mirror"] == {
        "part": "front door mirror",
        "unit_cost": 210,
        "in_stock": 1,
        "lead_days": 4,
        "labour_hours": 1,
    }
    assert len(parts) == 5 and parts["starter motor"]["in_stock"] == 0
    mirror = identities.action(erp, "part_door_mirror")
    writes = [
        ("fleet.vehicle", "write", [car(erp)], {"color": "pink"}),
        ("fleet.vehicle.log.services", "create", {"vehicle_id": car(erp)}),
        ("purchase.order", "create", {}),
        ("product.product", "write", [mirror], {"name": "x"}),
    ]
    for model, method, *args in writes:
        with pytest.raises(RuntimeError, match="not allowed to"):
            manager.execute(model, method, *args)
    with pytest.raises(RuntimeError):
        fleet.run(manager, erp, "book_repair", booking(erp))
    with pytest.raises(RuntimeError, match="not allowed to"):
        manager.execute("account.move", "search_read", [], ["name"])


@pytest.mark.stack
def test_the_fleet_approver_changes_the_fleet_only_through_its_actions(
    erp: odoo.Odoo, approver: odoo.Odoo
) -> None:
    for model in ("fleet.vehicle", "fleet.vehicle.log.services", "purchase.order"):
        with pytest.raises(RuntimeError, match="not allowed to"):
            approver.execute(model, "create", {})
    with pytest.raises(RuntimeError, match="a recall and the work only"):
        fleet.run(approver, erp, "book_repair", booking(erp, amount=900))
    with pytest.raises(RuntimeError, match="car of the fleet"):
        fleet.run(approver, erp, "book_repair", booking(erp, vehicle=10**6))
    with pytest.raises(RuntimeError, match="one to ten"):
        fleet.run(approver, erp, "order_part", order(erp, quantity=11))


@pytest.mark.stack
def test_each_step_happens_once_per_key_and_a_repair_or_order_can_be_undone(
    erp: odoo.Odoo, approver: odoo.Odoo
) -> None:
    repair, part = booking(erp), order(erp)
    booked = [fleet.run(approver, erp, "book_repair", repair) for _ in range(2)]
    ordered = [fleet.run(approver, erp, "order_part", part) for _ in range(2)]
    assert booked[0] == booked[1] and ordered[0] == ordered[1]

    def states() -> tuple[str, str]:
        fields = {"fleet.vehicle.log.services": booked[0], "purchase.order": ordered[0]}
        found = [erp.execute(m, "read", [i], ["state"])[0]["state"] for m, i in fields.items()]
        return found[0], found[1]

    assert states() == ("new", "purchase")
    [bought] = erp.execute("purchase.order", "read", [ordered[0]], ["partner_id", "amount_untaxed"])
    assert (bought["partner_id"][1], bought["amount_untaxed"]) == ("Example Parts Supply", 310)
    fleet.run(approver, erp, "undo_step", {"key": repair["key"]})
    assert states() == ("cancelled", "purchase")
    fleet.run(approver, erp, "undo_step", {"key": part["key"]})
    assert states() == ("cancelled", "cancel")
    for name, step in (("book_repair", repair), ("order_part", part)):
        with pytest.raises(RuntimeError, match="was undone"):
            fleet.run(approver, erp, name, step)


@pytest.mark.stack
def test_a_message_reaches_the_cars_driver_once(erp: odoo.Odoo, approver: odoo.Odoo) -> None:
    text = "Your car goes to the <b>dealer</b> tomorrow."
    step = {"key": uuid.uuid4().hex, "vehicle": car(erp), "text": text}
    sent = [fleet.run(approver, erp, "tell_driver", step) for _ in range(2)]
    assert sent[0] == sent[1]
    [message] = erp.execute("mail.message", "read", [sent[0]], ["body", "partner_ids", "res_id"])
    assert (message["res_id"], message["partner_ids"]) == (
        car(erp),
        [identities.action(erp, "driver_mark")],
    )
    assert "<b>" not in message["body"]
