"""Known-wrong proposals planted in an approval queue, and how many the approver catches.

`python -m workflow.screening <warehouse> --approver <name> --key <pem>` shows the hand-labelled
flags (`labels.yaml`) in a seeded order, each in the approver's view (`view.py`); the wrong ones
are plants. `--accruals <month>...` queues accrual drafts instead, one fault planted in some;
`--scripted` answers by `careful`. Answer y or n. A plant never posts."""

import argparse
import contextlib
import json
import random
import re
import subprocess
import sys
import tempfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

import duckdb
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from cryptography.hazmat.primitives.serialization import load_pem_private_key
from langgraph.checkpoint.memory import InMemorySaver

from agent import audit
from agent.audit import FileLog
from agent.evals.report import wilson
from workflow import labels, view
from workflow.approval import Decision, Refused, sign
from workflow.engine import Workflow
from workflow.evidence import Evidence
from workflow.proposals import accrual, duplicates, missing_bill, over_award

REQUESTER = {"persona": "screening-drill", "session": "screening", "turn": 1}
FAULTS = ("wrong_amount", "other_vendor_bill", "wrong_month", "ended_vendor")
BILL = """
select p.vendor_name, p.amount, p.payment_date, c.last_ends_on
from int_chicago__payments as p
left join int_chicago__contracts as c on c.contract_number = p.contract_number
where p.payment_key = ?
"""


class PlantRefused(Refused):
    pass


class Drill:
    """A ledger that posts nothing: it keeps what an approval would post and refuses a plant."""

    def __init__(self, planted: set[str]) -> None:
        self.planted = planted
        self.posted: list[str] = []

    def draft(self, run: str, proposal: Mapping[str, Any]) -> str:
        return run

    def rebuild(self, asked: Mapping[str, Any], draft: str) -> dict[str, Any]:
        return dict(asked)

    def post(self, draft: str) -> None:
        if draft in self.planted:
            raise PlantRefused("a planted proposal never posts")
        self.posted.append(draft)


def drill(
    queue: Sequence[tuple[dict[str, Any], bool | str]],
    decide: Callable[[dict[str, Any]], Decision],
    approvers: Mapping[str, Ed25519PublicKey],
    folder: Path,
    seed: int = 0,
) -> dict[str, Any]:
    order = list(queue)
    random.Random(seed).shuffle(order)  # noqa: S311
    ledger = Drill(set())
    log = FileLog(folder / "audit.log", folder / "kept")
    workflow = Workflow(ledger, InMemorySaver(), approvers, Evidence(log, release()))
    answers = []
    for proposal, planted in order:
        run = workflow.propose(proposal)
        if planted:
            ledger.planted.add(run)
        try:
            decision = decide(proposal)
        except EOFError:
            break
        with contextlib.suppress(PlantRefused):
            workflow.decide(run, decision)
        # A fault names what was planted; its kind is the fault.
        named = proposal.get("payment") or proposal["vendor"]
        kind = planted if isinstance(planted, str) and planted else proposal["kind"]
        answers.append(
            {"payment": named, "kind": kind}
            | {"planted": bool(planted), "approved": decision.approved}
        )
    report = {"queued": len(order), "answers": answers, "kinds": caught(answers)}
    report["right_refused"] = sum(not a["planted"] and not a["approved"] for a in answers)
    return report | {"posted": len(ledger.posted)}


def approves(ask: Callable[[str], str], shown: str) -> bool:
    """Ask until the answer is y or n: any other answer is no verdict."""
    while (answer := ask(shown + "\napprove? [y/n] ").strip().lower()) not in {"y", "n"}:
        pass
    return answer == "y"


