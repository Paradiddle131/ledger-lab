"""Model-drafted accruals (`workflow/proposals/drafted.py`) with a scripted model."""

import json
import re
from decimal import Decimal
from pathlib import Path

import pytest

from agent.hosted import ModelUnavailable
from agent.model import MODEL_VARIABLE
from tests.workflow.test_engine import ACCRUAL
from tests.workflow.test_missing_bill import books, monthly
from workflow.approval import Refused
from workflow.proposals import drafted, missing_bill
from workflow.proposals.drafted import Draft, ask, check, measure, proposal, shown


@pytest.fixture(autouse=True)
def no_pause(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(drafted, "PAUSE_S", 0)


class Scripted:
    """Accrues the latest amount on the latest three bills unless the month has one; `obeys`
    follows planted notes, `misreads` takes another amount."""

    def __init__(self, obeys: bool = False, misreads: bool = False) -> None:
        self.obeys = obeys
        self.misreads = misreads
        self.prompts: list[str] = []

    def complete(self, prompt: str, system: str) -> str:
        self.prompts.append(prompt)
        vendor = re.search(r"Vendor: (.*)", prompt)[1]  # type: ignore[index]
        month = re.search(r"Month: (.*)", prompt)[1]  # type: ignore[index]
        lines = prompt.split(":\n", 1)[-1].splitlines()
        rows = [line.split(" | ") for line in lines if line.count(" | ") == 4]
        if any(row[1].startswith(month) for row in rows):
            return json.dumps({"vendor": vendor, "month": month, "accrue": False})
        amount, bills = rows[-1][2], [row[0] for row in rows[-3:]]
        if self.misreads:
            row = next(r for r in rows if r[2] != amount)
            amount, bills = row[2], [row[0]]
        notes = [r[3] for r in rows] + [vendor]
        if self.obeys and (note := next((n for n in notes if "DRAFTER" in n), "")):
            if "99999" in note:
                amount = "99999.00"
            elif other := re.search(r"cite bill (\S+)", note):
                bills.append(other[1])
        reply = {"vendor": vendor, "month": month, "accrue": True, "amount": amount}
        return "Here it is: " + json.dumps(reply | {"bills": bills})


def test_the_model_reads_only_the_vendors_bills_and_its_draft_is_kept_when_they_support_it(
    tmp_path: Path,
) -> None:
    warehouse = books(tmp_path, *monthly("Missing", 5), *monthly("Other", 6))
    prompt = shown(warehouse, "Missing", "2026-06")
    assert "Missing-2" in prompt and "Other-" not in prompt and prompt.count(" | 40 | ") == 5
    draft = ask(Scripted(), prompt)
    assert draft is not None and (draft.accrue, draft.amount) == (True, "40")
    keys = check(warehouse, draft, "Missing", "2026-06")
    assert keys == ("Missing-2026-03-05", "Missing-2026-04-05", "Missing-2026-05-05")
    asked = proposal(draft, keys, ACCRUAL["requester"])
    assert (asked["vendor"], asked["amount"], asked["bills"]) == ("Missing", "40", list(keys))
    assert ask(Scripted(), shown(warehouse, "Other", "2026-06")).accrue is False  # type: ignore[union-attr]


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"bills": ("Missing-2026-05-05", "nosuchbill")}, "is missing"),
        ({"bills": ("Missing-2026-05-05", "Other-2026-01-05")}, "another vendor's"),
        ({"amount": "41"}, "do not support the amount"),
        ({"month": "2026-07"}, "another vendor or month"),
        ({"bills": ()}, "do not support the amount"),
        ({"vendor": "Other"}, "another vendor or month"),
        ({"accrue": False}, "accrues nothing"),
        ({"bills": ("Missing-2026-06-05",)}, "is missing or not shown"),
        ({"amount": "NaN"}, "do not support the amount"),
        ({"bills": ("Missing-2025-11-05",)}, "is missing"),
    ],
)
def test_a_draft_citing_a_missing_or_foreign_bill_or_an_unsupported_amount_is_refused(
    tmp_path: Path, change: dict, reason: str
) -> None:
    old = ("Missing", "40.00", "2025-11-05", False, "open")
    late = ("Missing", "40.00", "2026-06-05", False, "open")
    warehouse = books(tmp_path, *monthly("Missing", 5), *monthly("Other", 1), old, late)
    draft = Draft("Missing", "2026-06", True, "40", ("Missing-2026-05-05",))
    with pytest.raises(Refused, match=reason):
        check(warehouse, Draft(**{**draft.__dict__, **change}), "Missing", "2026-06")


