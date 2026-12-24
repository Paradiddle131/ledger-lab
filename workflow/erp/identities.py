"""The ERP users of the personas that hold a ledger or fleet grant, with their ERP rights.

`create` makes them (`python -m workflow.erp.odoo` runs it), refusing a persona whose grants
conflict; `held` reads the rights as grants for the conflict check. `draft` is the
proposer's only way to change the books; `post` and `merge` are the approver's."""

import hashlib
import hmac
from collections.abc import Mapping
from typing import Any

from access.review import Grant, conflicts, load_catalogues
from workflow.erp import odoo
from workflow.erp.odoo import Odoo

ENTITY = "chicago"
DATABASES = {"ledger": odoo.DATABASE, "fleet": odoo.FLEET}
MODULE = "ledger_lab"
READ = "account.group_account_readonly"
# Odoo's own rights let whoever edits an entry also post it, and whoever posts also pay vendors.
# So neither user may write the books: each runs one action, which writes as the system.
# A draft reads `active` under a lock, since Odoo's login cache can let a revoked user in.
DRAFT_CODE = """\
env.cr.execute('SELECT active FROM res_users WHERE id = %s FOR SHARE', [env.uid])
if not env.cr.fetchone()[0]:
    raise UserError('A revoked user drafts nothing.')
entry = env.context.get('entry') or {}
lines = entry.get('lines') or []
fields = {'account_id', 'partner_id', 'name', 'debit', 'credit'}
if set(entry) - {'journal_id', 'date', 'ref', 'lines'} or any(set(x) - fields for x in lines):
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
# A payment's reversal would carry no ref, so the extract would keep the payment it cancels.
REVERSE_CODE = """\
if records.filtered(
    lambda m: m.state != 'posted' or m.journal_id.type != 'general' or m.reversal_move_ids
):
    raise UserError('An approver reverses posted general entries, each once.')
records.sudo()._reverse_moves(cancel=True)
"""
# Odoo's merge itself refuses more than three partners.
MERGE_CODE = """\
vendors = records.sudo().with_context(active_test=False)
bills = [('move_type', '=', 'in_invoice'), ('partner_id', 'in', vendors.ids)]
billed = env['account.move'].sudo().search(bills).partner_id
companies = env['res.company'].sudo().with_context(active_test=False).search([]).partner_id
unfit = vendors.filtered(lambda p: not p.active or p.user_ids)
if vendors - billed or vendors & companies or unfit:
    raise UserError('A merge takes active vendors with bills, none a user or a company.')
vendors = vendors.sorted('id')
env['base.partner.merge.automatic.wizard'].sudo()._merge(vendors.ids, vendors[0])
"""
# access: (group, {action: (model, its code)})
RIGHTS = {
    "draft": (f"{MODULE}.draft_entries", {f"{MODULE}.draft_entry": ("account.move", DRAFT_CODE)}),
    "post": (
        f"{MODULE}.post_entries",
        {
            f"{MODULE}.post_entries_action": ("account.move", POST_CODE),
            f"{MODULE}.reverse_entries_action": ("account.move", REVERSE_CODE),
            f"{MODULE}.merge_vendors_action": ("res.partner", MERGE_CODE),
        },
    ),
}


def variable(login: str) -> str:
    return f"LEDGER_LAB_ERP_PASSWORD_{login.upper().replace('-', '_')}"


def password(login: str) -> str:
    """The user's own: it logs in as no other."""
    return odoo.setting(variable(login))


def derived(login: str) -> str:
    """What `create` gives the user, each time."""
    key = odoo.setting("LEDGER_LAB_ERP_ADMIN_PASSWORD").encode()
    return hmac.new(key, login.encode(), hashlib.sha256).hexdigest()


def as_persona(persona: str) -> Odoo:
    [database] = {name for p, name in DATABASES.items() if persona in grants(p)} or {odoo.DATABASE}
    return Odoo(persona, password(persona), database)


def ref(erp: Odoo, xmlid: str) -> int:
    return erp.execute("ir.model.data", "check_object_reference", *xmlid.split("."))[1]


def action(admin: Odoo, xmlid: str) -> int:
    """The id of an action, which its own users cannot read."""
    return ref(admin, f"{MODULE}.{xmlid}")


