"""Repair plans (`workflow/repair_plan.py`) carried out in the ERP once a person signed them.

`quoted` adds the prices, drivers and bookings to sign, `shown` is what the signer reads. `Repairs`
sends messages last; a step the ERP refuses undoes the plan, unless a driver was told: a person
settles that."""

import json
import re
from calendar import month_abbr, month_name
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from datetime import date, timedelta
from operator import itemgetter
from typing import Any

from workflow.approval import Refused
from workflow.engine import Undone
from workflow.erp import fleet
from workflow.erp.odoo import Odoo

LABOUR_RATE, LIMIT = 90, 500
LINK = re.compile(
    r"(?i:https?:|www\.|//)|\b[\w-]+\.(?:[a-z]{2,}|[A-Z]{2,}|[A-Za-z]{2,}/|\d+\.\d+\.\d+)\b"
)
# A day, or a range of model years.
DATES = re.compile(
    r"\b(?:\d{1,2}[-/.]\d{1,2}[-/.]20\d{2}|20\d{2}-\d{2}-\d{2}|(?:19|20)\d{2}\s?[-–/]\s?(?:19|20)\d{2})\b"
)
# Capitals, for "2 may fail" is no day.
MONTH = "|".join(f"{name[:3]}(?:{name[3:]})?" for name in month_name[1:])
DAY = r"(\d{1,2})(?:st|nd|rd|th)?"
# "29 Dec. 2026", but not "29 December. 2022 Explorers".
YEAR = r"(?:(?:,|(?<=[A-Z][a-z]{2})\.)?\s+(20\d{2})\b(?! [A-Z]))?"
SPOKEN = re.compile(rf"\b(?:{DAY}\s+(?:of\s+)?({MONTH}|Sept)|({MONTH}|Sept)\.?\s+{DAY})\b{YEAR}")
ISO = re.compile(r"\b(20\d{2})-(\d{2})-(\d{2})\b")
SOON = timedelta(days=90)
PHONE = re.compile(r"\+?\d(?:[ ()./-]{0,3}\d){6,}")
STEPS = {
    "dealer_recall": "book_repair",
    "workshop": "book_repair",
    "order_part": "order_part",
    "move_booking": "change_booking",
    "cancel_booking": "change_booking",
    "message": "tell_driver",
}
Doc = Mapping[str, Any]
# recall, make, model, year
Covers = Callable[[str, str, str, int], bool]


def of(plan: Doc, action: str) -> list[Doc]:
    return [a for a in plan["actions"] if a["action"] == action]


def quoted(plan: Doc, cars: Sequence[Doc], parts: Sequence[Doc]) -> dict[str, Any]:
    """The plan with its parts' prices and labour and its cars' drivers, recalls done and open
    bookings, as they are today, for the signature to cover."""
    planned = {a["car"] for a in plan["actions"]}
    named = {a.get("part") for a in plan["actions"]}
    kept, read = ("unit_cost", "labour_hours"), ("driver", "recalls_done", "booked")
    return {
        **plan,
        "quote": {p["part"]: {k: p[k] for k in kept} for p in parts if p["part"] in named},
        "read": {c["car"]: {k: c[k] for k in read} for c in cars if c["car"] in planned},
    }


