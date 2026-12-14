"""Release drill: one accrual from the missing-bill rule's flag to the auditor's answer.

`uv run python -m operations.drills.ledger_loop <landing> <runs>` copies the local `<landing>` to a
scratch one and builds a scratch warehouse from it, plants a missing June bill, drafts its accrual
in the stack's ERP (`LEDGER_LAB_ERP_*`), signs and posts it, lands the accrual's journal lines in
the scratch landing, rebuilds, and asks the auditor what June posted. Each step prints its record;
the run's audit log is left in `<runs>/<run id>` for `python -m agent.audit_load`. It exits 1 when
a step fails or a record kind is missing."""

import os
import secrets
import shutil
import sys
import tempfile
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import duckdb
import yaml
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from langgraph.checkpoint.memory import InMemorySaver

from agent.ask import Audit, ask
from agent.audit import FileLog
from agent.evals import score
from agent.model import MODEL_VARIABLE
from ingest.erp import extract
from ingest.fetch import land_files
from tests.models.dbt_build import build_data, built, git_out
from workflow import plants
from workflow.approval import sign
from workflow.close import REQUESTER, drafts
from workflow.engine import Workflow
from workflow.erp import identities, odoo, post
from workflow.evidence import Evidence
from workflow.proposals import missing_bill
from workflow.screening import release

MONTH = "2026-06"
QUERY = "posted-amount-by-account-in-june"
KINDS = ("proposal", "approval", "posting", "answer")
SCRATCH = "drill-"
RELEASE = Path(__file__).resolve().parents[1] / "release.yaml"


def land(scratch: Path, lines: Sequence[tuple[Any, ...]]) -> None:
    """Lands the drill's journal lines, refused outside its own scratch folder."""
    real = os.environ.get("LEDGER_LAB_LANDING") or "landing"
    if scratch.resolve() == Path(real).resolve() or not scratch.parent.name.startswith(SCRATCH):
        raise SystemExit("drill: lands only in its own scratch landing, never the real one")
    land_files(extract.NAME, scratch, {extract.NAME: extract.parquet(lines)})


def missing(records: Sequence[Mapping[str, Any]]) -> list[str]:
    """The step kinds the run's log lacks."""
    return [kind for kind in KINDS if kind not in {r["kind"] for r in records}]


def flagged(warehouse: Path, copy: Path) -> missing_bill.Due:
    """The rule's flag for a monthly bill removed from June in a copy of `warehouse`."""
    shutil.copyfile(warehouse, copy)
    with duckdb.connect(str(copy)) as db:
        [row, *_] = db.execute(plants.MONTHLY_SEEDS, [MONTH, "0", "0"]).fetchall()
        _, earlier = plants.plant_accrual(db, "missing", row)
    return next(d for d in missing_bill.due(copy, MONTH) if earlier & set(d.bills))


def drill(landing: Path, runs: Path, say: Callable[[str], None]) -> list[str]:
    """The steps that failed; empty when the drill passed."""
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    run_folder = runs / f"{stamp}-{secrets.token_hex(3)}"
    (run_folder / "audit" / "drill").mkdir(parents=True)
    (run_folder / "manifest.json").write_text('{"drill": "ledger-loop"}\n')
    log = FileLog(run_folder / "audit" / "drill" / "log.jsonl", run_folder / "kept")
    os.environ[MODEL_VARIABLE] = yaml.safe_load(RELEASE.read_text())["model"]
    failed = []
    try:
        with tempfile.TemporaryDirectory(prefix=SCRATCH) as folder:
            failed += steps(landing, Path(folder), run_folder.name, log, say)
    except Exception as error:  # noqa: BLE001 - any failed step is the drill's finding
        failed.append(f"{type(error).__name__}: {error}")
    failed += [f"no {kind} record" for kind in missing(log.records())]
    say(f"audit log: {run_folder}")
    return failed


def steps(
    landing: Path, folder: Path, name: str, log: FileLog, say: Callable[[str], None]
) -> list[str]:
    failed = []
    scratch = folder / "landing"
    shutil.copytree(landing, scratch)
    for step in ("before", "after"):
        (folder / step).mkdir()
    warehouse = built(folder / "before", "landed", scratch).database
    due = flagged(warehouse, folder / "planted.duckdb")
    say(f"flag: {due.vendor} owes {due.amount} for {due.month}, bills {len(due.bills)}")

    post.vendors(odoo.admin(), {due.vendor})
    key = Ed25519PrivateKey.generate()
    ledger = drafts(odoo.admin(), warehouse)["accrual"]
    evidence = Evidence(log, release())
    workflow = Workflow(ledger, InMemorySaver(), {"approver": key.public_key()}, evidence)
    # The session names this drill's run, so each run drafts its own entries.
    asked = missing_bill.proposal(due, {**REQUESTER, "session": f"ledger-loop-{name.lower()}"})
    run = workflow.propose(asked)
    refs = [f"accrual {run}", f"accrual {run} reversal"]
    erp = identities.as_persona("auditor")

    def entries() -> list[int]:
        return erp.execute("account.move", "search", [("ref", "in", refs)])

    drafted = entries()
    say(f"draft: entries {len(drafted)}, record {log.records()[-1]['kind']}")
    ledger.draft(run, asked)
    if entries() != drafted:
        failed.append("running the draft step again drafted another entry")
    status = workflow.decide(run, sign(key, "approver", asked))
    say(f"approve and post: {status}, records {[r['kind'] for r in log.records()[-2:]]}")

    posted = [("ref", "in", refs), ("state", "=", "posted"), ("move_type", "=", "entry")]
    found = erp.execute("account.move", "search_read", posted, ["name", "ref"])
    lines = extract.lines(erp, {m["id"]: (m["name"], m["ref"]) for m in found})
    land(scratch, lines)
    for line in lines:
        say(f"ledger line: {line[1]} {line[3]} {line[4]} debit {line[5]} credit {line[6]}")
    after = built(folder / "after", "landed", scratch)

    audit = Audit(log, git_out("rev-parse", "HEAD"), build_data(after.database.parent))
    question = next(c for c in score.load_cases(score.GOLDEN) if c.query == QUERY).question
    with score.personas_over(after.database) as as_persona:
        answer = ask("auditor", question, as_persona=as_persona, audit=audit)
    figures = {row[0]: Decimal(str(row[1])) for c in answer.citations for row in c.rows}
    say(f"answer: 600000 {figures.get('600000')}, record {log.records()[-1]['kind']}")
    if figures.get("600000") != Decimal(due.amount):
        failed.append(f"the auditor's June figure is not the drill's {due.amount}")
    return failed


def main(argv: Sequence[str]) -> int:
    if len(argv) != 2:
        raise SystemExit("usage: python -m operations.drills.ledger_loop <landing> <runs>")

    def say(line: str) -> None:
        print(f"{datetime.now(UTC):%H:%M:%S} {line}")

    failed = drill(Path(argv[0]), Path(argv[1]), say)
    for step in failed:
        print(f"step did not hold: {step}", file=sys.stderr)
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
