"""The ERP users of the personas that hold a ledger grant, with the ERP rights their grants map to.

`create` makes them (`python -m workflow.erp.odoo` runs it), refusing a persona whose grants
conflict; `held` reads the rights back as grants for the conflicting-pair check. `draft` and
`post` are the proposer's and the approver's only ways to change the books."""

import hashlib
import hmac
import os
from collections.abc import Mapping
from typing import Any

from access.review import Grant, conflicts, load_catalogues
from workflow.erp.odoo import Odoo

ENTITY = "chicago"
MODULE = "ledger_lab"
READ = "account.group_account_readonly"
# Odoo's own rights let whoever edits an entry also post it, and whoever posts also pay vendors.
# So neither user may write the books: each runs one action, which writes as the system.
DRAFT_CODE = """\
entry = env.context.get('entry') or {}
lines = entry.get('lines') or []
if set(entry) - {'journal_id', 'date', 'ref', 'lines'} \\
        or any(set(line) - {'account_id', 'name', 'debit', 'credit'} for line in lines):
    raise UserError('A draft holds a journal, a date, a reference and lines only.')
values = {k: v for k, v in entry.items() if k != 'lines'}
values |= {'move_type': 'entry', 'line_ids': [(0, 0, line) for line in lines]}
move = env['account.move'].sudo().create(values)
action = {'type': 'ir.actions.act_window_close', 'res_id': move.id}
"""
POST_CODE = """\
if records.filtered(lambda m: m.create_uid == env.user or m.move_type != 'entry'):
    raise UserError('An approver posts journal entries someone else entered.')
records.sudo().action_post()
"""
# access: (group, action, its code)
RIGHTS = {
    "draft": (f"{MODULE}.draft_entries", f"{MODULE}.draft_entry", DRAFT_CODE),
    "post": (f"{MODULE}.post_entries", f"{MODULE}.post_entries_action", POST_CODE),
}


def password(login: str) -> str:
    """Derived from the admin's, so the stack keeps one secret for the ERP's users."""
    key = os.environ["LEDGER_LAB_ERP_ADMIN_PASSWORD"].encode()
    return hmac.new(key, login.encode(), hashlib.sha256).hexdigest()


def as_persona(persona: str) -> Odoo:
    return Odoo(persona, password(persona))


def ref(erp: Odoo, xmlid: str) -> int:
    return erp.execute("ir.model.data", "check_object_reference", *xmlid.split("."))[1]


def action(admin: Odoo, access: str) -> int:
    """The id of the draft or post action, which its own users cannot read."""
    return ref(admin, RIGHTS[access][1])


def draft(proposer: Odoo, action: int, entry: Mapping[str, Any]) -> int:
    """Drafts a journal entry (`journal_id`, `date`, `ref`, `lines`) and returns its id."""
    context = {"active_model": "account.move", "entry": dict(entry)}
    return proposer.execute("ir.actions.server", "run", [action], context=context)["res_id"]


def post(approver: Odoo, action: int, moves: list[int]) -> None:
    context = {"active_model": "account.move", "active_ids": moves}
    approver.execute("ir.actions.server", "run", [action], context=context)


def ledger_grants() -> dict[str, tuple[Grant, ...]]:
    found: dict[str, list[Grant]] = {}
    for g in load_catalogues()["access"]["grants"]:
        if g["product"] == "ledger" and g.get("entity") == ENTITY:
            found.setdefault(g["persona"], []).append(Grant("ledger", ENTITY, g["access"]))
    return {persona: tuple(held) for persona, held in found.items()}


def conflicting(grants: tuple[Grant, ...]) -> list[str]:
    return [c.rule for c in conflicts(grants, load_catalogues()["review"]["conflicts"])]


def ensure(erp: Odoo, xmlid: str, model: str, values: dict[str, Any]) -> int:
    domain = [("module", "=", MODULE), ("name", "=", xmlid.split(".")[1])]
    if found := erp.execute("ir.model.data", "search_read", domain, fields=["res_id"]):
        return found[0]["res_id"]
    record = erp.execute(model, "create", values)
    named = {"module": MODULE, "name": xmlid.split(".")[1], "model": model, "res_id": record}
    erp.execute("ir.model.data", "create", named)
    return record


def rights(erp: Odoo) -> dict[str, int]:
    """The ERP group each ledger access maps to; the draft and post groups only run an action."""
    mapped = {"read": ref(erp, READ)}
    [move] = erp.execute("ir.model", "search", [("model", "=", "account.move")])
    for access, (group, run, code) in RIGHTS.items():
        name = f"Ledger lab: {access} entries"
        values = {"name": name, "implied_ids": [(4, mapped["read"])]}
        mapped[access] = ensure(erp, group, "res.groups", values)
        values = {"name": name, "model_id": move, "state": "code", "code": code}
        ensure(erp, run, "ir.actions.server", values | {"groups_id": [(6, 0, [mapped[access]])]})
    return mapped


def create(erp: Odoo) -> None:
    mapped = rights(erp)
    for persona, grants in ledger_grants().items():
        if clash := conflicting(grants):
            raise PermissionError(f"{persona} would hold conflicting duties: {clash}")
        user = {
            "name": persona,
            "password": password(persona),
            "groups_id": [(6, 0, [mapped[g.access] for g in grants])],
        }
        if found := erp.execute("res.users", "search", [("login", "=", persona)]):
            erp.execute("res.users", "write", found, user)
        else:
            erp.execute("res.users", "create", {"login": persona, **user})


def held(erp: Odoo) -> dict[str, tuple[Grant, ...]]:
    """Each ERP user's ledger rights as grants, implied groups included."""
    mapped = {"read": ref(erp, READ)} | {a: ref(erp, r[0]) for a, r in RIGHTS.items()}
    domain = [("share", "=", False)]
    users = erp.execute("res.users", "search_read", domain, fields=["login", "groups_id"])
    return {
        u["login"]: tuple(
            Grant("ledger", ENTITY, a) for a, g in mapped.items() if g in u["groups_id"]
        )
        for u in users
    }
