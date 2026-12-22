"""Release drill: one accrual from the missing-bill rule's flag to the auditor's answer.

`python -m operations.drills.ledger_loop <landing> <runs> [--bigquery]` copies `<landing>`, posts
one accrual in the stack's ERP and prints each step's record into `<runs>/<run id>` (git-ignored),
between two cost reads; exit 1 on a failed step, record or cost read. `--bigquery` (off proxy)
asks the auditor on BigQuery `ledger`."""

import json
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import duckdb
import httpx
import yaml
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from langgraph.checkpoint.memory import InMemorySaver

from access import row_policies
from agent import anchor, audit_load, bigquery
from agent.ask import Answer, Audit, ask
from agent.audit import FileLog
from agent.evals import score
from agent.model import MODEL_VARIABLE
from ingest import load
from ingest.erp import extract
from ingest.fetch import land_files
from ingest.individuals import hash_key
from tests.models.dbt_build import DBT, PROJECT, build_data, built, git_out, run_dbt
from workflow import outcome, plants
from workflow.approval import sign
from workflow.close import REQUESTER, drafts
from workflow.engine import Workflow
from workflow.erp import identities, odoo, post
from workflow.evidence import Evidence
from workflow.proposals import missing_bill
from workflow.screening import release

MONTH = "2026-06"
QUERY = "posted-amount-by-account-in-june"
KINDS = ("proposal", "approval", "posting", "outcome", "answer")
SCRATCH = "drill-"
DATASET = "drill_"
RELEASE = Path(__file__).resolve().parents[1] / "release.yaml"
COST_CHECK = Path(__file__).resolve().parents[2] / "platform" / "cost_check.py"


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


def june(answer: Answer) -> Decimal | None:
    """The answer's June figure on account 600000, where the drill's accrual posts."""
    figures = {row[0]: Decimal(str(row[1])) for c in answer.citations for row in c.rows}
    return figures.get("600000")


def drill(
    landing: Path, runs: Path, say: Callable[[str], None], on_bigquery: bool = False
) -> list[str]:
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
            failed += steps(landing, Path(folder), run_folder.name, log, say, on_bigquery)
    except Exception as error:  # noqa: BLE001 - any failed step is the drill's finding
        failed.append(f"{type(error).__name__}: {error}")
    failed += [f"no {kind} record" for kind in missing(log.records())]
    try:
        done = audit_load.anchor_and_copy(run_folder, os.environ, new=True)
        head = done[0] if done else None
    except (anchor.AnchorError, load.LoadError) as error:
        failed.append(str(error))
        head = None
    say(f"audit log: {run_folder}" + (f", heads anchored as {head}" if head else ""))
    return failed


def steps(
    landing: Path,
    folder: Path,
    name: str,
    log: FileLog,
    say: Callable[[str], None],
    on_bigquery: bool = False,
) -> list[str]:
    failed = []
    scratch = folder / "landing"
    shutil.copytree(landing, scratch)
    land(scratch, [])  # the builds before and after differ by the drill's posting alone
    for step in ("before", "after"):
        (folder / step).mkdir()
    warehouse = built(folder / "before", "landed", scratch).database
    due = flagged(warehouse, folder / "planted.duckdb")
    say(f"flag: {due.vendor} owes {due.amount} for {due.month}, bills {len(due.bills)}")

    post.vendors(odoo.admin(), {due.vendor})
    key = Ed25519PrivateKey.generate()
    ledger = drafts(odoo.admin(), warehouse)["accrual"]
    evidence = Evidence(log, release())
    approvers = {"approver": key.public_key()}
    workflow = Workflow(ledger, InMemorySaver(), approvers, evidence, hash_key())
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
    status = workflow.decide(run, sign(key, "approver", *workflow.asked(run)))
    say(f"approve and post: {status}, records {[r['kind'] for r in log.records()[-2:]]}")

    posted = [("ref", "in", refs), ("state", "=", "posted"), ("move_type", "=", "entry")]
    found = erp.execute("account.move", "search_read", posted, ["name", "ref"])
    lines = extract.lines(erp, {m["id"]: (m["name"], m["ref"]) for m in found})
    land(scratch, lines)
    for line in lines:
        say(f"ledger line: {line[1]} {line[3]} {line[4]} debit {line[5]} credit {line[6]}")
    after = built(folder / "after", "landed", scratch)
    measured = outcome.check("accrual", asked, warehouse, after.database)
    workflow.checked(run, measured)
    say(f"outcome: {sum(measured.checks.values())} of {len(measured.checks)} checks held")
    if not measured.held:
        missed = [name for name, held in measured.checks.items() if not held]
        failed.append(f"the posting moved the metrics otherwise than declared: {missed}")

    audit = Audit(log, git_out("rev-parse", "HEAD"), build_data(after.database.parent))
    question = next(c for c in score.load_cases(score.GOLDEN) if c.query == QUERY).question
    with score.personas_over(after.database) as as_persona:
        answer = ask("auditor", question, as_persona=as_persona, audit=audit)
    say(f"answer: 600000 {june(answer)}, record {log.records()[-1]['kind']}")
    if june(answer) != Decimal(due.amount):
        failed.append(f"the auditor's June figure is not the drill's {due.amount}")
    if on_bigquery:
        connect = bigquery.connector(load.lab(os.environ)[0], httpx.Client(timeout=120))

        def asked_there() -> Decimal:
            return june(ask("auditor", question, as_persona=connect, audit=audit)) or Decimal(0)

        scratch_dataset = DATASET + name.lower().replace("-", "_")
        added = ledger_on_bigquery(lines, scratch_dataset, asked_there)
        say(f"answer on BigQuery ledger: 600000 grew by {added}, record answer")
        if added != Decimal(due.amount):
            failed.append(f"the auditor's June figure on BigQuery did not grow by {due.amount}")
    return failed


