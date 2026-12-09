"""The ERP users of the personas that hold a ledger grant, with the ERP rights their grants map to.

`create` makes the rights and users (`python -m workflow.erp.odoo` runs it) and refuses a persona
whose grants conflict; `held` reads the rights back as grants, for the conflicting-pair check;
`post` is how an approver posts an entry someone else entered."""

import hashlib
import hmac
import os
from typing import Any

from access.review import Grant, conflicts, load_catalogues
from workflow.erp.odoo import Odoo

ENTITY = "chicago"
MODULE = "ledger_lab"
READ = "account.group_account_readonly"
DRAFT, POST = f"{MODULE}.draft_entries", f"{MODULE}.post_entries"
POSTING_ACTION = f"{MODULE}.post_approved"
# Odoo lets anyone who may post also enter entries and pay vendors, so the approver gets no
# Odoo posting group: it runs this action, which posts as the system.
POSTING = """\
if records.filtered(lambda m: m.create_uid == env.user or m.move_type != 'entry'):
    raise UserError('An approver posts journal entries someone else entered.')
records.sudo().action_post()
"""
# Covers a write of the state and a draft set to post itself by the scheduler.
OUT_OF_DRAFT = f"""\
if records.filtered(lambda m: m.state != 'draft' or m.auto_post != 'no') \\
        and not env.user.has_group('{POST}'):
    raise UserError('Only the posting action takes an entry out of draft.')
"""


def password(login: str) -> str:
    """Derived from the admin's, so the stack keeps one secret for the ERP's users."""
    key = os.environ["LEDGER_LAB_ERP_ADMIN_PASSWORD"].encode()
    return hmac.new(key, login.encode(), hashlib.sha256).hexdigest()


def as_persona(persona: str) -> Odoo:
    return Odoo(persona, password(persona))


def ref(erp: Odoo, xmlid: str) -> int:
    return erp.execute("ir.model.data", "check_object_reference", *xmlid.split("."))[1]


def post(approver: Odoo, action: int, moves: list[int]) -> None:
    """Runs the posting action, whose id (`ref(admin, POSTING_ACTION)`) the approver cannot read."""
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


def ensure(erp: Odoo, name: str, model: str, values: dict[str, Any]) -> int:
    domain = [("module", "=", MODULE), ("name", "=", name)]
    if found := erp.execute("ir.model.data", "search_read", domain, fields=["res_id"]):
        return found[0]["res_id"]
    record = erp.execute(model, "create", values)
    named = {"module": MODULE, "name": name, "model": model, "res_id": record}
    erp.execute("ir.model.data", "create", named)
    return record


def rights(erp: Odoo) -> dict[str, int]:
    """The ERP group each ledger access maps to, with the rules that hold drafts and posting."""
    automation = [("name", "=", "base_automation"), ("state", "!=", "installed")]
    if modules := erp.execute("ir.module.module", "search", automation):
        erp.execute("ir.module.module", "button_immediate_install", modules)
    read = ref(erp, READ)
    [move] = erp.execute("ir.model", "search", [("model", "=", "account.move")])
    [line] = erp.execute("ir.model", "search", [("model", "=", "account.move.line")])
    edit = {"perm_read": True, "perm_write": True, "perm_create": True, "perm_unlink": False}
    access = [(0, 0, {"name": DRAFT, "model_id": m, **edit}) for m in (move, line)]
    draft = ensure(
        erp,
        "draft_entries",
        "res.groups",
        {"name": "Ledger lab: draft entries", "implied_ids": [(4, read)], "model_access": access},
    )
    approve = ensure(
        erp,
        "post_entries",
        "res.groups",
        {"name": "Ledger lab: post entries", "implied_ids": [(4, read)]},
    )
    # The proposer changes only its own draft journal entries and their lines.
    own = "[('{0}state', '=', 'draft'), ('{0}move_type', '=', 'entry'), "
    own += "('{0}create_uid', '=', user.id)]"
    for name, model, prefix in (("own_drafts", move, ""), ("own_draft_lines", line, "move_id.")):
        rule = {"name": name, "model_id": model, "domain_force": own.format(prefix)}
        ensure(erp, name, "ir.rule", rule | {"perm_read": False, "groups": [(6, 0, [draft])]})
    fields = [("model_id", "=", move), ("name", "in", ["state", "auto_post"])]
    guard = {"name": "out of draft", "model_id": move, "state": "code", "code": OUT_OF_DRAFT}
    ensure(
        erp,
        "out_of_draft",
        "base.automation",
        {
            "name": "Only the posting action takes an entry out of draft",
            "model_id": move,
            "trigger": "on_create_or_write",
            "trigger_field_ids": [(6, 0, erp.execute("ir.model.fields", "search", fields))],
            "action_server_ids": [(0, 0, guard)],
        },
    )
    posting = {"name": "Post approved entries", "model_id": move, "state": "code", "code": POSTING}
    ensure(erp, "post_approved", "ir.actions.server", posting | {"groups_id": [(6, 0, [approve])]})
    return {"read": read, "draft": draft, "post": approve}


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
    mapped = {"read": ref(erp, READ), "draft": ref(erp, DRAFT), "post": ref(erp, POST)}
    domain = [("share", "=", False)]
    users = erp.execute("res.users", "search_read", domain, fields=["login", "groups_id"])
    return {
        u["login"]: tuple(
            Grant("ledger", ENTITY, a) for a, g in mapped.items() if g in u["groups_id"]
        )
        for u in users
    }