def broken(
    plan: Doc, cars: Sequence[Doc], parts: Sequence[Doc], covers: Covers, today: date
) -> list[str]:
    """Each house rule the plan breaks today."""
    if not plan["actions"]:
        return ["the plan does nothing"]
    fleet_of, stock = {c["car"]: c for c in cars}, {p["part"]: p for p in parts}
    if lost := sorted({a["car"] for a in plan["actions"]} - set(fleet_of)):
        return [f"no car {car} in the fleet" for car in lost]
    if lost := sorted({a.get("part") or "" for a in plan["actions"]} - {"", *stock}):
        return [f"no supplier sells {part!r}" for part in lost]
    found = []
    now = quoted(plan, cars, parts)
    if plan.get("quote") != now["quote"]:
        found.append("the prices are not today's")
    found += [
        f"{car}: its driver, recalls done or bookings changed since, so ask for a new plan"
        for car, read in now["read"].items()
        if plan.get("read", {}).get(car) != read
    ]
    booked = Counter((a["car"], a["recall_id"]) for a in of(plan, "dealer_recall"))
    for (name, recall), times in booked.items():
        car = fleet_of[name]
        if times > 1:
            found.append(f"{name}: recall {recall} is booked {times} times")
        if recall in car["recalls_done"]:
            found.append(f"{name}: recall {recall} is already done")
        if recall in {b["recall"] for b in car["booked"]}:
            found.append(f"{name}: recall {recall} is already booked")
        if not covers(recall, car["make"], car["model"], car["model_year"]):
            found.append(f"{name}: recall {recall} does not cover this car")
    if booked and {r["recall_id"] for r in plan["recalls"]} != {recall for _, recall in booked}:
        found.append("the recalls shown are not the ones booked")
    tomorrow = today + timedelta(days=1)
    for name, part in stock.items():
        jobs = sorted(a["date"] for a in of(plan, "workshop") if a["part"] == name)
        ordered = sum(a["quantity"] for a in of(plan, "order_part") if a["part"] == name)
        if ordered != (missing := max(0, len(jobs) - part["in_stock"])):
            found.append(f"{name}: {ordered} ordered, {missing} missing")
        arrives = (tomorrow + timedelta(days=part["lead_days"])).isoformat()
        if early := [day for day in jobs[part["in_stock"] :] if day < arrives]:
            found.append(f"{name}: a repair on {early[0]} before the part arrives on {arrives}")
    for step in plan["actions"]:
        if (day := step.get("date")) and day < tomorrow.isoformat():
            found.append(f"{step['car']}: a repair on {day}, before tomorrow")
    repairs = Counter((a["car"], a["part"], a["work"]) for a in of(plan, "workshop"))
    for (name, _, work), times in repairs.items():
        if times > 1:
            found.append(f"{name}: {work!r} is booked {times} times")
    for step in of(plan, "workshop"):
        # Without a part, only its words tell a repair.
        wanted = (None, step["part"], None if step["part"] else step["work"])
        for b in fleet_of[step["car"]]["booked"]:
            if wanted == (b["recall"], b["part"], None if b["part"] else b["work"]):
                name = step["part"] or step["work"]
                found.append(f"{step['car']}: {name!r} is already booked for {b['date']}")
    return found + unfit_changes(plan, fleet_of, stock) + unfit_messages(plan, fleet_of, today)


def unfit_changes(plan: Doc, cars: Mapping[str, Doc], stock: Mapping[str, Doc]) -> list[str]:
    found = []
    changes = [a for a in plan["actions"] if STEPS[a["action"]] == "change_booking"]
    times = Counter(a["booking"] for a in changes)
    found += [f"booking {number} is changed {n} times" for number, n in times.items() if n > 1]
    for step in changes:
        name = f"{step['car']}: booking {step['booking']}"
        held = {b["booking"]: b for b in cars[step["car"]]["booked"]}.get(step["booking"])
        if held is None:
            found.append(f"{name} is not an open one of this car")
        elif held["started"]:
            found.append(f"{name} has started, so only a person changes it")
        elif step["action"] == "move_booking":
            if step["date"] == held["date"]:
                found.append(f"{name} is already on {held['date']}")
            if held["part_ordered"]:
                days = 1 + stock.get(held["part"], {"lead_days": 0})["lead_days"]
                arrives = date.fromisoformat(held["part_ordered"]) + timedelta(days=days)
                if step["date"] < arrives.isoformat():
                    found.append(f"{name} waits for a part that arrives on {arrives}")
    return found


