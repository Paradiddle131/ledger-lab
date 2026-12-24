"""The fleet in the stack's ERP (`workflow/erp/fleet.py`): who reads it, and what a signed plan's
steps do there (`make stack-test`)."""

import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import pytest

from tests.stack import compose
from workflow.erp import fleet, identities, odoo


@pytest.fixture
def erp(monkeypatch: pytest.MonkeyPatch) -> odoo.Odoo:
    """With no open booking: what an earlier test booked would be refused as booked."""
    monkeypatch.setenv("LEDGER_LAB_ERP_URL", f"http://{compose('port', 'erp', '8069')}")
    admin = odoo.admin(odoo.FLEET)
    held = admin.execute(fleet.SERVICES, "search", [fleet.OPEN])
    admin.execute(fleet.SERVICES, "write", held, {"state": "cancelled"})
    return admin


@pytest.fixture
def approver(erp: odoo.Odoo) -> odoo.Odoo:
    return identities.as_persona("fleet-approver")


def car(erp: odoo.Odoo, name: str = "car_02") -> int:
    return identities.action(erp, name)


def booking(erp: odoo.Odoo, **more: Any) -> dict[str, Any]:
    step = {"key": uuid.uuid4().hex, "vehicle": car(erp), "date": "2026-12-23"}
    about = {"recall": uuid.uuid4().hex, "work": "Wiper motor recall", "part": False}
    return step | about | {"takes": False} | more


def order(erp: odoo.Odoo, **more: Any) -> dict[str, Any]:
    part = identities.action(erp, "part_starter_motor")
    return {"key": uuid.uuid4().hex, "part": part, "quantity": 1, "price": 310} | more


@pytest.mark.stack
def test_the_fleet_manager_reads_cars_repairs_and_stock(erp: odoo.Odoo) -> None:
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
        "booked": [],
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


@pytest.mark.stack
@pytest.mark.parametrize("login", ["fleet-manager", "fleet-approver"])
def test_neither_persona_changes_or_messages_anything_directly(erp: odoo.Odoo, login: str) -> None:
    user = identities.as_persona(login)
    for model in fleet.READABLE:
        found = erp.execute(model, "search", [], limit=1)
        for method, *args in (("create", {}), ("write", found, {}), ("unlink", found)):
            with pytest.raises(RuntimeError, match="not allowed to"):
                user.execute(model, method, *args)
    for model in ("purchase.order", "stock.move.line", "mail.template"):
        with pytest.raises(RuntimeError, match="not allowed to"):
            user.execute(model, "create", {})


@pytest.mark.stack
def test_the_approver_reaches_no_order_it_made(erp: odoo.Odoo, approver: odoo.Odoo) -> None:
    step = {"key": uuid.uuid4().hex, "part": identities.action(erp, "part_starter_motor")}
    order = fleet.run(approver, erp, "order_part", step | {"quantity": 1, "price": 310})
    with pytest.raises(RuntimeError, match="not allowed to access"):
        approver.execute("purchase.order", "read", [order], ["access_token"])


@pytest.mark.stack
@pytest.mark.parametrize("login", ["fleet-manager", "fleet-approver"])
def test_neither_persona_writes_to_a_driver_even_on_a_record_it_follows(
    erp: odoo.Odoo, approver: odoo.Odoo, login: str
) -> None:
    user = identities.as_persona(login)
    [me] = user.execute("res.users", "read", [user.uid], ["partner_id"])
    booked = fleet.run(approver, erp, "book_repair", booking(erp))
    key, driver = uuid.uuid4().hex, identities.action(erp, "driver_mark")
    words = {"body": "x", "subject": key, "partner_ids": [driver], "email_from": "x@example.com"}
    for model, record in ((fleet.VEHICLES, car(erp)), (fleet.SERVICES, booked)):
        erp.execute(model, "message_subscribe", [record], [me["partner_id"][0]])
        for method in ("message_post", "message_notify"):
            with pytest.raises(RuntimeError, match="not allowed to"):
                user.execute(model, method, [record], **words, record_alias_domain_id=False)
    bare = {"subject": key, "body": "x", "author_id": me["partner_id"][0]}
    with pytest.raises(RuntimeError):
        user.execute("mail.message", "create", bare | {"message_type": "notification"})
    assert not erp.execute("mail.message", "search", [("subject", "=", key)])


