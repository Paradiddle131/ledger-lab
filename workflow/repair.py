"""The repair desk from a request to its signed plan.

`python -m workflow.repair <folder> <warehouse> ask <words> [--session S]`, then `show <run>`,
`sign <run> <private key pem>`, `reject <run>` or `resume <run>` (a stopped one).
`<folder>` keeps the audit log, `approvers.json` (public keys in hex) and the `key.pem` that `keys`
makes once. `make desk` readies them and the settings."""

import argparse
import asyncio
import json
import logging
import os
import sys
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import anthropic
import duckdb
import httpx
import psycopg
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import (
    Encoding,
    NoEncryption,
    PrivateFormat,
    load_pem_private_key,
)

from agent import ask as own
from agent import bigquery
from agent.ask import AsPersona, Audit
from agent.audit import FileLog
from agent.claude import KEY_VARIABLE
from agent.evals.score import personas_over
from agent.hosted import ModelUnavailable
from agent.limits import load_limits
from agent.model import Citation, ModelNotConfigured, VerifiedQuery
from agent.sessions import RETENTION
from ingest import load
from ingest.individuals import NoHashKeyError, hash_key
from operations.evidence import approvers_from
from tests.models.dbt_build import data_beside
from workflow import engine
from workflow.approval import Refused, sign
from workflow.desk import AGENT, CAPPED, Desk, Lists, Name, Rows, purge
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
    """Whether a recall covers a car, read as the asking persona: one query a kind of car, under
    one turn's caps."""
    limits, spent = load_limits(), 0
    labels = bigquery.job_labels(AGENT, "house-rules", 1)
    opened: own.Connection | None = None
    known: dict[tuple[str, str, int], set[str]] = {}

    def covers(recall: str, make: str, model: str, year: int) -> bool:
        nonlocal spent, opened
        kind = (make, model, int(year))
        if kind not in known:
            if len(known) == limits.queries_per_turn:
                raise Refused(f"the plan books recalls for over {len(known)} kinds of car")
            make, model = make.replace("'", "''"), model.replace("'", "''")
            query = VerifiedQuery(
                "covers",
                "",
                "",
                0,
                "select distinct recall_id from recalled_vehicles"  # noqa: S608 - quoted above
                f" where make = '{make}' and model = '{model}' and model_year = {kind[2]}",
            )
            if opened is None:
                unchecked = as_persona(ASKER)
                if isinstance(unchecked, bigquery.BigQueryConnection):
                    catalogue = bigquery.load_catalogues().access
                    spent += bigquery.verify(unchecked, ASKER, catalogue, labels, limits, spent)
                opened = unchecked
            found, _, used, _ = own.run_as(opened, query, ASKER, limits, spent, labels)
            spent += used
            if not isinstance(found, Citation):
                raise Refused(f"the recalls could not be read: {found.reason}")
            known[kind] = {row[0] for row in found.rows}
        return recall in known[kind]

    return covers


def show(workflow: Workflow, run: str) -> str:
    return shown(workflow.asked(run)[0], LISTS["cars"](ASKER))


class Kept:
    """The plans of a conversation, for the desk."""

    STANDS = {
        "waiting": "waits for a signature",
        "posted": "signed and carried out, its drivers told",
        "rejected": "rejected or withdrawn, so nothing of it is done",
        "undone": "signed, but the ERP refused a step, so all of it was taken back",
        "stopped": "signed, but not carried out in full; a person must look at it",
    }

    def __init__(self, workflow: Workflow, ledger: Repairs) -> None:
        self.workflow, self.ledger = workflow, ledger

    def check(self, plan: Mapping[str, Any], read: Callable[[Name], Rows]) -> dict[str, Any]:
        priced = quoted(plan, read("cars"), read("parts"))
        self.ledger.check(priced)
        return {key: priced[key] for key in ("quote", "read")}

    def told(self, session: str) -> list[str]:
        return [
            f"- {json.dumps(self.workflow.asked(run)[0]['actions'])}:"
            f" {self.STANDS[self.workflow.status(run)]}"
            for run in self.workflow.proposed_in(session)
        ]

    def withdraw(self, session: str) -> str:
        runs = self.workflow.proposed_in(session)
        waiting = [run for run in runs if self.workflow.status(run) == "waiting"]
        if not waiting:
            return "no plan of this conversation waits for a signature"
        *_, now = [self.workflow.withdraw(run) for run in waiting]
        return f"that plan: {self.STANDS[now]}"


def ask(desk: Desk, workflow: Workflow, words: str, session: str | None = None) -> str:
    """The desk's question or answer; a plan within the house rules also starts its run, in place
    of the conversation's earlier one."""
    handed = desk.ask(ASKER, words, session)
    if handed.text == CAPPED:  # not kept in a session
        return CAPPED
    said = f"{handed.text}\n(to answer, add --session {handed.session})"
    if not handed.proposal or not handed.proposal["actions"]:
        return said
    try:
        run = workflow.propose(handed.proposal)
    except Refused as rule:
        return f"{said}\nThe plan is refused: {rule}"
    runs = workflow.proposed_in(handed.session)
    for earlier in runs[: runs.index(run)]:
        workflow.withdraw(earlier)
    return f"{said}\nrun {run} waits for a signature\n{show(workflow, run)}"


