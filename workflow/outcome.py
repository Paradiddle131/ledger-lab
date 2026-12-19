"""Whether a posting moved the Ossie model's metrics as its action declares: `check(kind, ...)`.

A metric reading no dataset the action affects must not move; each `EXPECTED` movement must."""

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any

from semantics import actions, lowering
from workflow.proposals import accrual

Expected = list[tuple[str, dict[str, Any], dict[str, Decimal]]]
EXPECTED: dict[str, Callable[[Mapping[str, Any]], Expected]] = {"accrual": accrual.expected}


@dataclass(frozen=True)
class Outcome:
    checks: dict[str, bool]
    measured: dict[str, dict[str, str]]

    @property
    def held(self) -> bool:
        return all(self.checks.values())


def affected(kind: str) -> set[str]:
    document = actions.load(actions.REPO / actions.ACTIONS)
    (action,) = (a for a in document["actions"] if a["name"] == kind)
    return {entry["dataset"] for entry in action.get("affects") or []}


def moved(before: Path, after: Path, query: dict[str, Any]) -> dict[str, Decimal]:
    change: dict[str, Decimal] = {}
    for sign, build in ((-1, before), (1, after)):
        for key, value in lowering.rows(build, query):
            change[str(key)] = change.get(str(key), Decimal(0)) + sign * Decimal(value or 0)
    return {k: v for k, v in change.items() if v}


def check(kind: str, proposal: Mapping[str, Any], before: Path, after: Path) -> Outcome:
    """KeyError for a kind that affects a dataset and expects nothing."""
    datasets = affected(kind)
    expected = EXPECTED[kind](proposal) if datasets else []
    checks, measured = {}, {}
    for metric in sorted(m.name for m in lowering.model().metrics or []):
        if not lowering.reads(metric) & datasets:
            query = {"metrics": [metric]}
            checks[f"{metric}:unmoved"] = lowering.rows(before, query) == lowering.rows(
                after, query
            )
    for name, query, movement in expected:
        found = moved(before, after, query)
        checks[name] = found == movement
        measured[name] = {k: format(v, "f") for k, v in sorted(found.items())}
    return Outcome(checks, measured)
