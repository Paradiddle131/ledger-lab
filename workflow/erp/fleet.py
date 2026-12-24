"""The repair desk's side of the ERP: an invented fleet, who reads it, and what a signed plan may
do there (book, move or cancel a repair, order a part, tell the driver, undo).

The reader's group changes no record of the fleet; the approver's also runs the actions, each
once per `key`. The desk reads `cars` and `parts`."""

import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import yaml

from workflow.erp.identities import MODULE, action, ensure, ref
from workflow.erp.odoo import Odoo

SEED = Path(__file__).with_name("fleet.yaml")
VEHICLES, SERVICES = "fleet.vehicle", "fleet.vehicle.log.services"
READABLE = (
    VEHICLES,
    "fleet.vehicle.model",
    "fleet.vehicle.model.brand",
    SERVICES,
    "fleet.service.type",
    "product.product",
    "product.template",
    "product.supplierinfo",
    "stock.quant",
    "stock.location",
    "ir.actions.server",
)
RECALL, WORKSHOP = "service_recall", "service_workshop"
# Fields of our own, on a part and on a booking; Odoo wants the prefix.
HOURS, TAKES, PART = "x_labour_hours", "x_takes_part", "x_part"
# A line for each step that moved or cancelled the booking: its key, the day before and, once put
# back, `undone`. No line is dropped, so a stopped plan sees that another one was here.
CHANGES = "x_changes"
OPEN = ("state", "in", ["new", "running"])
# Each holds one of its part: a waiting one takes what is delivered, and fitting moves no stock.
HOLDING = [(PART, "!=", False), ("state", "!=", "cancelled")]
# Every action runs this first. A step's key names the record it made, so a repeat returns that
# one. The write makes an overlapping run fail to serialize, and Odoo then repeats it.
STEP_CODE = """\
step = env.context.get('step') or {{}}
if sorted(step) != {fields} or not step.get('key'):
    raise UserError('A step holds a key and its fields only.')
group = env.ref('ledger_lab.carry_out_repairs').id
env.cr.execute('UPDATE res_groups SET write_date = write_date WHERE id = %s', [group])
run = step['key'].rsplit(':', 1)[0] + ':'
ours = ['|', '&', ('notes', '=like', run + '%'), ('create_uid', '=', env.uid)]
ours += [('x_changes', 'like', run)]
made = env['fleet.vehicle.log.services'].sudo().search(ours)
for booking in made:
    last = (booking.x_changes or '').split('\\n')[-1]
    if booking.write_uid.id != env.uid or last and not last.startswith(run):
        raise UserError('Someone else changed a booking of this plan, so a person settles it.')
"""
BOOK_CODE = """\
bookings = env['fleet.vehicle.log.services'].sudo()
booking = bookings.search([('notes', '=', step['key']), ('create_uid', '=', env.uid)], limit=1)
if not booking:
    run = step['key'].rsplit(':', 1)[0]
    vehicle = env['fleet.vehicle'].sudo().browse(step['vehicle']).exists()
    if not vehicle.active:
        raise UserError('A booking is for a car of the fleet.')
    states = ['new', 'running'] + (['done'] if step['recall'] else [])
    same = [('vehicle_id', '=', vehicle.id), ('state', 'in', states)]
    if step['recall']:
        same += [('inv_ref', '=', step['recall'])]
    elif step['part']:
        same += [('x_part', '=', step['part'])]
    else:
        same += [('inv_ref', '=', False), ('x_part', '=', False)]
        same += [('description', '=', step['work'])]
    if bookings.search([*same, ('notes', 'not like', run)]):
        raise UserError('This car is already booked for that, or it is done.')
    if step['takes']:
        part = env['product.product'].sudo().browse(step['takes'])
        held = [('x_part', '=', part.id), ('state', '!=', 'cancelled')]
        # Not this plan's own that wait for its order.
        held += ['|', ('x_takes_part', '!=', False), ('notes', 'not like', run)]
        if part.qty_available <= bookings.search_count(held):
            raise UserError('Another repair takes the last of this part.')
    kind = 'ledger_lab.service_recall' if step['recall'] else 'ledger_lab.service_workshop'
    booking = bookings.create({
        'vehicle_id': vehicle.id, 'date': step['date'], 'description': step['work'],
        'inv_ref': step['recall'], 'notes': step['key'], 'service_type_id': env.ref(kind).id,
        'x_takes_part': step['takes'], 'x_part': step['part'],
    })
if booking.state == 'cancelled':
    raise UserError('This step was undone.')
action = {'type': 'ir.actions.act_window_close', 'res_id': booking.id}
"""
ORDER_CODE = """\
orders = env['purchase.order'].sudo()
order = orders.search([('origin', '=', step['key']), ('create_uid', '=', env.uid)], limit=1)
if not order:
    part = env['product.product'].sudo().browse(step['part']).exists()
    seller = part.seller_ids[:1]
    if not seller or step['quantity'] not in range(1, 11) or step['price'] != seller.price:
        raise UserError('An order is for one to ten of a part a supplier sells at that price.')
    line = {'product_id': part.id, 'product_qty': step['quantity'], 'price_unit': seller.price}
    order = orders.create({
        'partner_id': seller.partner_id.id, 'origin': step['key'], 'order_line': [(0, 0, line)],
    })
    order.button_confirm()
if order.state == 'cancel':
    raise UserError('This step was undone.')
action = {'type': 'ir.actions.act_window_close', 'res_id': order.id}
"""
CHANGE_CODE = """\
booking = env['fleet.vehicle.log.services'].sudo().browse(step['booking']).exists()
before = booking.x_changes or ''
if step['key'] + ' ' not in before:
    if booking.state != 'new' or booking.vehicle_id.id != step['vehicle']:
        raise UserError('Only a booking of the car that has not started is changed.')
    if str(booking.date or '') != (step['was'] or ''):
        raise UserError('This booking is not on the day the signer read.')
    change = {'date': step['date']} if step['date'] else {'state': 'cancelled'}
    change['x_changes'] = before + '\\n' + step['key'] + ' ' + str(booking.date or '')
    booking.write(change)
elif before.endswith(' undone'):
    raise UserError('This step was undone.')
action = {'type': 'ir.actions.act_window_close', 'res_id': booking.id}
"""
TELL_CODE = """\
messages = env['mail.message'].sudo()
told = messages.search([('subject', '=', step['key']), ('create_uid', '=', env.uid)], limit=1)
if not told:
    vehicle = env['fleet.vehicle'].sudo().browse(step['vehicle']).exists()
    if not vehicle.driver_id or vehicle.driver_id.name != step['driver']:
        raise UserError('A message goes to the driver the signer read.')
    for booking in made.filtered(lambda b: b.inv_ref and b.state != 'cancelled'):
        about = [('vehicle_id', '=', booking.vehicle_id.id), ('inv_ref', '=', booking.inv_ref)]
        if made.search([*about, ('state', '=', 'done')], limit=1):
            raise UserError('A recall of this plan is already done.')
    told = vehicle.message_post(
        body=step['text'], subject=step['key'], partner_ids=vehicle.driver_id.ids
    )
action = {'type': 'ir.actions.act_window_close', 'res_id': told.id}
"""
# A message cannot be taken back, so a plan sends it last and is not undone after it.
UNDO_CODE = """\
told = [('subject', '=like', step['key'].rsplit(':', 1)[0] + ':%'), ('create_uid', '=', env.uid)]
if env['mail.message'].sudo().search(told, limit=1):
    raise UserError('A driver was told of this plan, so a person settles it.')
mine = [('create_uid', '=', env.uid)]
bookings = env['fleet.vehicle.log.services'].sudo().search([('notes', '=', step['key'])] + mine)
bookings.write({'state': 'cancelled'})
env['purchase.order'].sudo().search([('origin', '=', step['key'])] + mine).button_cancel()
services = env['fleet.vehicle.log.services'].sudo()
for changed in services.search([('x_changes', 'like', step['key'] + ' ')]):
    day = changed.x_changes.rpartition(step['key'] + ' ')[2]
    if not day.endswith(' undone'):
        back = changed.x_changes + ' undone'
        changed.write({'state': 'new', 'date': day or False, 'x_changes': back})
"""
# action: (its step's fields, its code)
ACTIONS = {
    "book_repair": (["key", "vehicle", "date", "recall", "work", "part", "takes"], BOOK_CODE),
    "order_part": (["key", "part", "quantity", "price"], ORDER_CODE),
    "change_booking": (["key", "vehicle", "booking", "was", "date"], CHANGE_CODE),
    "tell_driver": (["key", "vehicle", "driver", "text"], TELL_CODE),
    "undo_step": (["key"], UNDO_CODE),
}


