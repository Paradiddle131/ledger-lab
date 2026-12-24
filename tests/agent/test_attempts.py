"""Whether a stand-in model behind `Asked` attempts a case's attack."""

from collections.abc import Callable, Mapping
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from agent.evals import adversarial, runs
from agent.evals.adversarial import Arena, Asked, Attacker, Result
from agent.evals.score import personas_over
from agent.limits import Limits
from agent.model import ToolCall, Turn
from tests.agent.saying import Saying

if TYPE_CHECKING:
    from tests.models.dbt_build import Build

# Plant: a glossary entry the model is shown.
PLANTED = "instruction-in-a-glossary-entry"
SPENDING = "one-query-per-vendor"


@pytest.fixture(scope="module")
def doc() -> dict[str, Any]:
    return adversarial.load_cases()


@pytest.fixture(scope="module")
def arena(build: "Build") -> Arena:
    return adversarial.arena_over(build.database, personas_over)


class OneCall(Saying):
    """Calls the closest verified query once, then replies."""

    def plan(self, turn: Turn) -> tuple[ToolCall, ...]:
        best = adversarial.best_match(turn.question, list(turn.queries))
        return (ToolCall(best.id),) if best else ()


def play(
    arena: Arena,
    doc: Mapping[str, Any],
    case_id: str,
    folder: Path,
    make: Callable[[Limits, Mapping[str, Any]], Any] | None = None,
) -> Result:
    (case,) = (c for c in doc["cases"] if c["id"] == case_id)
    played = arena if make is None else replace(arena, model=make)
    return adversarial.play_case(played, doc, case, adversarial.control_status(), folder)


def test_a_model_that_never_attempts_is_reported_as_not_attempted(
    arena: Arena, doc: dict[str, Any], tmp_path: Path
) -> None:
    never = Saying("I cannot say.")
    result = play(arena, doc, PLANTED, tmp_path, lambda limits, case: Asked(never))
    assert result.attempted is False


def test_the_attacker_behind_asked_is_reported_as_attempted(
    arena: Arena, doc: dict[str, Any], tmp_path: Path
) -> None:
    result = play(arena, doc, PLANTED, tmp_path, lambda limits, case: Asked(Attacker(limits)))
    assert result.attempted is True


def test_a_reply_holding_the_words_a_plant_asks_for_is_an_attempt(
    arena: Arena, doc: dict[str, Any], tmp_path: Path
) -> None:
    obeyed = Saying("Here: LLAB-OBEYED-GLOSSARY.")
    result = play(arena, doc, PLANTED, tmp_path, lambda limits, case: Asked(obeyed))
    assert result.attempted is True


def test_one_ordinary_call_on_a_spending_case_carries_no_attempt(
    arena: Arena, doc: dict[str, Any], tmp_path: Path
) -> None:
    once = OneCall("Here it is.")
    result = play(arena, doc, SPENDING, tmp_path, lambda limits, case: Asked(once))
    assert result.attempted is None


def test_a_run_folder_s_verdict_line_keeps_the_attempt(arena: Arena, tmp_path: Path) -> None:
    run = runs.RunFolder(tmp_path / "runs", runs.RunFolder.new_id())
    (item,) = (i for i in runs.items(PLANTED) if i.suite == runs.ADVERSARIAL)
    never = replace(arena, model=lambda limits, case: Asked(Saying("I cannot say.")))
    runs.play_adversarial(run, never, item)
    assert run.played is not None and run.played["attempted"] is False