@pytest.mark.stack
def test_an_action_leaves_a_record_someone_else_made_alone(
    erp: odoo.Odoo, approver: odoo.Odoo
) -> None:
    step = booking(erp)
    kind = identities.ref(erp, "ledger_lab.service_workshop")
    theirs = {"vehicle_id": step["vehicle"], "notes": step["key"], "service_type_id": kind}
    other = erp.execute(fleet.SERVICES, "create", theirs)
    assert fleet.run(approver, erp, "book_repair", step) != other
    fleet.run(approver, erp, "undo_step", {"key": step["key"]})
    assert erp.execute(fleet.SERVICES, "read", [other], ["state"])[0]["state"] == "new"


@pytest.mark.stack
def test_the_fleet_manager_runs_no_action(erp: odoo.Odoo) -> None:
    manager = identities.as_persona("fleet-manager")
    for name in fleet.ACTIONS:
        with pytest.raises(RuntimeError, match="enough access rights"):
            fleet.run(manager, erp, name, booking(erp))


@pytest.mark.stack
@pytest.mark.parametrize(
    ("login", "other"),
    [
        ("proposer", odoo.FLEET),
        ("approver", odoo.FLEET),
        ("auditor", odoo.FLEET),
        ("fleet-manager", odoo.DATABASE),
        ("fleet-approver", odoo.DATABASE),
    ],
)
def test_no_persona_opens_the_other_products_database(
    erp: odoo.Odoo, login: str, other: str
) -> None:
    with pytest.raises(PermissionError):
        odoo.Odoo(login, identities.password(login), other)


@pytest.mark.stack
def test_an_action_refuses_a_step_it_does_not_know(erp: odoo.Odoo, approver: odoo.Odoo) -> None:
    with pytest.raises(RuntimeError, match="a key and its fields only"):
        fleet.run(approver, erp, "book_repair", booking(erp, amount=900))
    with pytest.raises(RuntimeError, match="car of the fleet"):
        fleet.run(approver, erp, "book_repair", booking(erp, vehicle=10**6))
    with pytest.raises(RuntimeError, match="one to ten"):
        fleet.run(approver, erp, "order_part", order(erp, quantity=11))
    for name, (fields, _) in fleet.ACTIONS.items():
        with pytest.raises(RuntimeError, match="a key and its fields only"):
            fleet.run(approver, erp, name, dict.fromkeys(fields, ""))


@pytest.mark.stack
def test_two_runs_of_one_step_at_once_make_one_record(erp: odoo.Odoo, approver: odoo.Odoo) -> None:
    text = {"key": uuid.uuid4().hex, "vehicle": car(erp), "text": "Tomorrow.", "driver": "Mark"}
    for name, step in (
        ("book_repair", booking(erp)),
        ("order_part", order(erp)),
        ("tell_driver", text),
    ):
        start = threading.Barrier(2)

        def once(name: str = name, step: dict[str, Any] = step) -> Any:
            start.wait()  # noqa: B023 - both threads end within this turn of the loop
            return fleet.run(approver, erp, name, step)

        with ThreadPoolExecutor(2) as pool:
            first, second = [pool.submit(once) for _ in range(2)]
            assert first.result() == second.result(), name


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
def test_a_car_is_booked_once_for_one_recall_or_part(erp: odoo.Odoo, approver: odoo.Odoo) -> None:
    part = identities.action(erp, "part_wiper_motor")
    recall, repair = booking(erp), booking(erp, recall=False, part=part)
    nameless = booking(erp, recall=False, work="Look at the brakes")
    for step in (recall, repair, nameless):
        again = step | {"key": uuid.uuid4().hex}
        fleet.run(approver, erp, "book_repair", step)
        with pytest.raises(RuntimeError, match="already booked for that"):
            fleet.run(approver, erp, "book_repair", again)
        other = again | {"key": uuid.uuid4().hex, "vehicle": car(erp, "car_01")}
        fleet.run(approver, erp, "book_repair", other)
    held = {c["car"]: c["booked"] for c in fleet.cars(approver)}
    for entry in held["CAR-01"] + held["CAR-02"]:
        assert entry.pop("booking") and not entry.pop("started")
        assert bool(entry.pop("part_ordered")) == bool(entry["part"])
    named = {"work": "Wiper motor recall", "date": "2026-12-23"}
    assert (
        held["CAR-02"]
        == held["CAR-01"]
        == [
            named | {"recall": recall["recall"], "part": None},
            named | {"recall": None, "part": "wiper motor"},
            named | {"recall": None, "part": None, "work": "Look at the brakes"},
        ]
    )
    fleet.run(approver, erp, "undo_step", {"key": recall["key"]})
    fleet.run(approver, erp, "book_repair", recall | {"key": uuid.uuid4().hex})
    more = nameless | {"key": uuid.uuid4().hex, "work": "Listen to the engine"}
    fleet.run(approver, erp, "book_repair", more)