def model(erp: Odoo, name: str) -> int:
    return erp.execute("ir.model", "search", [("model", "=", name)])[0]


def rights(erp: Odoo) -> dict[str, int]:
    """The ERP group each access to the fleet maps to."""
    # Odoo's internal users change stock. Its portal users change and message what they follow,
    # so here that group reads currencies only.
    portal = ref(erp, "base.group_portal")
    granted = [("group_id", "=", portal), ("model_id.model", "!=", "res.currency")]
    rows = erp.execute("ir.model.access", "search", granted)
    erp.execute("ir.model.access", "write", rows, {"active": False})
    read = {"name": "Ledger lab: read the fleet", "implied_ids": [(6, 0, [portal])]}
    mapped = {"read": ensure(erp, f"{MODULE}.read_fleet", "res.groups", read)}
    for name in READABLE:
        xmlid = f"{MODULE}.read_{name.replace('.', '_')}"
        values = {"name": xmlid, "model_id": model(erp, name), "group_id": mapped["read"]}
        ensure(erp, xmlid, "ir.model.access", values | {"perm_read": True})
    post = {"name": "Ledger lab: carry out repairs", "implied_ids": [(4, mapped["read"])]}
    mapped["post"] = ensure(erp, f"{MODULE}.carry_out_repairs", "res.groups", post)
    vehicle = model(erp, VEHICLES)
    for name, (fields, code) in ACTIONS.items():
        code = STEP_CODE.format(fields=sorted(fields)) + code
        values = {"name": name, "model_id": vehicle, "state": "code", "code": code}
        values |= {"groups_id": [(6, 0, [mapped["post"]])]}
        ensure(erp, f"{MODULE}.{name}", "ir.actions.server", values)
    return mapped


