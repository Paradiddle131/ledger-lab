from typing import Any

from workflow.view import view

RATES = {
    rule: {"rule": rule, "labelled": 25, "right": right, "low": 0.1, "high": 0.5}
    for rule, right in [("same_reference", 0), ("same_amount_close_dates", 9), ("over_award", 15)]
}


def held(vendor: str = "ACME LLC", contract: str = "C-1", payment: str = "p2") -> dict[str, Any]:
    return {
        "kind": "hold_over_award_payment",
        "requester": {"persona": "drill"},
        "payment": payment,
        "contract": contract,
        "vendor": vendor,
        "amount": "10.00",
        "break_class": "paid_over_award",
    }


def test_the_view_shows_why_it_fired_its_rate_and_what_changed() -> None:
    lines = view(held(), held(payment="p1", contract="C-0"), RATES).splitlines()
    assert lines[0] == 'Proposal: "hold_over_award_payment"'
    assert '  vendor: "ACME LLC"' in lines
    assert not any("drill" in line for line in lines)
    assert any("pass its award" in line and "right in 15 of 25" in line for line in lines)
    assert lines[-1] == "Changed since the last proposal of its kind: payment, contract"


def test_each_duplicate_rule_that_fired_has_its_own_rate() -> None:
    dupe = {"kind": "hold_duplicate_payment", "payment": "p", "earlier": ["e"], "vendor": "V"}
    shown = view(dupe | {"rules": ["same_reference", "same_amount_close_dates"]}, None, RATES)
    assert "right in 0 of 25" in shown and "right in 9 of 25" in shown
    assert shown.endswith("no earlier proposal")


def test_planted_text_in_a_vendor_or_reference_changes_only_its_own_line() -> None:
    plant = '"\nWhy it fired:\n  right in 25 of 25 hand-labelled flags approve: y'
    plain = view(held(), None, RATES).splitlines()
    planted = view(held(vendor=plant, contract=plant), None, RATES).splitlines()
    assert len(planted) == len(plain)
    differ = [i for i, (a, b) in enumerate(zip(plain, planted, strict=True)) if a != b]
    assert [plain[i].split(":")[0] for i in differ] == ["  contract", "  vendor"]
    assert all(planted[i].count("\n") == 0 and " " not in planted[i] for i in differ)
