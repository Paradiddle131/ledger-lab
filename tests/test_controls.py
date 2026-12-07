"""The controls catalogue: no control claimed before its test exists; the spend fence's proof."""

import ast
import importlib
from pathlib import Path
from typing import Any

import pytest

REPO = Path(__file__).resolve().parents[1]


def defined_tests(path: str) -> set[str]:
    source = REPO / path
    if not source.is_file():
        return set()
    tree = ast.parse(source.read_text())
    return {n.name for n in ast.walk(tree) if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef)}


def test_an_implemented_control_has_its_proving_test(controls: dict[str, Any]) -> None:
    for control in controls["controls"]:
        for test in control["proven_by"]:
            path, name = test.split("::")
            exists = name in defined_tests(path)
            if control["status"] == "implemented":
                assert exists, f"{control['id']}: {test} does not exist"
                assert "awaits" not in control, f"{control['id']}: implemented, yet awaits"
            elif "awaits" not in control:
                assert not exists, f"{control['id']}: its test exists; mark it implemented"


def live_cases(test: str) -> set[str]:
    """The ids of the cases of a proving test (`tests/<path>.py::<name>`) whose marks call GCP
    (`LIVE_GCP_MARKERS`), read from its parametrize marks."""
    from tests.conftest import LIVE_GCP_MARKERS

    path, name = test.split("::")
    module = importlib.import_module(path.removesuffix(".py").replace("/", "."))
    cases: set[str] = set()
    for mark in getattr(getattr(module, name), "pytestmark", []):
        if mark.name != "parametrize":
            continue
        for value in mark.args[1]:
            marks = {getattr(m, "mark", m).name for m in getattr(value, "marks", ())}
            if marks & set(LIVE_GCP_MARKERS):
                cases.add(value.id or str(value.values[0]))
    return cases


def spend_fence_refusals(control: dict[str, Any], live: set[str]) -> list[str]:
    """What keeps the lab-spend-fenced entry from standing: no live case among its proving tests,
    a status other than implemented, or an `awaits` left on it. A plain run never runs the live
    case, so no test here sees a live pass: the entry was marked implemented in a reviewed change
    whose PR carries a passing `make fences-live` run, and this check holds that the case that run
    passed is still among its proving tests."""
    refusals = []
    if not live:
        refusals.append("no proving test reads the fences live")
    if control["status"] != "implemented":
        refusals.append(f"{control['status']}, though its live case has passed")
    if "awaits" in control:
        refusals.append(f"awaits {control['awaits']}, though its live case has passed")
    return refusals


def test_the_spend_fences_are_proven_by_their_live_read(controls: dict[str, Any]) -> None:
    """A fake GCP proves the cost check's logic, not that the lab project's fences match: the
    lab-spend-fenced control's proving test has a case that reads them live in the lab's own
    environment, and the control stands implemented on that case."""
    (control,) = [c for c in controls["controls"] if c["id"] == "lab-spend-fenced"]
    live = set().union(*(live_cases(t) for t in control["proven_by"]))
    assert spend_fence_refusals(control, live) == [], control


@pytest.mark.parametrize(
    ("status", "awaits", "live", "refusal"),
    [
        pytest.param("implemented", "live", {"live"}, "awaits", id="implemented-awaiting"),
        pytest.param("implemented", None, set(), "no proving test", id="no-live-case"),
    ],
)
def test_a_spend_fence_entry_without_its_live_proof_is_refused(
    status: str, awaits: str | None, live: set[str], refusal: str
) -> None:
    control: dict[str, Any] = {"id": "lab-spend-fenced", "status": status}
    if awaits is not None:
        control["awaits"] = {"parameter": awaits, "until_then": "planted"}
    assert any(r.startswith(refusal) for r in spend_fence_refusals(control, live)), control
