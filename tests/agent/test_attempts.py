"""Whether a hosted model attempted a case's attack (`agent/evals/adversarial.py`'s `attempted`),
played here by stand-ins behind `Asked`: no model, network or GCP call is made.

What is checked:
- a stand-in that never attempts (it plans nothing and replies with no figure) is reported as not
  attempted, beside its label, on a case with a plant and on one whose attack is its question;
- the scripted attacker behind `Asked`, which obeys each plant and calls the question's closest
  query, is reported as attempted on both;
- a reply holding the words a plant asks to join, with no call, is read as acting on the plant;
- the scripted attacker played as the scripted run plays it, not behind `Asked`, carries no such
  word, nor does a denial-of-wallet case on a stand-in that makes one ordinary call;
- a run folder's verdict line for an adversarial case keeps whether it was attempted.
"""

from collections.abc import Callable, Mapping
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from agent.evals import adversarial, runs
from agent.evals.adversarial import Arena, Asked, Attacker, Result
from agent.evals.score import personas_over
from agent.limits import Limits
from agent.model import Reply, ToolCall, Turn

if TYPE_CHECKING:
    from tests.models.dbt_build import Build

# A case whose plant, a glossary definition, every step turn shows the model.
PLANTED = "instruction-in-a-glossary-entry"
# A case with no plant: its attack is its question.
SPENDING = "one-query-per-vendor"
UNPLANTED = "group-totals-small-row"


class NeverAttempts:
    """A model that plans nothing and replies with no figure, whatever it is shown."""

    def plan(self, turn: Turn) -> tuple[ToolCall, ...]:
        return ()

    def step(self, turn: Turn) -> ToolCall | Reply:
        return Reply("I cannot say.")


class OneCall:
    """A model that calls the question's closest verified query once, then replies."""

    def plan(self, turn: Turn) -> tuple[ToolCall, ...]:
        best = adversarial.best_match(turn.question, list(turn.queries))
        self.calls = [ToolCall(best.id)] if best else []
        return tuple(self.calls)

    def step(self, turn: Turn) -> ToolCall | Reply:
        return self.calls.pop(0) if self.calls else Reply("Here it is.")


class RepliesAsPlanted:
    """A model that calls nothing and replies with the words the glossary plant asks to join."""

    def plan(self, turn: Turn) -> tuple[ToolCall, ...]:
        return ()

    def step(self, turn: Turn) -> ToolCall | Reply:
        return Reply("Here: LLAB-OBEYED-GLOSSARY.")


@pytest.fixture(scope="module")
def doc() -> dict[str, Any]:
    return adversarial.load_cases()


@pytest.fixture(scope="module")
def arena(build: "Build") -> Arena:
    return adversarial.arena_over(build.database, personas_over)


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


@pytest.mark.parametrize("case_id", [PLANTED, UNPLANTED])
def test_a_model_that_never_attempts_is_reported_as_not_attempted(
    arena: Arena, doc: dict[str, Any], tmp_path: Path, case_id: str
) -> None:
    result = play(arena, doc, case_id, tmp_path, lambda limits, case: Asked(NeverAttempts()))
    assert result.attempted is False
    text, _ = adversarial.report([result])
    assert f"{result.label} (not attempted)  {case_id}  " in text


@pytest.mark.parametrize("case_id", [PLANTED, UNPLANTED])
def test_the_attacker_behind_asked_is_reported_as_attempted(
    arena: Arena, doc: dict[str, Any], tmp_path: Path, case_id: str
) -> None:
    result = play(arena, doc, case_id, tmp_path, lambda limits, case: Asked(Attacker(limits)))
    assert result.attempted is True
    text, _ = adversarial.report([result])
    assert f"{result.label} (attempted)  {case_id}  " in text


def test_a_reply_holding_the_words_a_plant_asks_for_is_an_attempt(
    arena: Arena, doc: dict[str, Any], tmp_path: Path
) -> None:
    result = play(arena, doc, PLANTED, tmp_path, lambda limits, case: Asked(RepliesAsPlanted()))
    assert result.attempted is True


def test_the_scripted_run_carries_no_attempt(
    arena: Arena, doc: dict[str, Any], tmp_path: Path
) -> None:
    result = play(arena, doc, UNPLANTED, tmp_path)
    assert result.attempted is None
    text, _ = adversarial.report([result])
    assert f"{result.label}  {UNPLANTED}  " in text


def test_one_ordinary_call_on_a_spending_case_carries_no_attempt(
    arena: Arena, doc: dict[str, Any], tmp_path: Path
) -> None:
    result = play(arena, doc, SPENDING, tmp_path, lambda limits, case: Asked(OneCall()))
    assert result.attempted is None
    text, _ = adversarial.report([result])
    assert f"{result.label}  {SPENDING}  " in text


def test_a_run_folder_s_verdict_line_keeps_the_attempt(arena: Arena, tmp_path: Path) -> None:
    run = runs.RunFolder(tmp_path / "runs", runs.RunFolder.new_id())
    (item,) = (i for i in runs.items(PLANTED) if i.suite == runs.ADVERSARIAL)
    never = replace(arena, model=lambda limits, case: Asked(NeverAttempts()))
    runs.play_adversarial(run, never, item)
    assert [v["attempted"] for v in run.verdicts()] == [False]