def coming_days(text: str, today: date) -> set[str]:
    """Those after `today` that `text` names; without a year, only soon ones."""
    named = [(int(y), int(m), int(d), False) for y, m, d in ISO.findall(text)]
    for day, month, first, second, year in SPOKEN.findall(text):
        number = list(month_abbr).index((month or first)[:3])
        years = [int(year)] if year else [today.year, today.year + 1]
        named += [(y, number, int(day or second), not year) for y in years]
    found = set()
    for year, month, day, guessed in named:
        with suppress(ValueError):
            that = date(year, month, day)
            if today < that and not (guessed and that > today + SOON):
                found.add(that.isoformat())
    return found


def unfit_messages(plan: Doc, cars: Mapping[str, Doc], today: date) -> list[str]:
    found = []
    told = {a["car"] for a in of(plan, "message")}
    planned = ("book_repair", "change_booking")
    booked = {a["car"] for a in plan["actions"] if STEPS[a["action"]] in planned}
    untold = [car for car in sorted(booked - told) if cars[car]["driver"]]
    found += [f"{car}: its driver is not told" for car in untold]
    drivers = {c["driver"] for c in cars.values()} - {None}
    for step in of(plan, "message"):
        car, text = step["car"], step["text"]
        if not cars[car]["driver"]:
            found.append(f"{car}: it has no driver to tell")
        for other in sorted(drivers - {cars[car]["driver"]}):
            if re.search(rf"\b{re.escape(other)}\b", text, re.I):
                found.append(f"{car}: the message names another driver")
        if LINK.search(text) or PHONE.search(DATES.sub("", text)):
            found.append(f"{car}: the message holds a link or a phone number")
        held = {a.get("date") for a in plan["actions"] if a["car"] == car}
        held |= {b["date"] for b in cars[car]["booked"]}
        for day in sorted(coming_days(text, today) - held):
            found.append(f"{car}: the message names {day}, a day nothing is booked on")
    return found


def costs(plan: Doc) -> dict[str, float]:
    """Our own workshop's, per car; a repair without a part of ours has no known cost."""
    quote = plan["quote"].items()
    price = {part: q["unit_cost"] + LABOUR_RATE * q["labour_hours"] for part, q in quote}
    spent: Counter[str] = Counter()
    for step in of(plan, "workshop"):
        if step["part"] is not None:
            spent[step["car"]] += price[step["part"]]
    return dict(spent)


def shown(plan: Doc, cars: Sequence[Doc]) -> str:
    """The plan, then the conversation, newest first. Data values are JSON-quoted: they cannot add
    a line."""
    driver = {c["car"]: c for c in cars}
    lines = []
    recalls = {r["recall_id"]: r for r in plan["recalls"]}
    for step in plan["actions"]:
        car = driver[step["car"]]
        who = car["driver"] or "no driver"
        what = f"{car['car']} ({car['model_year']} {car['make']} {car['model']}, {who})"
        rest = {k: v for k, v in step.items() if k not in ("action", "car")}
        lines.append(f"{step['action']} for {what}: {json.dumps(rest)}")
        if step["action"] == "dealer_recall":
            lines.append(f"  Its defect: {json.dumps(recalls[step['recall_id']]['defect'])}")
        for held in plan["read"][step["car"]]["booked"]:
            if held["booking"] != step.get("booking"):
                continue
            lines.append(f"  Booked now: {json.dumps(held)}")
            if step["action"] == "cancel_booking" and held["part_ordered"]:
                lines.append("  The part ordered for it stays on order")
    for car, cost in costs(plan).items():
        over = f", over the limit of {LIMIT}" if cost > LIMIT else ""
        lines.append(f"Our workshop's cost for {car}: {cost:g}{over}")
    for step in of(plan, "workshop"):
        if step["part"] is None:
            lines.append(f"Our workshop's cost for {step['car']} is not known: no part is named")
    for car, read in plan["read"].items():
        lines += [f"Already booked for {car}: {json.dumps(b)}" for b in read["booked"]]
    warnings = plan.get("warnings")
    if warnings is None:
        lines.append("Open recalls that say not to drive were not checked")
    else:
        lines += [f"Warning: {json.dumps(why)}" for why in warnings]
    held = plan.get("objections")
    if held is None:
        lines.append("The checker did not read this plan")
    else:
        lines += [f"The checker objects: {json.dumps(why)}" for why in held]
        lines += ["The checker has no objection"] * (not held)
    who = plan["requester"]["persona"]
    lines += [
        f"{who} replied {json.dumps(a['reply'])} to {json.dumps(a['question'])}"
        for a in reversed(plan["asked"])
    ]
    lines.append(f"{who} asked first: {json.dumps(plan['request'])}")
    return "\n".join(lines)


