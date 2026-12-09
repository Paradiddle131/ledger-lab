"""The ERP users of the personas that hold a ledger grant, with the ERP rights their grants map to.

`create` makes them (`workflow.erp.odoo.setup` calls it) and refuses a persona whose grants
conflict; `held` reads the rights back as grants, for the access review's conflicting-pair check."""

import hashlib
import hmac
import os
from typing import Any

from access.review import Grant, conflicts, load_catalogues
from workflow.erp.odoo import Odoo

ENTITY = "chicago"
DRAFTER = "Ledger lab: draft entries"
READER, POSTER = "account.group_account_readonly", "account.group_account_invoice"
# Posting is a method, but a user who may edit drafts could also write the state itself.
REFUSE_POSTING = f"""\
if records.filtered(lambda m: m.state == 'posted') and not env.user.has_group('{POSTER}'):
    raise UserError('Only an approver posts an entry.')
"""


def password(login: str) -> str:
    """Derived from the admin's, so the stack keeps one secret for the ERP's users."""
    key = os.environ["LEDGER_LAB_ERP_ADMIN_PASSWORD"].encode()
    return hmac.new(key, login.encode(), hashlib.sha256).hexdigest()


def as_persona(persona: str) -> Odoo:
    return Odoo(persona, password(persona))


def ledger_grants() -> dict[str, tuple[Grant, ...]]:
    found: dict[str, list[Grant]] = {}
    for g in load_catalogues()["access"]["grants"]:
        if g["product"] == "ledger" and g.get("entity") == ENTITY:
            found.setdefault(g["persona"], []).append(Grant("ledger", ENTITY, g["access"]))
    return {persona: tuple(held) for persona, held in found.items()}


def conflicting(grants: tuple[Grant, ...]) -> list[str]:
    return [c.rule for c in conflicts(grants, load_catalogues()["review"]["conflicts"])]


def xmlid(erp: Odoo, ref: str) -> int:
    module, name = ref.split(".")
    domain = [("module", "=", module), ("name", "=", name)]
    [row] = erp.execute("ir.model.data", "search_read", domain, fields=["res_id"])
    return row["res_id"]


def groups(erp: Odoo) -> dict[str, int]:
    """The ERP group each ledger access maps to; the draft-only one is made here."""
    found = {"read": xmlid(erp, READER), "post": xmlid(erp, POSTER)}
    if drafter := erp.execute("res.groups", "search", [("name", "=", DRAFTER)]):
        return found | {"draft": drafter[0]}
    automation = [("name", "=", "base_automation"), ("state", "!=", "installed")]
    if modules := erp.execute("ir.module.module", "search", automation):
        erp.execute("ir.module.module", "button_immediate_install", modules)
    [move] = erp.execute("ir.model", "search", [("model", "=", "account.move")])
    [line] = erp.execute("ir.model", "search", [("model", "=", "account.move.line")])
    state = erp.execute(
        "ir.model.fields", "search", [("model_id", "=", move), ("name", "=", "state")]
    )
    rights = {"perm_read": True, "perm_write": True, "perm_create": True, "perm_unlink": False}
    group = {
        "name": DRAFTER,
        "implied_ids": [(4, found["read"])],
        "model_access": [(0, 0, {"name": DRAFTER, "model_id": m, **rights}) for m in (move, line)],
    }
    refuse = {"name": "refuse posting", "model_id": move, "state": "code", "code": REFUSE_POSTING}
    automation_rule: dict[str, Any] = {
        "name": "Only an approver posts an entry",
        "model_id": move,
        "trigger": "on_create_or_write",
        "trigger_field_ids": [(6, 0, state)],
        "action_server_ids": [(0, 0, refuse)],
    }
    erp.execute("base.automation", "create", automation_rule)
    return found | {"draft": erp.execute("res.groups", "create", group)}


def create(erp: Odoo) -> None:
    mapped = groups(erp)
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
    """Each ERP user's ledger rights as grants, the ones its groups imply included."""
    mapped = groups(erp)
    users = erp.execute("res.users", "search_read", [("share", "=", False)], fields=["login"])
    found = {}
    for user in users:
        member = [("id", "=", user["id"])]
        rights = [
            a
            for a, g in mapped.items()
            if erp.execute("res.users", "search_count", [*member, ("groups_id", "in", g)])
        ]
        found[user["login"]] = tuple(Grant("ledger", ENTITY, a) for a in rights)
    return found