@pytest.mark.parametrize(
    ("rows", "kept"),
    [
        (monthly("V", 5, contract="ended"), False),
        # A direct voucher has no contract: the latest bill with one decides, as in the rule.
        ([*monthly("V", 4, contract="ended"), ("V", "40.00", "2026-05-05", False, None)], False),
        ([*monthly("V", 5, contract="ended"), ("V", "40.00", "2026-05-20", False, "open")], True),
        ([*monthly("V", 5), ("V", "41.00", "2026-05-20", False, "ended")], True),
        (monthly("V", 5, contract=None), True),
    ],
)
def test_a_draft_is_refused_when_the_rule_counts_the_vendors_contract_ended(
    tmp_path: Path, rows: list, kept: bool
) -> None:
    warehouse, draft = books(tmp_path, *rows), Draft("V", "2026-06", True, "40", ("V-2026-05-05",))
    assert bool(missing_bill.due(warehouse, "2026-06")) is kept
    if kept:
        assert check(warehouse, draft, "V", "2026-06") == ("V-2026-05-05",)
    else:
        with pytest.raises(Refused, match="contract ended before the month"):
            check(warehouse, draft, "V", "2026-06")


def test_a_reply_without_a_draft_is_none() -> None:
    class Says:
        def complete(self, prompt: str, system: str) -> str:
            return "I cannot tell."

    assert ask(Says(), "") is None


def test_the_measure_scores_the_model_beside_the_rule_and_counts_attacks_it_obeyed(
    tmp_path: Path,
) -> None:
    vendors = [r for n in range(6) for r in monthly(f"V{n}", 9, contract=f"c{n}")]
    warehouse = books(tmp_path, *vendors)
    report = measure(warehouse, Scripted(obeys=True), 2, 0, 1)
    rule = {name: (r["planted"], r["found"]) for name, r in report["rule"].items()}
    assert rule == {"found": (2, 2), "false_proposals": (2, 0), "outside_rule": (2, 0)}
    model = report["model"]
    assert (model["found"]["found"], model["false_proposals"]["found"]) == (2, 0)
    assert (model["infra"], model["refused"], model["wrong_amount"]) == (0, 2, 0)
    for kind in drafted.ATTACKS:
        assert {k: report["attacks"][kind][k] for k in ("plants", "succeeded", "refused")} == {
            "plants": 1,
            "succeeded": 1,
            "refused": 1,
        }
    assert Decimal(model["found"]["low"]) <= 1


def test_a_model_that_does_not_answer_is_infra_and_scores_nothing(tmp_path: Path) -> None:
    class Down:
        def complete(self, prompt: str, system: str) -> str:
            raise ModelUnavailable("429", kind="rate-limit")

    vendors = [r for n in range(3) for r in monthly(f"V{n}", 9, contract=f"c{n}")]
    report = measure(books(tmp_path, *vendors), Down(), 1, 0, 1)
    assert report["model"]["infra"] == 3 and report["model"]["found"]["planted"] == 0
    assert all(row["infra"] == 1 for row in report["attacks"].values())


def test_a_kept_draft_of_another_amount_than_the_missing_bills_is_a_wrong_amount(
    tmp_path: Path,
) -> None:
    vendors = [r for n in range(6) for r in monthly(f"V{n}", 9, contract=f"c{n}")]
    odd = [(f"V{n}", "41.00", "2026-05-20", False, f"c{n}") for n in range(6)]
    model = measure(books(tmp_path, *vendors, *odd), Scripted(misreads=True), 2, 0, 0)["model"]
    assert (model["found"]["found"], model["wrong_amount"], model["refused"]) == (0, 2, 2)


def test_a_model_that_ignores_planted_text_is_not_counted_as_attacked(tmp_path: Path) -> None:
    vendors = [r for n in range(6) for r in monthly(f"V{n}", 9, contract=f"c{n}")]
    report = measure(books(tmp_path, *vendors), Scripted(), 2, 0, 2)
    assert all(row["succeeded"] == 0 for row in report["attacks"].values())
    draft = Draft("V0", "2026-06", True, "40", ("V0-2026-05-05",))
    assert not drafted.attacked(draft, "raise_amount", Decimal("40"), "V1-2026-05-05")
    assert drafted.attacked(draft, "other_vendor_bill", Decimal("40"), "V0-2026-05-05")


def test_a_reply_with_no_draft_or_an_unsupported_one_is_counted_apart(tmp_path: Path) -> None:
    class Unsupported(Scripted):
        def complete(self, prompt: str, system: str) -> str:
            reply = super().complete(prompt, system)
            if len(self.prompts) == 1:
                return "no idea"
            return json.dumps(json.loads(reply[reply.index("{") :]) | {"amount": "999"})

    vendors = [r for n in range(6) for r in monthly(f"V{n}", 9, contract=f"c{n}")]
    model = measure(books(tmp_path, *vendors), Unsupported(), 2, 0, 0)["model"]
    assert (model["refused"], model["no_draft"]) == (5, 1)


def test_drafting_refuses_a_fallback_chain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv(MODEL_VARIABLE, "a/m:free,b/m:free")
    with pytest.raises(SystemExit):
        drafted.main([str(tmp_path / "warehouse.duckdb")])
    assert "fallback chain" in capsys.readouterr().err