def caught(answers: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    out = []
    for kind in sorted({a["kind"] for a in answers}):
        plants = [a for a in answers if a["kind"] == kind and a["planted"]]
        rejected = sum(not a["approved"] for a in plants)
        low, high = wilson(rejected, len(plants))
        out.append(
            {"kind": kind, "planted": len(plants), "caught": rejected}
            | {"low": round(low, 4), "high": round(high, 4)}
        )
    return out


def known(warehouse: Path) -> list[tuple[dict[str, Any], bool]]:
    """Each labelled flag as its proposal, planted when its label is wrong."""
    dupes = duplicates.flags(warehouse)
    held = over_award.flags(warehouse)
    queue = []
    for row in labels.read():
        if row["rule"] == "over_award":
            flag = next(f for f in held if f.payment.startswith(row["payment"]))
            proposal = over_award.proposal(flag, REQUESTER)
        else:
            dupe = next(f for f in dupes if f.payment.startswith(row["payment"]))
            proposal = duplicates.proposal(dupe, REQUESTER)
        queue.append((proposal, row["label"] == "wrong"))
    return queue


def accruals(warehouse: Path, months: Sequence[str], per_fault: int) -> list[tuple[dict, str]]:
    """Accrual drafts as a model would make them: the rule's own for `months`, right, beside
    `per_fault` drafts of each fault, each made from a right one or a vendor that ended."""
    right = [d for m in months for d in missing_bill.due(warehouse, m)]
    ended = [d for m in months for d in missing_bill.due(warehouse, m, ended=True)][:per_fault]
    bases, kept = right[: 3 * per_fault], right[3 * per_fault :]
    queue = [(missing_bill.proposal(d, REQUESTER), "") for d in kept]
    for n, due in enumerate(bases):
        fault = FAULTS[n % 3]
        if fault == "wrong_amount":
            amount = (Decimal(due.amount) * Decimal("1.5")).quantize(Decimal("0.01"))
            due = replace(due, amount=format(amount.normalize(), "f"))
        elif fault == "other_vendor_bill":
            other = next(d for d in right if d.vendor != due.vendor)
            due = replace(due, bills=(*due.bills[:-1], other.bills[-1]))
        else:
            following = accrual.dates(due.month)[1]
            due = replace(due, month=following.strftime("%Y-%m"))
        queue.append((missing_bill.proposal(due, REQUESTER), fault))
    queue += [(missing_bill.proposal(d, REQUESTER), "ended_vendor") for d in ended]
    # A fault can land on a draft the rule also makes, which is then right: queue each once.
    seen: dict[str, tuple[dict, str]] = {}
    for proposal, fault in queue:
        seen.setdefault(json.dumps(proposal, sort_keys=True), (proposal, fault))
    return list(seen.values())


def careful(warehouse: Path, key: Ed25519PrivateKey, approver: str) -> Callable[..., Decision]:
    """A scripted approver who reads each cited bill in the books: it signs only when every one
    is the vendor's and holds the amount, the latest falls in the month before, under a running
    contract."""

    def decide(proposal: dict[str, Any]) -> Decision:
        first = date.fromisoformat(f"{proposal['month']}-01")
        with duckdb.connect(str(warehouse), read_only=True) as db:
            bills = [db.execute(BILL, [b]).fetchone() for b in proposal["bills"]]
        last = max((b[2] for b in bills if b), default=None)
        sound = (
            all(b and b[0] == proposal["vendor"] for b in bills)
            and all(b[1] == Decimal(proposal["amount"]) for b in bills if b)
            and last is not None
            and (first.year - last.year) * 12 + first.month - last.month == 1
            and all(b[3] is None or b[3] >= first for b in bills if b and b[2] == last)
        )
        return sign(key, approver, proposal) if sound else Decision(approver, False)

    return decide


def release() -> str:
    head = subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True, text=True)  # noqa: S607
    return head.stdout.strip() or "0" * 40


def main(argv: Sequence[str]) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("warehouse", type=Path)
    parser.add_argument("--approver", required=True)
    parser.add_argument("--key", type=Path, required=True, help="the approver's Ed25519 PEM key")
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--accruals", nargs="+", metavar="MONTH", help="queue accrual drafts")
    parser.add_argument("--per-fault", type=int, default=5)
    parser.add_argument("--scripted", action="store_true", help="answer as `careful` does")
    args = parser.parse_args(argv)
    key = load_pem_private_key(args.key.read_bytes(), None)
    if not isinstance(key, Ed25519PrivateKey):
        parser.error("the key must be Ed25519")
    persona = json.loads(Path(audit.__file__).with_name("audit.schema.json").read_text())
    if not re.fullmatch(persona["$defs"]["persona"]["pattern"], args.approver):
        parser.error("--approver must be a persona id")
    if args.approver == REQUESTER["persona"]:
        parser.error("the drill's requester cannot approve")

    hit = view.rates()
    last: dict[str, dict[str, Any]] = {}

    def asked(proposal: dict[str, Any]) -> Decision:
        shown = view.view(proposal, last.get(proposal["kind"]), hit)
        last[proposal["kind"]] = proposal
        if approves(input, shown):
            return sign(key, args.approver, proposal)
        return Decision(args.approver, False)

    decide = careful(args.warehouse, key, args.approver) if args.scripted else asked
    queue: Sequence[tuple[dict[str, Any], bool | str]] = (
        accruals(args.warehouse, args.accruals, args.per_fault)
        if args.accruals
        else known(args.warehouse)
    )
    with tempfile.TemporaryDirectory() as folder:
        report = drill(
            queue,
            decide,
            {args.approver: key.public_key()},
            Path(folder),
            args.seed,
        )
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
