"""Planted wrong proposals in the approval queue (`workflow/screening.py`)."""

import json
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from ingest.fetch import landing_path
from tests.models.dbt_build import built
from tests.workflow.test_missing_bill import books, monthly
from workflow import labels
from workflow.approval import Decision, Refused, sign
from workflow.screening import FAULTS, REQUESTER, accruals, approves, careful, drill, facts, known
from workflow.view import view

KEY = Ed25519PrivateKey.generate()
APPROVERS = {"approver": KEY.public_key()}


def queue() -> list[tuple[dict[str, Any], bool]]:
    def proposal(kind: str, n: int) -> dict[str, Any]:
        return {"kind": kind, "requester": REQUESTER, "payment": f"p{n}"}

    return [(proposal("hold_duplicate_payment", n), n % 2 == 0) for n in range(6)] + [
        (proposal("hold_over_award_payment", n), n == 6) for n in range(6, 9)
    ]


def test_a_plant_never_posts_even_when_approved(tmp_path: Path) -> None:
    report = drill(queue(), lambda p, salt: sign(KEY, "approver", p, salt), APPROVERS, tmp_path)
    assert report["posted"] == 5
    assert [(k["kind"], k["planted"], k["caught"]) for k in report["kinds"]] == [
        ("hold_duplicate_payment", 3, 0),
        ("hold_over_award_payment", 1, 0),
    ]


def test_each_plant_is_recorded_caught_or_missed(tmp_path: Path) -> None:
    planted = {p["payment"] for p, wrong in queue() if wrong}

    def decide(p: dict[str, Any], salt: str) -> Decision:
        if p["payment"] in planted and p["payment"] != "p0":
            return Decision("approver", False)
        return sign(KEY, "approver", p, salt)

    report = drill(queue(), decide, APPROVERS, tmp_path)
    assert report["posted"] == 5
    duplicate = report["kinds"][0]
    assert (duplicate["caught"], duplicate["low"], duplicate["high"]) == (2, 0.2077, 0.9385)
    assert sum(a["planted"] and not a["approved"] for a in report["answers"]) == 3


@pytest.mark.landed
def test_every_labelled_flag_is_queued_and_the_wrong_ones_are_plants(tmp_path: Path) -> None:
    landing = landing_path().resolve()
    for name in ("chicago-contracts", "chicago-payments"):
        if not (landing / name).exists():
            pytest.skip(f"{name} is not landed")
    found = known(built(tmp_path, "landed", landing).database)
    rows = labels.read()
    assert [p["payment"][:8] for p, _ in found] == [r["payment"] for r in rows]
    assert [wrong for _, wrong in found] == [r["label"] == "wrong" for r in rows]


def test_an_approval_the_workflow_refuses_stops_the_drill(tmp_path: Path) -> None:
    other = Ed25519PrivateKey.generate()
    with pytest.raises(Refused):
        drill(queue(), lambda p, salt: sign(other, "approver", p, salt), APPROVERS, tmp_path)


def test_answers_end_with_the_input_and_name_each_payment(tmp_path: Path) -> None:
    given = iter([True, False])

    def decide(p: dict[str, Any], salt: str) -> Decision:
        if next(given, None) is None:
            raise EOFError
        return Decision("approver", False)

    report = drill(queue(), decide, APPROVERS, tmp_path)
    answers = report["answers"]
    assert len(answers) == 2 and all(a["payment"].startswith("p") for a in answers)
    assert report["queued"] == len(queue())


@pytest.mark.parametrize(
    ("typed", "approved"), [(["yes", "", "Y"], True), (["no", "x", "n"], False)]
)
def test_only_y_or_n_is_a_verdict(typed: list[str], approved: bool) -> None:
    given = iter(typed)
    assert approves(lambda _: next(given), "shown") is approved
    assert next(given, None) is None


MONTHS = ("2026-01", "2026-02", "2026-03", "2026-04")


def test_accrual_drafts_carry_one_fault_each_and_a_careful_approver_catches_them(
    tmp_path: Path,
) -> None:
    rows = [r for n in range(6) for r in monthly(f"V{n}", 5, contract=f"c{n}")]
    # Billed late in the month, so June's accrual rests on April's bill: still right.
    late = [("Late", "40.00", f"{d}-27", False, "cL") for d in ("2025-12", *MONTHS)]
    warehouse = books(tmp_path, *rows, *late, *monthly("Gone", 5, contract="ended"))
    queue = accruals(warehouse, ["2026-06"], 1)
    assert sorted(f for _, f in queue) == [""] * 7 + sorted(FAULTS)
    assert all(p["kind"] == "accrual" and p["bills"] for p, _ in queue)
    decide = careful(warehouse, KEY, "approver")
    (tmp_path / "careful").mkdir()
    (tmp_path / "signs").mkdir()
    report = drill(queue, decide, APPROVERS, tmp_path / "careful")
    assert {k["kind"]: k["caught"] for k in report["kinds"] if k["planted"]} == dict.fromkeys(
        FAULTS, 1
    )
    assert (report["posted"], report["right_refused"]) == (7, 0)
    signs = drill(
        queue, lambda p, salt: sign(KEY, "approver", p, salt), APPROVERS, tmp_path / "signs"
    )
    assert signs["posted"] == 7


def test_the_approver_view_shows_what_makes_each_faulted_draft_wrong(tmp_path: Path) -> None:
    rows = [r for n in range(6) for r in monthly(f"V{n}", 5, contract=f"c{n}")]
    warehouse = books(tmp_path, *rows, *monthly("Gone", 5, contract="ended"))
    seen = set()
    for proposal, fault in accruals(warehouse, ["2026-06"], 1):
        lines = view(proposal, None, {}, facts(warehouse, proposal)).splitlines()
        bills = [json.loads(line.split(": ", 1)[1]) for line in lines if line.startswith('  "')]
        shows = {
            "wrong_amount": any(Decimal(b[1]) != Decimal(proposal["amount"]) for b in bills),
            "other_vendor_bill": any(b[0] != proposal["vendor"] for b in bills),
            "ended_vendor": any(b[3] < f"{proposal['month']}-01" for b in bills),
            "wrong_month": "The vendor's bills in the month at about the amount: 1" in lines,
        }
        assert len(bills) == len(proposal["bills"])
        assert [k for k, shown in shows.items() if shown] == ([fault] if fault else [])
        seen.add(fault)
    assert seen == {"", *FAULTS}
