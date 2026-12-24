"""The stack's ERP (Odoo) over its JSON-RPC API, and its setup as the City of Chicago's books.

`python -m workflow.erp.odoo` creates the books, the car fleet in a database of its own
(`fleet.py`) and the personas' users (`identities.py`), printing each user's password setting; it
is idempotent. The URL and passwords come from `LEDGER_LAB_ERP_*`."""

import os
from typing import Any

import httpx

# Two databases, so Odoo's broad reading rights cross no product.
DATABASE, FLEET = "erp", "fleet"
ADMIN = "admin"
# Chicago's fiscal year is the calendar year; installing accounting in a US company brings
# the generic chart of accounts and the purchase and bank journals.
COMPANY = {"name": "City of Chicago", "fiscalyear_last_month": "12", "fiscalyear_last_day": 31}


START = (
    "run `make stack-up PROFILE=erp`, then start the command with"
    " `uv run --env-file platform/stack/.env.generated`"
)


def setting(name: str) -> str:
    if name not in os.environ:
        raise SystemExit(f"{name} is unset: {START}")
    return os.environ[name]


def rpc(service: str, method: str, *args: Any) -> Any:
    params = {"service": service, "method": method, "args": list(args)}
    url = setting("LEDGER_LAB_ERP_URL").rstrip("/")
    payload = {"jsonrpc": "2.0", "method": "call", "params": params}
    answered = httpx.post(f"{url}/jsonrpc", json=payload, timeout=600)
    answered.raise_for_status()
    reply = answered.json()
    if "error" in reply:
        raise RuntimeError(reply["error"]["data"]["message"])
    return reply.get("result")


class Odoo:
    def __init__(self, login: str, password: str, database: str = DATABASE) -> None:
        self.password, self.database = password, database
        self.uid: int = rpc("common", "authenticate", database, login, password, {})
        if not self.uid:
            raise PermissionError(f"the ERP refused {login}")

    def execute(self, model: str, method: str, *args: Any, **kwargs: Any) -> Any:
        login = (self.database, self.uid, self.password)
        return rpc("object", "execute_kw", *login, model, method, list(args), kwargs)


def admin(database: str = DATABASE) -> Odoo:
    return Odoo(ADMIN, setting("LEDGER_LAB_ERP_ADMIN_PASSWORD"), database)


def installed(database: str, modules: list[str]) -> Odoo:
    if database not in rpc("db", "list"):
        master = os.environ["LEDGER_LAB_ERP_MASTER_PASSWORD"]
        password = os.environ["LEDGER_LAB_ERP_ADMIN_PASSWORD"]
        rpc("db", "create_database", master, database, False, "en_US", password, ADMIN, "US")
    erp = admin(database)
    missing = [("name", "in", modules), ("state", "!=", "installed")]
    if found := erp.execute("ir.module.module", "search", missing):
        erp.execute("ir.module.module", "button_immediate_install", found)
    return erp


def setup() -> Odoo:
    erp = installed(DATABASE, ["account"])
    erp.execute("res.company", "write", [1], COMPANY)
    # Odoo never lifts this lock. Purchase and bank stay unlocked: Odoo's vendor merge rewrites the
    # partner on posted bills in SQL, which the integrity report then flags as corrupted.
    general = erp.execute("account.journal", "search", [("type", "=", "general")])
    erp.execute("account.journal", "write", general, {"restrict_mode_hash_table": True})
    return erp


if __name__ == "__main__":
    from workflow.erp import fleet, identities

    erp = setup()
    users = identities.create(erp, "ledger", identities.rights(erp))
    cars = installed(FLEET, ["fleet", "purchase", "stock"])
    users |= identities.create(cars, "fleet", fleet.create(cars))
    print("\n".join(f"{name}={value}" for name, value in users.items()))