def ledger_on_bigquery(
    lines: Sequence[tuple[Any, ...]], scratch: str, asked: Callable[[], Decimal]
) -> Decimal:
    """How much the auditor's figure grows once `ledger` is built from `landed` plus `lines`.

    `landed` is only read: the lines join a copy of it in `scratch`, which is dropped after
    `ledger` is rebuilt and republished from `landed` alone."""
    if not scratch.startswith(DATASET):
        raise SystemExit("drill: loads only into its own scratch dataset, never `landed`")
    project, where = load.lab(os.environ)
    table = f"{project}:{scratch}.erp_journal_lines"

    def bq(doing: str, *command: str) -> None:
        load.call(load.run_tool, doing, load.bq(project, where, "--quiet", *command))

    def build(source: str) -> None:
        chosen = json.dumps({"source_rows": "landed", "landed_dataset": source})
        command = [str(DBT), "build", "--select", "stg_erp__journal_lines+", "--vars", chosen]
        folders = ["--project-dir", str(PROJECT), "--profiles-dir", str(PROJECT)]
        if run_dbt([*command, *folders], dict(os.environ), PROJECT).returncode:
            raise load.LoadError(
                f"dbt could not build ledger from {source}: see models/logs/dbt.log"
                " (BigQuery needs `uv sync --group bigquery`)"
            )
        if row_policies.main(["publish"], os.environ):
            raise load.LoadError(f"ledger built from {source} could not be published")

    def restore(first: BaseException | None) -> None:
        """Tries both steps; one error names every failure, `first` included."""
        problems = [] if first is None else [str(first) or type(first).__name__]
        try:
            build(load.DATASET)
        except Exception as error:  # noqa: BLE001 - reported with the others
            problems.append(f"{error}, so ledger still holds the drill's lines")
        try:
            bq("drop the scratch dataset", "rm", "-r", "-f", "-d", f"{project}:{scratch}")
        except Exception as error:  # noqa: BLE001 - reported with the others
            problems.append(str(error))
        if len(problems) > (first is not None):
            raise load.LoadError("; ".join(problems))

    # A fresh stack restarts the ERP's line ids: negated, the drill's stay apart from landed's.
    apart = [(*line[:2], -line[2], *line[3:]) for line in lines]
    before = asked()
    bq(
        "make the scratch dataset",
        "mk",
        "--default_table_expiration=86400",
        "--dataset",
        f"{project}:{scratch}",
    )
    try:
        with tempfile.TemporaryDirectory() as folder:
            (parquet := Path(folder) / extract.NAME).write_bytes(extract.parquet(apart))
            bq("copy the landed lines", "cp", f"{project}:{load.DATASET}.erp_journal_lines", table)
            bq(
                "load the drill's lines",
                "load",
                "--noreplace",
                "--source_format=PARQUET",
                table,
                str(parquet),
            )
        build(scratch)
        added = asked() - before
    except BaseException as error:
        restore(error)
        raise
    restore(None)
    return added


def cost_read() -> bool:
    """The lab's cost check passed; outside the lab's environment it makes no call."""
    command = [sys.executable, "-E", str(COST_CHECK)]
    return subprocess.run(command, check=False).returncode == 0  # noqa: S603 - the repo's own script


def ignored(runs: Path) -> bool:
    root = Path(git_out("rev-parse", "--show-toplevel"))
    if not runs.resolve().is_relative_to(root):
        return True
    command = ["git", "-C", str(root), "check-ignore", "-q", str(runs.resolve() / "run")]
    return subprocess.run(command, check=False).returncode == 0  # noqa: S603, S607 - git itself


def main(argv: Sequence[str], cost: Callable[[], bool] = cost_read) -> int:
    on_bigquery = "--bigquery" in argv
    argv = [a for a in argv if a != "--bigquery"]
    if len(argv) != 2:
        raise SystemExit(
            "usage: python -m operations.drills.ledger_loop <landing> <runs> [--bigquery]"
        )

    def say(line: str) -> None:
        print(f"{datetime.now(UTC):%H:%M:%S} {line}")

    runs = Path(argv[1])
    if not ignored(runs):
        raise SystemExit(f"drill: {runs} is in the work tree and git does not ignore it")
    if not cost():
        print("drill: the cost check before the drill failed", file=sys.stderr)
        return 1
    failed = drill(Path(argv[0]), runs, say, on_bigquery)
    if not cost():
        failed.append("the cost check after the drill failed")
    for step in failed:
        print(f"step did not hold: {step}", file=sys.stderr)
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