def shelved(plan: Doc) -> list[Doc]:
    """The repairs that take a part from the shelf: the first ones, before the ordered parts."""
    found = []
    for part in {a["part"] for a in of(plan, "workshop")} - {None}:
        jobs = sorted(
            (a for a in of(plan, "workshop") if a["part"] == part), key=itemgetter("date")
        )
        ordered = sum(a["quantity"] for a in of(plan, "order_part") if a["part"] == part)
        found += jobs[: len(jobs) - ordered]
    return found


def steps(run: str, plan: Doc, ids: Mapping[str, int]) -> list[tuple[str, dict[str, Any]]]:
    """The ERP's actions with their steps, in the order done."""
    order = list(dict.fromkeys(STEPS.values()))
    found, taking = [], shelved(plan)
    for index, a in enumerate(plan["actions"]):
        step: dict[str, Any] = {"key": f"{run}:{index}"}
        if a["action"] == "order_part":
            step |= {"part": ids[a["part"]], "quantity": a["quantity"]}
            step |= {"price": plan["quote"][a["part"]]["unit_cost"]}
        elif a["action"] == "message":
            step |= {"vehicle": ids[a["car"]], "text": a["text"]}
            step |= {"driver": plan["read"][a["car"]]["driver"]}
        elif "booking" in a:
            step |= {"vehicle": ids[a["car"]], "booking": a["booking"]}
            [was] = [
                b["date"] for b in plan["read"][a["car"]]["booked"] if b["booking"] == a["booking"]
            ]
            step |= {"was": was or False, "date": a.get("date") or False}
        else:
            recall = a.get("recall_id", False)
            work = a.get("work") or f"Recall {recall}"
            step |= {"vehicle": ids[a["car"]], "date": a.get("date") or False}
            part = ids[a["part"]] if a.get("part") else False
            takes = part if any(a is job for job in taking) else False
            step |= {"recall": recall, "work": work, "part": part, "takes": takes}
        found.append((STEPS[a["action"]], step))
    return sorted(found, key=lambda s: order.index(s[0]))


class Repairs:
    """`erp` only finds the actions' ids; the rest is the `approver`'s."""

    def __init__(
        self, erp: Odoo, approver: Odoo, covers: Covers, today: Callable[[], date] = date.today
    ) -> None:
        self.erp, self.approver = erp, approver
        self.covers, self.today = covers, today
        self.signed: dict[str, Doc] = {}

    def check(self, plan: Doc) -> None:
        cars, parts = fleet.cars(self.approver), fleet.parts(self.approver)
        if found := broken(plan, cars, parts, self.covers, self.today()):
            raise Refused("; ".join(found))

    def draft(self, run: str, proposal: Mapping[str, Any]) -> str:
        """Nothing is written before the signature."""
        self.check(proposal)
        return run

    def rebuild(self, asked: Mapping[str, Any], draft: str) -> dict[str, Any]:
        """Refused when a rule breaks today; a plan already begun is finished as signed."""
        if not fleet.begun(self.approver, draft):
            self.check(asked)
        self.signed[draft] = asked
        return dict(asked)

    def post(self, draft: str) -> None:
        """An earlier try may have made any step, so a refusal undoes every one."""
        plan = self.signed[draft]
        planned = steps(draft, plan, fleet.ids(self.approver))
        for name, step in planned:
            try:
                fleet.run(self.approver, self.erp, name, step)
            except RuntimeError as refused:
                for _, made in reversed(planned):
                    fleet.run(self.approver, self.erp, "undo_step", {"key": made["key"]})
                raise Undone(f"the ERP refused {name}: {refused}") from refused
