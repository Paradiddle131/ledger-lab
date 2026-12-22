"""The checker's test plans (`workflow/checker_cases.py`): what each case holds, what a pass is."""

from typing import Any

import pytest
import yaml

from workflow.checker_cases import CASES, cases, tally

TOLD = yaml.safe_load(CASES.read_text())


def test_each_right_plan_has_a_twin_that_differs() -> None:
    found = [case for group in ("tuned", "held_out") for case in cases(TOLD, group)]
    assert len({case.id for case in found}) * 2 == len(found)
    for right, faulty in zip(found[::2], found[1::2], strict=True):
        assert (right.id, right.mistake) == (faulty.id, None) and faulty.mistake
        assert (right.plan, right.asked) != (faulty.plan, faulty.asked)


def rows(caught: int, objected: int, of: int = 24) -> list[dict[str, Any]]:
    faulty = [{"mistake": "m", "objections": ["o"] * (n < caught), "cost": 0} for n in range(of)]
    right = [{"mistake": None, "objections": ["o"] * (n < objected), "cost": 0} for n in range(of)]
    return faulty + right


@pytest.mark.parametrize(
    ("given", "code"),
    [
        (rows(22, 5), 0),
        (rows(21, 0), 1),
        (rows(24, 6), 1),
        ([*rows(24, 0), {"mistake": None, "broke": "429", "cost": 0}], 2),
        ([], 2),
    ],
)
def test_a_pass_needs_the_mistakes_caught_the_right_plans_left_and_no_gap(
    given: list[dict[str, Any]], code: int
) -> None:
    assert tally(given)[1] == code