def forget(desk: Desk, workflow: Workflow, log: FileLog) -> None:
    """Deletes the conversations and plans unused for `RETENTION`, and the log's words that old.
    An idle desk needs `python -m workflow.desk purge`, and `agent.sessions`' for the words."""
    before = datetime.now(UTC) - RETENTION
    asyncio.run(purge(desk.database, before))
    engine.purge(workflow.checkpointer, before)
    if log.path.exists():
        log.purge(before)


def ended(workflow: Workflow, run: str, status: Status) -> str:
    return f"{status}: {why}" if (why := workflow.why(run)) else status


def signed(workflow: Workflow, run: str, key: Ed25519PrivateKey) -> str:
    """Prints the plan, then signs that same read of it."""
    plan, salt = workflow.asked(run)
    print(shown(plan, LISTS["cars"](ASKER)))
    return ended(workflow, run, workflow.decide(run, sign(key, SIGNER, plan, salt)))


def private(path: Path) -> Ed25519PrivateKey:
    try:
        key = load_pem_private_key(path.read_bytes(), password=None)
    except (TypeError, ValueError):
        key = None
    if not isinstance(key, Ed25519PrivateKey):
        raise SystemExit(f"{path} holds no Ed25519 key")
    return key


def keys(folder: Path) -> str:
    """Makes the signer's key and names it as the approver, unless the folder names approvers."""
    named, pem = folder / "approvers.json", folder / "key.pem"
    if named.exists():
        return f"{named} already names the approvers"
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    key = Ed25519PrivateKey.generate()
    with open(os.open(pem, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as kept:
        kept.write(key.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption()))
    named.write_text(json.dumps({SIGNER: key.public_key().public_bytes_raw().hex()}))
    return f"{SIGNER} signs with {pem}"


def ready(workflow: Workflow, run: str, do: str) -> None:
    try:
        now = workflow.status(run)
    except KeyError:
        raise SystemExit(f"no run {run} in this database") from None
    if now != {"sign": "waiting", "reject": "waiting", "resume": "stopped"}.get(do, now):
        raise SystemExit(f"cannot {do} run {run}: it is {now}")


@contextmanager
def plainly() -> Iterator[None]:
    """Ends the command in one line on what its user can fix."""
    try:
        yield
    except (httpx.ConnectError, httpx.HTTPStatusError, psycopg.OperationalError) as why:
        first = str(why).splitlines()[0]
        raise SystemExit(f"the stack does not answer, run `make desk` again: {first}") from None
    except NoHashKeyError as why:
        raise SystemExit(f"{why}; {odoo.START.replace('stack-up PROFILE=erp', 'desk')}") from None
    except anthropic.APIConnectionError:  # its cause can quote the key
        raise SystemExit(
            f"the call to the Claude API did not complete: check the network and {KEY_VARIABLE}"
        ) from None
    except anthropic.APIStatusError as why:
        raise SystemExit(why.message.splitlines()[0]) from None
    except (
        duckdb.IOException,
        ModelNotConfigured,
        ModelUnavailable,
        PermissionError,
        FileNotFoundError,
    ) as why:
        raise SystemExit(str(why).splitlines()[0]) from None


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m workflow.repair")
    parser.add_argument("folder", type=Path)
    parser.add_argument("warehouse", type=Path)
    parser.add_argument(
        "--bigquery",
        action="store_true",
        help="read the recalls there, with `make cost-check` run before and after; the audit log"
        " still names <warehouse>, a build of the same landed files, as the data",
    )
    does = parser.add_subparsers(dest="do", required=True)
    asking = does.add_parser("ask")
    asking.add_argument("words")
    asking.add_argument("--session")
    does.add_parser("keys")
    for name in ("show", "sign", "reject", "resume"):
        does.add_parser(name).add_argument("run")
    does.choices["sign"].add_argument("key", type=Path)
    given = parser.parse_args(argv)
    if given.do == "keys":
        print(keys(given.folder))
        return 0
    log = FileLog(given.folder / "audit.log", given.folder / "kept")
    key, signs = hash_key(), given.do in ("sign", "resume")
    approver = identities.as_persona(SIGNER if signs else ASKER)
    with personas_over(given.warehouse) as local, httpx.Client(timeout=120) as client:
        as_persona: AsPersona = local
        if given.bigquery:
            as_persona = bigquery.connector(load.lab(os.environ)[0], client)
        erp = odoo.admin(odoo.FLEET) if signs else approver
        ledger = Repairs(erp, approver, covering(as_persona))
        approvers = approvers_from(given.folder / "approvers.json")
        evidence = Evidence(log, release(), AGENT)
        with Workflow.connect(ledger, approvers, evidence, key) as workflow:
            if given.do != "ask":
                ready(workflow, given.run, given.do)
            if given.do == "ask":
                audit = Audit(log, release(), data_beside(given.warehouse))
                plans = Kept(workflow, ledger)
                desk = Desk(as_persona=as_persona, audit=audit, lists=LISTS, plans=plans)
                forget(desk, workflow, log)
                print(ask(desk, workflow, given.words, given.session))
            elif given.do == "show":
                print(show(workflow, given.run))
            elif given.do == "sign":
                print(signed(workflow, given.run, private(given.key)))
            elif given.do == "reject":
                print(workflow.withdraw(given.run))  # without a key, only the requester's
            else:
                print(ended(workflow, given.run, workflow.resume(given.run)))
    return 0


if __name__ == "__main__":
    logging.getLogger("google_adk").setLevel(logging.CRITICAL)  # it logs what it also raises
    with plainly():
        sys.exit(main())
