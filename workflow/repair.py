"""The repair desk from a request to its signed plan.

`python -m workflow.repair <folder> <warehouse> ask <words> [--session S]`, then `show <run>`,
`sign <run> <private key pem>`, `reject <run>` or `resume <run>` (a stopped one).
`<folder>` keeps the audit log and `approvers.json` (public keys in hex); libpq's variables name
the database of the sessions and runs, `LEDGER_LAB_ERP_*` the ERP."""

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import load_pem_private_key

from agent import ask as own
from agent.ask import AsPersona, Audit
from agent.audit import FileLog
from agent.evals.score import personas_over
from agent.limits import load_limits
from agent.model import Citation, VerifiedQuery
from ingest.individuals import hash_key
from operations.evidence import approvers_from
from tests.models.dbt_build import build_data
from workflow.approval import Decision, Refused, sign
from workflow.desk import AGENT, Desk, Lists
from workflow.engine import Status, Workflow
from workflow.erp import fleet, identities, odoo
from workflow.evidence import Evidence
from workflow.proposals.repair import Covers, Repairs, quoted, shown
from workflow.screening import release

ASKER, SIGNER = "fleet-manager", "fleet-approver"
LISTS: Lists = {
    "cars": lambda persona: fleet.cars(identities.as_persona(persona)),
    "parts": lambda persona: fleet.parts(identities.as_persona(persona)),
}


def covering(as_persona: AsPersona) -> Covers:
    """Whether a recall covers a car, read as the asking persona, under one turn's caps."""
    limits, queries, spent = load_limits(), 0, 0

    def covers(recall: str, make: str, model: str, year: int) -> bool:
        nonlocal queries, spent
        if queries == limits.queries_per_turn:
            raise Refused(f"the plan books recalls that take over {queries} queries to check")
        recall, make, model = (value.replace("'", "''") for value in (recall, make, model))
        query = VerifiedQuery(
            "covers",
            "",
            "",
            0,
            "select recall_id from recalled_vehicles"  # noqa: S608 - quoted above
            f" where recall_id = '{recall}' and make = '{make}' and model = '{model}'"
            f" and model_year = {int(year)} limit 1",
        )
        found, _, used, _ = own.run_as(as_persona(ASKER), query, ASKER, limits, spent, {})
        queries, spent = queries + 1, spent + used
        if not isinstance(found, Citation):
            raise Refused(f"the recalls could not be read: {found.reason}")
        return bool(found.rows)

    return covers


def sampled(warehouse: Path) -> dict[str, Any]:
    """What the audit log says of a build of the samples; any other build is refused."""
    # dbt keeps its results in `target`, where this repo's default warehouse file is too.
    for folder in (warehouse.parent, warehouse.parent.parent):
        results = folder / "target" / "run_results.json"
        if results.is_file():
            given = json.loads(results.read_text())["args"].get("vars", {})
            if given.get("source_rows") == "sample":
                return build_data(folder)
    raise SystemExit(f"{warehouse} is not a build with source_rows: sample, the only one read here")


def show(workflow: Workflow, run: str) -> str:
    return shown(workflow.asked(run)[0], LISTS["cars"](ASKER))


def ask(desk: Desk, workflow: Workflow, words: str, session: str | None = None) -> str:
    """The desk's question or answer; a plan within the house rules also starts its run."""
    handed = desk.ask(ASKER, words, session)
    said = f"{handed.text}\n(session {handed.session})"
    if not handed.proposal or not handed.proposal["actions"]:
        return said
    try:
        run = workflow.propose(quoted(handed.proposal, LISTS["parts"](ASKER)))
    except Refused as rule:
        return f"{said}\nThe house rules refuse this plan: {rule}"
    return f"{handed.text}\nrun {run} waits for a signature\n{show(workflow, run)}"


def signed(workflow: Workflow, run: str, key: Ed25519PrivateKey) -> Status:
    return workflow.decide(run, sign(key, SIGNER, *workflow.asked(run)))


def private(path: Path) -> Ed25519PrivateKey:
    key = load_pem_private_key(path.read_bytes(), password=None)
    if not isinstance(key, Ed25519PrivateKey):
        raise ValueError(f"{path} holds no Ed25519 key")
    return key


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m workflow.repair")
    parser.add_argument("folder", type=Path)
    parser.add_argument("warehouse", type=Path)
    does = parser.add_subparsers(dest="do", required=True)
    asking = does.add_parser("ask")
    asking.add_argument("words")
    asking.add_argument("--session")
    for name in ("show", "sign", "reject", "resume"):
        does.add_parser(name).add_argument("run")
    does.choices["sign"].add_argument("key", type=Path)
    given = parser.parse_args(argv)
    log = FileLog(given.folder / "audit.log", given.folder / "kept")
    key, approver = hash_key(), identities.as_persona(SIGNER)
    with personas_over(given.warehouse) as as_persona:
        erp = odoo.admin(odoo.FLEET) if given.do in ("sign", "resume") else approver
        ledger = Repairs(erp, approver, covering(as_persona))
        approvers = approvers_from(given.folder / "approvers.json")
        evidence = Evidence(log, release(), AGENT)
        with Workflow.connect(ledger, approvers, evidence, key) as workflow:
            if given.do == "ask":
                audit = Audit(log, release(), sampled(given.warehouse))
                desk = Desk(as_persona=as_persona, audit=audit, lists=LISTS)
                print(ask(desk, workflow, given.words, given.session))
            elif given.do == "show":
                print(show(workflow, given.run))
            elif given.do == "sign":
                print(signed(workflow, given.run, private(given.key)))
            elif given.do == "reject":
                print(workflow.decide(given.run, Decision(SIGNER, False)))
            else:
                print(workflow.resume(given.run))
    return 0


if __name__ == "__main__":
    sys.exit(main())