def draft(proposer: Odoo, action: int, entry: Mapping[str, Any]) -> int:
    """Drafts a journal entry (`journal_id`, `date`, `ref`, `lines`) and returns its id."""
    context = {"active_model": "account.move", "entry": dict(entry)}
    return proposer.execute("ir.actions.server", "run", [action], context=context)["res_id"]


def post(approver: Odoo, action: int, moves: list[int]) -> None:
    context = {"active_model": "account.move", "active_ids": moves}
    approver.execute("ir.actions.server", "run", [action], context=context)


def merge(approver: Odoo, action: int, vendors: list[int]) -> None:
    """Merges the vendors into the oldest, their bills and payments included. Odoo deletes the
    others, so a merge cannot be undone."""
    context = {"active_model": "res.partner", "active_ids": vendors}
    approver.execute("ir.actions.server", "run", [action], context=context)


def revoke(admin: Odoo, login: str, since: str) -> dict[int, str]:
    """Deactivates the user and deletes the drafts it entered since then (UTC); returns each such
    entry's state, a deleted draft as `removed`. Deactivating waits for drafts already running."""
    found = [("login", "=", login), ("active", "in", [True, False])]
    [user] = admin.execute("res.users", "search", found)
    admin.execute("res.users", "write", [user], {"active": False})
    entered = [("create_uid", "=", user), ("create_date", ">=", since)]
    moves = admin.execute("account.move", "search_read", entered, ["state"])
    if drafts := [m["id"] for m in moves if m["state"] == "draft"]:
        admin.execute("account.move", "unlink", drafts)
    return {m["id"]: "removed" if m["id"] in drafts else m["state"] for m in moves}


def grants(product: str) -> dict[str, tuple[Grant, ...]]:
    found: dict[str, list[Grant]] = {}
    for g in load_catalogues()["access"]["grants"]:
        if g["product"] == product and g.get("entity") in (None, ENTITY):
            found.setdefault(g["persona"], []).append(Grant(product, g.get("entity"), g["access"]))
    return {persona: tuple(held) for persona, held in found.items()}


def conflicting(grants: tuple[Grant, ...]) -> list[str]:
    return [c.rule for c in conflicts(grants, load_catalogues()["review"]["conflicts"])]


def ensure(erp: Odoo, xmlid: str, model: str, values: dict[str, Any]) -> int:
    domain = [("module", "=", MODULE), ("name", "=", xmlid.split(".")[1])]
    if found := erp.execute("ir.model.data", "search_read", domain, fields=["res_id"]):
        erp.execute(model, "write", [found[0]["res_id"]], values)
        return found[0]["res_id"]
    record = erp.execute(model, "create", values)
    named = {"module": MODULE, "name": xmlid.split(".")[1], "model": model, "res_id": record}
    erp.execute("ir.model.data", "create", named)
    return record


def rights(erp: Odoo) -> dict[str, int]:
    """The ERP group each ledger access maps to; the draft and post groups only run an action."""
    mapped = {"read": ref(erp, READ)}
    for access, (group, actions) in RIGHTS.items():
        name = f"Ledger lab: {access} entries"
        values = {"name": name, "implied_ids": [(4, mapped["read"])]}
        mapped[access] = ensure(erp, group, "res.groups", values)
        for run, (model, code) in actions.items():
            [model_id] = erp.execute("ir.model", "search", [("model", "=", model)])
            values = {"name": run, "model_id": model_id, "state": "code", "code": code}
            values |= {"groups_id": [(6, 0, [mapped[access]])]}
            ensure(erp, run, "ir.actions.server", values)
    return mapped


def create(erp: Odoo, product: str, mapped: Mapping[str, int]) -> dict[str, str]:
    made = {}
    for persona, held in grants(product).items():
        if clash := conflicting(held):
            raise PermissionError(f"{persona} would hold conflicting duties: {clash}")
        user = {
            "name": persona,
            "password": derived(persona),
            "groups_id": [(6, 0, [mapped[g.access] for g in held])],
        }
        if found := erp.execute("res.users", "search", [("login", "=", persona)]):
            erp.execute("res.users", "write", found, user)
        else:
            erp.execute("res.users", "create", {"login": persona, **user})
        made[variable(persona)] = user["password"]
    return made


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