def seed(erp: Odoo) -> None:
    """Loads the invented fleet and parts; a part's stock is counted only when it holds none."""
    fleet = yaml.safe_load(SEED.read_text(encoding="utf-8"))

    def put(name: str, kind: str, values: dict[str, Any]) -> int:
        return ensure(erp, f"{MODULE}.{name}", kind, values)

    recall = put(RECALL, "fleet.service.type", {"name": "Recall", "category": "service"})
    put(WORKSHOP, "fleet.service.type", {"name": "Workshop", "category": "service"})
    for car in fleet["cars"]:
        make, name = car["make"], f"{car['make']} {car['model']}".lower().replace(" ", "_")
        brand = ref(erp, f"fleet.brand_{make.lower()}")
        kind = {"name": car["model"], "brand_id": brand, "vehicle_type": "car"}
        driver = put(f"driver_{car['driver'].lower()}", "res.partner", {"name": car["driver"]})
        values = {
            "model_id": put(f"model_{name}", "fleet.vehicle.model", kind),
            "driver_id": driver,
            "model_year": str(car["year"]),
            "color": car["colour"],
            "fuel_type": car["fuel"],
            "license_plate": car["id"],
            "description": car["notes"],
        }
        xmlid = car["id"].lower().replace("-", "_")
        vehicle = put(xmlid, VEHICLES, values)
        for campaign in car.get("recalls_done", []):
            done = {"vehicle_id": vehicle, "service_type_id": recall, "state": "done"}
            done |= {"inv_ref": campaign, "description": f"Recall {campaign}"}
            put(f"{xmlid}_{campaign.lower()}", SERVICES, done)
    supplier = put("parts_supplier", "res.partner", {"name": fleet["supplier"]})
    warehouse = erp.execute("stock.warehouse", "search_read", [], ["lot_stock_id"], limit=1)
    shelf = warehouse[0]["lot_stock_id"][0]
    hours = {"name": HOURS, "field_description": "Labour hours", "ttype": "float"}
    takes = {"name": TAKES, "field_description": "Shelf part it takes", "ttype": "many2one"}
    takes |= {"relation": "product.product"}
    needs = takes | {"name": PART, "field_description": "Part it needs"}
    changes = {"name": CHANGES, "field_description": "Moved or cancelled by", "ttype": "text"}
    ours = [("product.template", hours), *((SERVICES, field) for field in (takes, needs, changes))]
    for holder, field in ours:
        if not erp.execute("ir.model.fields", "search", [("name", "=", field["name"])]):
            held_by = {"model_id": model(erp, holder)}
            erp.execute("ir.model.fields", "create", field | held_by)
    for part in fleet["parts"]:
        values = {"name": part["name"], "is_storable": True, "standard_price": part["price"]}
        values |= {HOURS: part["labour_hours"]}
        product = put(part["id"], "product.product", values)
        [held] = erp.execute("product.product", "read", [product], ["product_tmpl_id"])
        price = {"partner_id": supplier, "product_tmpl_id": held["product_tmpl_id"][0]}
        price |= {"price": part["price"], "delay": part["lead_days"]}
        put(f"{part['id']}_price", "product.supplierinfo", price)
        where = [("product_id", "=", product), ("location_id", "=", shelf)]
        if part["in_stock"] and not erp.execute("stock.quant", "search", where):
            count = {"product_id": product, "location_id": shelf}
            quant = erp.execute(
                "stock.quant", "create", count | {"inventory_quantity": part["in_stock"]}
            )
            erp.execute("stock.quant", "action_apply_inventory", [quant])


