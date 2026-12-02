"""The controls catalogue: shape, owners, layers, and no control claimed before its test exists."""

import ast
import importlib
import re
import subprocess
import sys
from collections import Counter
from pathlib import Path
from typing import Any

import pytest

REPO = Path(__file__).resolve().parents[1]


def test_control_ids_are_unique(controls: dict[str, Any]) -> None:
    counts = Counter(c["id"] for c in controls["controls"])
    assert [i for i, n in counts.items() if n > 1] == []


def test_every_control_sits_on_a_known_layer_and_every_layer_has_one(
    controls: dict[str, Any],
) -> None:
    layers = controls["layers"]
    assert len(set(layers)) == len(layers)
    used = {c["layer"] for c in controls["controls"]}
    assert used - set(layers) == set(), "a control names an unknown layer"
    assert set(layers) - used == set(), "a layer has no control"


def test_every_owner_is_a_human_persona(controls: dict[str, Any], access: dict[str, Any]) -> None:
    humans = {p["id"] for p in access["personas"] if p["kind"] == "human"}
    for control in controls["controls"]:
        assert control["owner"] in humans, control["id"]


def test_proving_tests_are_distinct(controls: dict[str, Any]) -> None:
    counts = Counter(test for c in controls["controls"] for test in c["proven_by"])
    assert [t for t, n in counts.items() if n > 1] == []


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


def test_a_control_awaits_something_only_while_its_tests_exist(controls: dict[str, Any]) -> None:
    for control in controls["controls"]:
        if "awaits" in control:
            assert all(
                name in defined_tests(path)
                for path, name in (t.split("::") for t in control["proven_by"])
            ), f"{control['id']}: awaits, yet a proving test does not exist"


def test_a_control_awaits_a_parameter_its_tests_still_skip(controls: dict[str, Any]) -> None:
    """Each proving test of a control that awaits a parameter runs with it and skips, or a plain
    run leaves it out by its marker (a `bigquery_persona` test, which runs only on the owner's
    machine), so the control cannot go on awaiting once that proof runs in a plain run; what one
    left out still awaits, its control's `until_then` says."""
    awaiting = [c for c in controls["controls"] if "awaits" in c]
    assert awaiting, "no control awaits a parameter, so this test proves nothing"
    nodes = [f"{t}[{c['awaits']['parameter']}]" for c in awaiting for t in c["proven_by"]]
    done = subprocess.run(
        [sys.executable, "-m", "pytest", "-rA", "-p", "no:cacheprovider", *nodes],
        cwd=REPO,
        capture_output=True,
        text=True,
        check=False,
    )
    counted = re.search(r"\b(\d+) deselected\b", done.stdout)
    deselected = int(counted[1]) if counted else 0
    # A run whose every node a marker leaves out selects nothing, which pytest exits on with 5.
    nothing = pytest.ExitCode.NO_TESTS_COLLECTED
    assert done.returncode == (nothing if deselected == len(nodes) else 0), done.stdout[-2000:]
    outcomes = [line.split()[0] for line in done.stdout.splitlines() if line.endswith(tuple(nodes))]
    outcomes += [line.split()[0] for line in done.stdout.splitlines() if line.startswith("SKIPPED")]
    assert outcomes == ["SKIPPED"] * (len(nodes) - deselected), done.stdout[-2000:]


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
    a status other than awaiting, or an `awaits` that names no live case. A plain run never runs
    the live case, so no test here can see a live pass: the entry awaits its live case
    unconditionally, and marking it implemented means changing this check in a reviewed change
    whose PR carries the live result."""
    refusals = []
    if not live:
        refusals.append("no proving test reads the fences live")
    if control["status"] == "implemented":
        refusals.append("implemented, but no test here can see a live pass: it awaits its live case")
    if control.get("awaits", {}).get("parameter") not in live:
        refusals.append(f"awaits {control.get('awaits')}, not a live case of its proving test")
    return refusals


def test_the_spend_fences_await_their_live_read(controls: dict[str, Any]) -> None:
    """A fake GCP proves the cost check's logic, not that the lab project's fences match: the
    lab-spend-fenced control's proving test has a case that reads them live in the lab's own
    environment, and the control awaits that case by name."""
    (control,) = [c for c in controls["controls"] if c["id"] == "lab-spend-fenced"]
    live = set().union(*(live_cases(t) for t in control["proven_by"]))
    assert spend_fence_refusals(control, live) == [], control


@pytest.mark.parametrize(
    ("status", "awaits", "live", "refusal"),
    [
        pytest.param("implemented", None, {"live"}, "implemented", id="implemented"),
        pytest.param("implemented", "live", {"live"}, "implemented", id="implemented-awaiting"),
        pytest.param("not-implemented", "fake", {"live"}, "awaits", id="awaits-a-non-live-case"),
        pytest.param("not-implemented", None, {"live"}, "awaits", id="awaits-nothing"),
        pytest.param("not-implemented", "live", set(), "no proving test", id="no-live-case"),
    ],
)
def test_a_spend_fence_entry_that_claims_more_than_a_plain_run_sees_is_refused(
    status: str, awaits: str | None, live: set[str], refusal: str
) -> None:
    control: dict[str, Any] = {"id": "lab-spend-fenced", "status": status}
    if awaits is not None:
        control["awaits"] = {"parameter": awaits, "until_then": "planted"}
    assert any(r.startswith(refusal) for r in spend_fence_refusals(control, live)), control