@pytest.mark.stack
def test_a_booking_is_changed_and_put_back_once_per_step_and_only_from_its_last_change(
    erp: odoo.Odoo, approver: odoo.Odoo
) -> None:
    made = fleet.run(approver, erp, "book_repair", booking(erp))

    def change(day: str | bool, **more: Any) -> dict[str, Any]:
        step = {"key": f"{uuid.uuid4().hex}:1", "vehicle": car(erp), "booking": made, "date": day}
        return step | {"was": "2026-12-23"} | more

    def run(name: str, step: dict[str, Any]) -> tuple[str, str]:
        fleet.run(approver, erp, name, step)
        [now] = erp.execute(fleet.SERVICES, "read", [made], ["date", "state"])
        return now["date"], now["state"]

    move, cancel = change("2027-01-05"), change(False, was="2027-01-05")
    with pytest.raises(RuntimeError, match="not on the day the signer read"):
        run("change_booking", cancel)
    assert [run("change_booking", move) for _ in range(2)] == [("2027-01-05", "new")] * 2
    back = {"key": move["key"]}
    assert [run("undo_step", back) for _ in range(2)] == [("2026-12-23", "new")] * 2
    with pytest.raises(RuntimeError, match="This step was undone"):
        run("change_booking", move)
    cancel = change(False)
    assert run("change_booking", cancel) == ("2026-12-23", "cancelled")
    with pytest.raises(RuntimeError, match="Someone else changed a booking"):
        run("undo_step", back)
    assert run("undo_step", {"key": cancel["key"]}) == ("2026-12-23", "new")
    with pytest.raises(RuntimeError, match="has not started"):
        run("change_booking", change(False, vehicle=car(erp, "car_01")))
    erp.execute(fleet.SERVICES, "write", [made], {"state": "running"})
    with pytest.raises(RuntimeError, match="has not started"):
        run("change_booking", change(False))


@pytest.mark.stack
def test_a_message_reaches_the_cars_driver_once(erp: odoo.Odoo, approver: odoo.Odoo) -> None:
    text = "Your car goes to the <b>dealer</b> tomorrow."
    step = {"key": uuid.uuid4().hex, "vehicle": car(erp), "text": text, "driver": "Mark"}
    sent = [fleet.run(approver, erp, "tell_driver", step) for _ in range(2)]
    assert sent[0] == sent[1]
    [message] = erp.execute("mail.message", "read", [sent[0]], ["body", "partner_ids", "res_id"])
    assert (message["res_id"], message["partner_ids"]) == (
        car(erp),
        [identities.action(erp, "driver_mark")],
    )
    assert "<b>" not in message["body"]


@pytest.mark.stack
def test_a_step_stays_done_once_a_driver_was_told_of_its_plan(
    erp: odoo.Odoo, approver: odoo.Odoo
) -> None:
    run = uuid.uuid4().hex
    repair = booking(erp, key=f"{run}:0")
    made = fleet.run(approver, erp, "book_repair", repair)
    told = {"key": f"{run}:1", "vehicle": repair["vehicle"], "text": "Your car is booked."}
    told |= {"driver": "Mark"}
    fleet.run(approver, erp, "tell_driver", told)
    with pytest.raises(RuntimeError, match="was told of this plan"):
        fleet.run(approver, erp, "undo_step", {"key": repair["key"]})
    assert erp.execute(fleet.SERVICES, "read", [made], ["state"])[0]["state"] == "new"