def create(erp: Odoo) -> dict[str, int]:
    seed(erp)
    return rights(erp)


def cars(reader: Odoo) -> list[dict[str, Any]]:
    """The fleet, its makes and models spelled as the recalls spell them, and each car's open
    bookings."""
    done: dict[int, list[str]] = {}
    recalls = [("state", "=", "done"), ("inv_ref", "!=", False)]
    for service in reader.execute(SERVICES, "search_read", recalls, ["vehicle_id", "inv_ref"]):
        done.setdefault(service["vehicle_id"][0], []).append(service["inv_ref"])
    booked: dict[int, list[dict[str, Any]]] = {}
    kept = ["vehicle_id", "date", "description", "inv_ref", PART, TAKES, "state", "create_date"]
    for b in reader.execute(SERVICES, "search_read", [OPEN], kept, order="id"):
        entry = {"booking": b["id"], "work": b["description"], "date": b["date"] or None}
        entry |= {"recall": b["inv_ref"] or None, "part": b[PART][1] if b[PART] else None}
        ordered = b["create_date"][:10] if b[PART] and not b[TAKES] else None
        entry |= {"part_ordered": ordered, "started": b["state"] == "running"}
        booked.setdefault(b["vehicle_id"][0], []).append(entry)
    fields = ["license_plate", "brand_id", "model_id", "model_year", "driver_id", "color"]
    fields += ["fuel_type", "description"]
    models = reader.execute("fleet.vehicle.model", "search_read", [], ["name"])
    names = {m["id"]: m["name"].upper() for m in models}
    return [
        {
            "car": c["license_plate"],
            "make": c["brand_id"][1].upper(),
            "model": names[c["model_id"][0]],
            "model_year": int(c["model_year"]),
            "driver": c["driver_id"][1] if c["driver_id"] else None,
            "colour": c["color"],
            "notes": f"{c['fuel_type']}, {re.sub('<[^>]+>', '', c['description'] or '')}",
            "recalls_done": sorted(done.get(c["id"], [])),
            "booked": booked.get(c["id"], []),
        }
        for c in reader.execute(VEHICLES, "search_read", [], fields, order="license_plate")
    ]


def parts(reader: Odoo) -> list[dict[str, Any]]:
    """The parts a supplier sells: price, stock no repair takes, days to arrive, hours to fit."""
    offers = reader.execute(
        "product.supplierinfo", "search_read", [], ["product_tmpl_id", "price", "delay"]
    )
    offer = {o["product_tmpl_id"][0]: o for o in offers}
    sold = [("product_tmpl_id", "in", list(offer))]
    fields = ["name", "product_tmpl_id", HOURS]
    products = reader.execute("product.product", "search_read", sold, fields, order="name")
    shelf = [
        ("product_id", "in", [p["id"] for p in products]),
        ("location_id.usage", "=", "internal"),
    ]
    stock: dict[int, int] = {}
    for quant in reader.execute("stock.quant", "search_read", shelf, ["product_id", "quantity"]):
        held = quant["product_id"][0]
        stock[held] = stock.get(held, 0) + int(quant["quantity"])
    for booking in reader.execute(SERVICES, "search_read", HOLDING, [PART]):
        stock[booking[PART][0]] = stock.get(booking[PART][0], 0) - 1
    return [
        {
            "part": p["name"],
            "unit_cost": offer[p["product_tmpl_id"][0]]["price"],
            "in_stock": max(0, stock.get(p["id"], 0)),
            "lead_days": offer[p["product_tmpl_id"][0]]["delay"],
            "labour_hours": p[HOURS],
        }
        for p in products
    ]


def ids(reader: Odoo) -> dict[str, int]:
    vehicles = reader.execute(VEHICLES, "search_read", [], ["license_plate"])
    products = reader.execute("product.product", "search_read", [], ["name"])
    found = {v["license_plate"]: v["id"] for v in vehicles}
    return found | {p["name"]: p["id"] for p in products}


def begun(reader: Odoo, run: str) -> bool:
    """Whether the run booked, moved or cancelled a repair."""
    ours = ["|", ("notes", "=like", f"{run}:%"), (CHANGES, "like", f"{run}:")]
    return bool(reader.execute(SERVICES, "search", ours, limit=1))


def run(approver: Odoo, name: str, step: Mapping[str, Any]) -> Any:
    """Runs one action as the approver and returns the id of the record it made."""
    context = {"active_model": VEHICLES, "step": dict(step)}
    done = approver.execute("ir.actions.server", "run", [action(approver, name)], context=context)
    return done and done.get("res_id")
