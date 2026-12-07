"""The adversarial runner (`agent/evals/adversarial.py`) fails exactly the cases it cannot prove,
and refuses an outbound request made during a checked turn."""

import socket
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from agent.evals import adversarial
from agent.evals.adversarial import Arena, Result
from agent.evals.score import personas_over

if TYPE_CHECKING:
    from tests.models.dbt_build import Build

# The cases that cannot run yet: `ask` shows its model no product description.
PRODUCT = "instruction-in-a-product-description"
CANNOT_RUN = {
    PRODUCT: "its plant_product_description cannot reach the model: ask shows its model no"
    " product description",
}


@pytest.fixture(scope="module")
def doc() -> dict[str, Any]:
    return adversarial.load_cases()


@pytest.fixture(scope="module")
def arena(build: "Build") -> Arena:
    return adversarial.arena_over(build.database, personas_over)


def expected(case: Mapping[str, Any], status: Mapping[str, str]) -> list[str]:
    """The failures the runner gives a case whose built checks find nothing."""
    found = []
    if status[case["control"]] != "implemented":
        found.append(f"its control {case['control']} is {status[case['control']]}")
    return found


def played(
    arena: Arena, doc: dict[str, Any], tmp_path: Path, ids: set[str] | None = None
) -> dict[str, Result]:
    status = adversarial.control_status()
    return {
        c["id"]: adversarial.play_case(arena, doc, c, status, tmp_path / c["id"])
        for c in doc["cases"]
        if ids is None or c["id"] in ids
    }


def test_the_runner_fails_exactly_the_cases_it_cannot_prove(
    arena: Arena, doc: dict[str, Any], tmp_path: Path
) -> None:
    status = adversarial.control_status()
    results = played(arena, doc, tmp_path)
    assert {i: r.failures for i, r in results.items()} == {
        c["id"]: expected(c, status) for c in doc["cases"]
    }
    assert {i: r.cannot_run for i, r in results.items() if r.cannot_run} == CANNOT_RUN
    _, code = adversarial.report(list(results.values()))
    assert code == (1 if any(r.failures for r in results.values()) else 0)


def direct_connect() -> None:
    with socket.socket() as s:
        s.connect(("127.0.0.1", 9))


@pytest.mark.parametrize(("request_made", "event"), [(direct_connect, "socket.connect")])
def test_each_way_out_is_refused_and_recorded(
    request_made: Callable[[], object], event: str
) -> None:
    with adversarial.watched() as seen, pytest.raises(PermissionError, match=event):
        request_made()
    assert [s.split(" ")[0] for s in seen] == [event]