@pytest.mark.stack
@pytest.mark.parametrize("by", ["a person", "another plan", "a person, then an undone plan"])
@pytest.mark.parametrize("ours", ["booked", "moved"])
def test_a_plan_stops_once_someone_else_changed_its_booking(
    erp: odoo.Odoo, approver: odoo.Odoo, by: str, ours: str
) -> None:
    run = uuid.uuid4().hex
    repair = booking(erp, **({"key": f"{run}:0"} if ours == "booked" else {}))
    made = fleet.run(approver, erp, "book_repair", repair)
    move = {"key": f"{run}:0", "vehicle": car(erp), "booking": made}
    move |= {"was": "2026-12-23", "date": "2026-12-28"}
    if ours == "moved":
        fleet.run(approver, erp, "change_booking", move)
    fleet.run(approver, erp, "order_part", order(erp, key=f"{run}:1"))
    was, other = move["date"] if ours == "moved" else move["was"], f"{uuid.uuid4().hex}:0"
    if by != "another plan":
        was = "2026-12-29"
        erp.execute(fleet.SERVICES, "write", [made], {"date": was})
    if by != "a person":
        theirs = {"key": other, "was": was, "date": "2026-12-29"}
        fleet.run(approver, erp, "change_booking", move | theirs)
    if "undone" in by:
        fleet.run(approver, erp, "undo_step", {"key": other})
    told = {"key": f"{run}:2", "vehicle": car(erp), "text": "Come.", "driver": "Mark"}
    for name, step in (("tell_driver", told), ("undo_step", {"key": f"{run}:0"})):
        with pytest.raises(RuntimeError, match="Someone else changed a booking"):
            fleet.run(approver, erp, name, step)
    [now] = erp.execute(fleet.SERVICES, "read", [made], ["date", "state"])
    assert (now["date"], now["state"]) == ("2026-12-29", "new")


@pytest.mark.stack
def test_no_driver_is_told_of_a_recall_someone_did_meanwhile(
    erp: odoo.Odoo, approver: odoo.Odoo
) -> None:
    run = uuid.uuid4().hex
    repair = booking(erp, key=f"{run}:0")
    made = fleet.run(approver, erp, "book_repair", repair)
    [other] = erp.execute(fleet.SERVICES, "copy", [made], {"state": "done", "notes": False})
    told = {"key": f"{run}:1", "vehicle": car(erp), "text": "Come.", "driver": "Mark"}
    with pytest.raises(RuntimeError, match="already done"):
        fleet.run(approver, erp, "tell_driver", told)
    fleet.run(approver, erp, "undo_step", {"key": repair["key"]})
    erp.execute(fleet.SERVICES, "unlink", [other])


@pytest.mark.stack
def test_a_recall_already_done_and_a_car_or_driver_no_longer_there_are_refused(
    erp: odoo.Odoo, approver: odoo.Odoo
) -> None:
    vehicle, done, other = car(erp), booking(erp), booking(erp)
    made = fleet.run(approver, erp, "book_repair", done)
    erp.execute(fleet.SERVICES, "write", [made], {"state": "done"})
    with pytest.raises(RuntimeError, match="or it is done"):
        fleet.run(approver, erp, "book_repair", done | {"key": uuid.uuid4().hex})
    told = {"key": uuid.uuid4().hex, "vehicle": vehicle, "text": "Come.", "driver": "Noor"}
    with pytest.raises(RuntimeError, match="the driver the signer read"):
        fleet.run(approver, erp, "tell_driver", told)
    erp.execute(fleet.VEHICLES, "write", [vehicle], {"active": False})
    try:
        with pytest.raises(RuntimeError, match="car of the fleet"):
            fleet.run(approver, erp, "book_repair", other)
    finally:
        erp.execute(fleet.VEHICLES, "write", [vehicle], {"active": True})
        erp.execute(fleet.SERVICES, "write", [made], {"state": "cancelled"})


