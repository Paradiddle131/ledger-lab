"""The stack's ERP (Odoo) over its JSON-RPC API, and its setup as the City of Chicago's books.

`python -m workflow.erp.odoo` creates the `erp` database, installs accounting, configures the
company and creates the personas' users (`identities.py`); it is idempotent. The URL and
passwords come from `LEDGER_LAB_ERP_*`."""

import os
from typing import Any

import httpx

DATABASE = "erp"
ADMIN = "admin"
# Chicago's fiscal year is the calendar year; installing accounting in a US company brings
# the generic chart of accounts and the purchase and bank journals.
COMPANY = {"name": "City of Chicago", "fiscalyear_last_month": "12", "fiscalyear_last_day": 31}


def rpc(service: str, method: str, *args: Any) -> Any:
    params = {"service": service, "method": method, "args": list(args)}
    url = os.environ["LEDGER_LAB_ERP_URL"].rstrip("/")
    payload = {"jsonrpc": "2.0", "method": "call", "params": params}
    reply = httpx.post(f"{url}/jsonrpc", json=payload, timeout=600).json()
    if "error" in reply:
        raise RuntimeError(reply["error"]["data"]["message"])
    return reply["result"]


class Odoo:
    def __init__(self, login: str, password: str) -> None:
        self.password = password
        self.uid: int = rpc("common", "authenticate", DATABASE, login, password, {})
        if not self.uid:
            raise PermissionError(f"the ERP refused {login}")

    def execute(self, model: str, method: str, *args: Any, **kwargs: Any) -> Any:
        login = (DATABASE, self.uid, self.password)
        return rpc("object", "execute_kw", *login, model, method, list(args), kwargs)


def admin() -> Odoo:
    return Odoo(ADMIN, os.environ["LEDGER_LAB_ERP_ADMIN_PASSWORD"])


def setup() -> Odoo:
    if DATABASE not in rpc("db", "list"):
        master = os.environ["LEDGER_LAB_ERP_MASTER_PASSWORD"]
        password = os.environ["LEDGER_LAB_ERP_ADMIN_PASSWORD"]
        rpc("db", "create_database", master, DATABASE, False, "en_US", password, ADMIN, "US")
    erp = admin()
    accounting = [("name", "=", "account"), ("state", "!=", "installed")]
    if modules := erp.execute("ir.module.module", "search", accounting):
        erp.execute("ir.module.module", "button_immediate_install", modules)
    erp.execute("res.company", "write", [1], COMPANY)
    # Odoo hashes each entry posted in a locked journal and never lifts the lock once one is
    # hashed. Purchase and bank stay unlocked: Odoo's vendor merge rewrites the partner on posted
    # bills in SQL, which the integrity report then flags as corrupted.
    unlocked = [("type", "=", "general"), ("restrict_mode_hash_table", "=", False)]
    if journals := erp.execute("account.journal", "search", unlocked):
        erp.execute("account.journal", "write", journals, {"restrict_mode_hash_table": True})
    return erp


if __name__ == "__main__":
    from workflow.erp import identities

    identities.create(setup())