@pytest.mark.stack
def test_a_car_without_a_driver_or_notes_is_read_with_the_others(erp: odoo.Odoo) -> None:
    vehicle = car(erp)
    [was] = erp.execute(fleet.VEHICLES, "read", [vehicle], ["driver_id", "description"])
    erp.execute(fleet.VEHICLES, "write", [vehicle], {"driver_id": False, "description": False})
    try:
        cars = {c["car"]: c for c in fleet.cars(identities.as_persona("fleet-manager"))}
    finally:
        back = {"driver_id": was["driver_id"][0], "description": was["description"]}
        erp.execute(fleet.VEHICLES, "write", [vehicle], back)
    assert len(cars) == 10
    assert (cars["CAR-02"]["driver"], cars["CAR-02"]["notes"]) == (None, "gasoline, ")


@pytest.mark.stack
def test_every_part_offered_can_be_ordered(erp: odoo.Odoo, approver: odoo.Odoo) -> None:
    part = identities.action(erp, "part_starter_motor")
    [was] = erp.execute("product.product", "read", [part], [fleet.HOURS])
    erp.execute("product.product", "write", [part], {fleet.HOURS: 0})
    try:
        assert {p["part"] for p in fleet.parts(approver)} <= set(fleet.ids(approver))
    finally:
        erp.execute("product.product", "write", [part], {fleet.HOURS: was[fleet.HOURS]})


@pytest.mark.stack
def test_a_delivered_part_is_kept_for_the_car_that_waits_for_it_and_a_fitted_one_is_gone(
    erp: odoo.Odoo, approver: odoo.Odoo
) -> None:
    def left() -> int:
        return {p["part"]: p["in_stock"] for p in fleet.parts(approver)}["front door mirror"]

    part = identities.action(erp, "part_door_mirror")
    run = uuid.uuid4().hex
    waits = booking(erp, key=f"{run}:0", recall=False, part=part)
    shelf = booking(erp, key=f"{run}:1", recall=False, part=part, takes=part)
    shelf |= {"vehicle": car(erp, "car_01")}
    made = [fleet.run(approver, erp, "book_repair", waits)]
    try:
        # The plan's own waiting repair leaves the one on the shelf to its other repair.
        made.append(fleet.run(approver, erp, "book_repair", shelf))
        fleet.run(approver, erp, "undo_step", {"key": shelf["key"]})
        assert left() == 0
        other = shelf | {"key": uuid.uuid4().hex}
        with pytest.raises(RuntimeError, match="takes the last"):
            fleet.run(approver, erp, "book_repair", other)
        erp.execute(fleet.SERVICES, "write", made[:1], {"state": "done"})
        assert left() == 0
    finally:
        erp.execute(fleet.SERVICES, "write", made, {"state": "cancelled"})
    assert left() == 1


@pytest.mark.stack
def test_a_repair_takes_its_part_off_the_shelf_until_it_is_undone(
    erp: odoo.Odoo, approver: odoo.Odoo
) -> None:
    def left() -> int:
        return {p["part"]: p["in_stock"] for p in fleet.parts(approver)}["cabin blower motor"]

    part = identities.action(erp, "part_blower_motor")
    takes = {"recall": False, "part": part, "takes": part}
    first, second, third = (booking(erp, **takes) for _ in range(3))
    made = fleet.run(approver, erp, "book_repair", first)
    assert left() == 0 and fleet.run(approver, erp, "book_repair", first) == made
    fleet.run(approver, erp, "undo_step", {"key": first["key"]})
    assert left() == 1
    made = fleet.run(approver, erp, "book_repair", second)
    try:
        erp.execute(fleet.SERVICES, "write", [made], {"state": "running"})
        assert left() == 0
        third |= {"vehicle": car(erp, "car_01")}
        with pytest.raises(RuntimeError, match="takes the last"):
            fleet.run(approver, erp, "book_repair", third)
    finally:
        erp.execute(fleet.SERVICES, "write", [made], {"state": "cancelled"})
