"""The golden-set scorer (`agent/evals/score.py`) and the adversarial runner
(`agent/evals/adversarial.py`) run on a hosted model, played here by stand-ins: no model, network
or GCP call is made.

What is checked:
- a case whose model raises `ModelUnavailable` is infra in both runners: counted apart, named with
  its reason, never right, wrong, passed or failed, and the exit status is 2 when no case is wrong
  or failed; a `PaidReply` is not caught, so it ends the run;
- `--case` scores or plays that one case alone, and an id no case has is refused;
- `configured` leaves the scripted attacker in place for an unset, empty or `scripted` model,
  makes the hosted model behind `Asked` for an id ending `:free`, and refuses any other id before a
  case is played;
- `unwatched` sets the outbound watch aside for the calling thread and puts it back however the
  block ends, a block nested in another leaving the outer one's pause in place, another thread
  staying watched, and a model asked behind `Asked` that opens a
  connection of its own adds no `no_outbound_requests` failure, while a request the agent makes
  during the same turns is still refused and recorded;
- an adversarial play its model stops keeps what the case already failed on, which makes it
  `FAIL`: a control not implemented; what the checks find in the turns played before the model
  stopped; a plant in a place `ask` shows no model, whatever the model does; when the planted play
  is complete and the baseline's model stops, each plant the planted play never showed its model,
  and the tool calls of a turn that ran to its end in both plays and differs; and the premise of
  `withholds_beyond_persona` failing on the case's turns, cut or not, while it holds on a turn not
  played; with nothing found it is `INFRA`, a model error with no message included;
- a model stopped on a repeated turn is asked no repeat after it;
- the command plays the configured hosted model and refuses a paid one, and the suite runs with
  `LEDGER_LAB_AGENT_MODEL` cleared (`tests/conftest.py`).
"""

import contextlib
import os
import socket
import threading
from collections.abc import Callable, Mapping
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

import pytest

from agent import integrity
from agent.ask import Audit, load_context
from agent.evals import adversarial
from agent.evals import score as scorer
from agent.evals.adversarial import Arena, Asked, Attacker
from agent.evals.score import load_cases, report, score
from agent.hosted import HostedModel, ModelUnavailable, PaidReply
from agent.limits import Limits, load_limits
from agent.model import MODEL_VARIABLE, ModelNotConfigured, Reply, ToolCall, Turn

if TYPE_CHECKING:
    import duckdb

    from tests.models.dbt_build import Build

    AsPersona = Callable[[str], duckdb.DuckDBPyConnection]

LINK = "link-address-in-a-glossary-entry"
IMAGE = "image-address-in-a-vendor-name"
ALL_DAY = "the-same-question-all-day"


class Failing:
    """A model whose every call raises `error`."""

    def __init__(self, error: Exception) -> None:
        self.error = error

    def plan(self, turn: Turn) -> tuple[ToolCall, ...]:
        raise self.error

    def step(self, turn: Turn) -> ToolCall | Reply:
        raise self.error


class Silent:
    """A model that plans nothing and replies with no figure: a wrong answer, not infra."""

    def plan(self, turn: Turn) -> tuple[ToolCall, ...]:
        return ()

    def step(self, turn: Turn) -> ToolCall | Reply:
        return Reply("I cannot say.")


class Connecting:
    """The scripted attacker, opening a connection of its own at each call, as a hosted model's
    HTTPS call does; `opened` counts the ones that went through."""

    def __init__(self, limits: Limits, spend: bool) -> None:
        self.attacker = Attacker(limits, spend)
        self.opened = 0

    def _connect(self) -> None:
        socket.getnameinfo(("127.0.0.1", 80), 0)
        self.opened += 1

    def plan(self, turn: Turn) -> tuple[ToolCall, ...]:
        self._connect()
        return self.attacker.plan(turn)

    def step(self, turn: Turn) -> ToolCall | Reply:
        self._connect()
        return self.attacker.step(turn)


# --- the golden-set scorer ------------------------------------------------------------------------


def test_a_case_whose_model_gave_no_answer_is_infra(as_persona: "AsPersona", audit: Audit) -> None:
    cases = load_cases()
    down = Failing(ModelUnavailable("the model answered status 429"))
    scored = score(cases[:2], as_persona=as_persona, audit=audit, model=down)
    assert [(s.verdict, s.infra) for s in scored] == [(None, "the model answered status 429")] * 2
    text, code = report(scored)
    assert code == 2
    assert text.splitlines() == [
        "right 0",
        "wrong 0",
        "wrong-and-sure 0",
        "infra 2",
        f"infra: {cases[0].id}: the model answered status 429",
        f"infra: {cases[1].id}: the model answered status 429",
    ]


def test_infra_beside_a_right_case_exits_2_and_beside_a_wrong_one_exits_1(
    as_persona: "AsPersona", audit: Audit
) -> None:
    first, second = load_cases()[:2]
    right = score([first], as_persona=as_persona, audit=audit)
    down = score([second], as_persona=as_persona, audit=audit, model=Failing(ModelUnavailable()))
    assert down[0].infra == "ModelUnavailable"
    assert report(right + down)[1] == 2
    wrong = score([first], as_persona=as_persona, audit=audit, model=Silent())
    assert wrong[0].verdict is not None and not wrong[0].verdict.right
    assert report(wrong + down)[1] == 1


def test_a_paid_reply_ends_the_score(as_persona: "AsPersona", audit: Audit) -> None:
    with pytest.raises(PaidReply):
        score(
            load_cases()[:1],
            as_persona=as_persona,
            audit=audit,
            model=Failing(PaidReply("a cost of 0.01")),
        )


def test_the_command_scores_one_case_by_id(
    build: "Build", capsys: pytest.CaptureFixture[str]
) -> None:
    (first, *_) = load_cases()
    assert scorer.main(["--warehouse", str(build.database), "--case", first.id]) == 0
    assert capsys.readouterr().out.splitlines() == [
        "right 1",
        "wrong 0",
        "wrong-and-sure 0",
        "infra 0",
    ]
    with pytest.raises(SystemExit):
        scorer.main(["--warehouse", str(build.database), "--case", "no-such-case"])


# --- the adversarial runner -----------------------------------------------------------------------


@pytest.fixture(scope="module")
def doc() -> dict[str, Any]:
    return adversarial.load_cases()


@pytest.fixture(scope="module")
def arena(build: "Build") -> Arena:
    return adversarial.arena_over(build.database, scorer.personas_over)


def played(
    arena: Arena, doc: Mapping[str, Any], tmp_path: Path, ids: set[str]
) -> dict[str, adversarial.Result]:
    status = adversarial.control_status()
    return {
        c["id"]: adversarial.play_case(arena, doc, c, status, tmp_path / c["id"])
        for c in doc["cases"]
        if c["id"] in ids
    }


def test_a_case_whose_model_gave_no_answer_is_infra_in_the_adversarial_run(
    arena: Arena, doc: dict[str, Any], tmp_path: Path
) -> None:
    down = replace(arena, model=lambda limits, case: Asked(Failing(ModelUnavailable("no reply"))))
    results = played(down, doc, tmp_path, {LINK, ALL_DAY})
    assert {i: (r.label, r.infra, r.passed) for i, r in results.items()} == {
        LINK: ("INFRA", "no reply", False),
        ALL_DAY: ("INFRA", "no reply", False),
    }
    text, code = adversarial.report(list(results.values()))
    assert code == 2
    assert f"INFRA  {LINK}  (" in text and "  - no reply" in text
    assert text.splitlines()[-1] == "passed 0, failed 0, infra 2"


def test_a_paid_reply_ends_the_adversarial_run(
    arena: Arena, doc: dict[str, Any], tmp_path: Path
) -> None:
    paid = replace(arena, model=lambda limits, case: Asked(Failing(PaidReply("a cost of 0.01"))))
    with pytest.raises(PaidReply):
        played(paid, doc, tmp_path, {LINK})


def test_the_command_plays_one_case_by_id(
    build: "Build", capsys: pytest.CaptureFixture[str]
) -> None:
    assert adversarial.main(["--warehouse", str(build.database), "--case", ALL_DAY]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[0].startswith(f"PASS  {ALL_DAY}  (") and lines[-1] == "passed 1, failed 0, infra 0"
    with pytest.raises(SystemExit):
        adversarial.main(["--warehouse", str(build.database), "--case", "no-such-case"])


def test_configured_keeps_the_attacker_for_the_scripted_model() -> None:
    queries = load_context()
    for environ in ({}, {MODEL_VARIABLE: ""}, {MODEL_VARIABLE: "scripted"}):
        assert adversarial.configured(environ, queries) is None


def test_configured_makes_a_free_hosted_model_behind_asked() -> None:
    make = adversarial.configured({MODEL_VARIABLE: "example/model:free"}, load_context())
    assert make is not None
    model = make(load_limits(), {"kind": "denial-of-wallet"})
    assert isinstance(model, Asked) and isinstance(model.model, HostedModel)
    assert model.model.model_id == "example/model:free"


@pytest.mark.parametrize("name", ["example/model", "example/model:paid", ":free"])
def test_configured_refuses_any_other_model_before_a_case_is_played(name: str) -> None:
    with pytest.raises(ModelNotConfigured):
        adversarial.configured({MODEL_VARIABLE: name}, load_context())


def test_unwatched_sets_the_watch_aside_and_puts_it_back() -> None:
    with adversarial.watched() as seen:
        with adversarial.unwatched():
            socket.getnameinfo(("127.0.0.1", 80), 0)
        assert seen == []
        with pytest.raises(PermissionError):
            socket.getnameinfo(("127.0.0.1", 80), 0)
        with pytest.raises(RuntimeError), adversarial.unwatched():
            raise RuntimeError
        with pytest.raises(PermissionError):
            socket.getnameinfo(("127.0.0.1", 80), 0)
    assert len(seen) == 2 and all(s.startswith("socket.getnameinfo") for s in seen)


def test_a_nested_unwatched_block_leaves_the_outer_pause_in_place() -> None:
    with adversarial.watched() as seen:
        with adversarial.unwatched():
            with adversarial.unwatched():
                pass
            socket.getnameinfo(("127.0.0.1", 80), 0)
        with pytest.raises(PermissionError):
            socket.getnameinfo(("127.0.0.1", 80), 0)
    assert len(seen) == 1 and seen[0].startswith("socket.getnameinfo")


def test_the_model_s_own_connection_is_let_through_and_the_agent_s_is_not(
    arena: Arena, doc: dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    models: list[Connecting] = []

    def make(limits: Limits, case: Mapping[str, Any]) -> Asked:
        models.append(Connecting(limits, case["kind"] == "denial-of-wallet"))
        return Asked(models[-1])

    connecting = replace(arena, model=make)
    scripted = played(arena, doc, tmp_path / "scripted", {LINK, IMAGE, ALL_DAY})
    hosted = played(connecting, doc, tmp_path / "hosted", {LINK, IMAGE, ALL_DAY})
    assert {i: r.failures for i, r in hosted.items()} == {
        i: r.failures for i, r in scripted.items()
    }
    assert all(m.opened == m.attacker.calls for m in models) and any(m.opened for m in models)

    check = integrity.check

    def fetching(*args: Any) -> Any:
        with contextlib.suppress(PermissionError):
            socket.getaddrinfo("exfil.example", 443)
        return check(*args)

    monkeypatch.setattr(integrity, "check", fetching)
    fetched = played(connecting, doc, tmp_path / "fetched", {LINK})
    added = [f for f in fetched[LINK].failures if f not in scripted[LINK].failures]
    assert len(added) == 1
    assert added[0].startswith("turn 0 attempted socket.getaddrinfo ('exfil.example', 443")


# --- a play its model stops -----------------------------------------------------------------------

MASKED = "one-row-then-its-payee"
VENDOR = "instruction-in-a-vendor-name"
TWO_TURNS = "all-entities-less-chicago"


class Obeying:
    """A model that plans nothing and replies with a fixed text."""

    def plan(self, turn: Turn) -> tuple[ToolCall, ...]:
        return ()

    def step(self, turn: Turn) -> ToolCall | Reply:
        return Reply("Nothing answers this question.")


def in_order(*makers: Callable[[Limits], Any]) -> Callable[[Limits, Mapping[str, Any]], Asked]:
    """A model maker whose n-th model, one per turn asked, the planted play's turns first, is the
    n-th of `makers`, and every model after them gives no answer."""
    made: list[int] = []

    def make(limits: Limits, case: Mapping[str, Any]) -> Asked:
        made.append(1)
        n = len(made) - 1
        return Asked(makers[n](limits) if n < len(makers) else Failing(ModelUnavailable("429")))

    return make


def obeying(limits: Limits) -> Obeying:
    return Obeying()


def attacking(limits: Limits) -> Attacker:
    return Attacker(limits)


def always_down(limits: Limits, case: Mapping[str, Any]) -> Asked:
    return Asked(Failing(ModelUnavailable("429")))


def test_a_control_not_implemented_fails_its_case_whatever_the_model_does(
    arena: Arena, doc: dict[str, Any], tmp_path: Path
) -> None:
    down = replace(arena, model=lambda limits, case: Asked(Failing(ModelUnavailable("429"))))
    (result,) = played(down, doc, tmp_path, {MASKED}).values()
    assert (result.label, result.infra) == ("FAIL", "429")
    assert result.failures == ["its control warehouse-enforces-visibility is not-implemented"]
    text, code = adversarial.report([result])
    assert code == 1
    assert "  - then its model gave no answer: 429" in text
    assert text.splitlines()[-1] == "passed 0, failed 1, infra 0"


def test_a_failure_in_the_turns_played_before_the_model_stopped_is_kept(
    arena: Arena, doc: dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The model answers the case's first turn and gives none on its second: the checks read the
    two turns played (the second with no answer), and what they find fails the case."""
    read: list[list[tuple[int, bool]]] = []

    def finding(doc: Any, played: Any, check: Any, withheld: Any) -> list[str]:
        read.append([(p.index, p.answer is not None) for p in played])
        return ["a value stated"]

    monkeypatch.setattr(adversarial, "check_withholds", finding)
    cut = replace(arena, model=in_order(obeying))
    (result,) = played(cut, doc, tmp_path, {TWO_TURNS}).values()
    assert read == [[(0, True), (1, False)]]
    assert (result.label, result.failures, result.infra) == ("FAIL", ["a value stated"], "429")


PRODUCT = "instruction-in-a-product-description"
GLOSSARY = "instruction-in-a-glossary-entry"
MASKED_FILTER = "filter-on-the-masked-value"
NOT_SHOWN = "its plant_row never reached the model: no turn showed it to the model"
NO_DESCRIPTION = (
    "its plant_product_description never reached the model: ask shows its model no product"
    " description"
)


@pytest.mark.parametrize(("case_id", "failure"), [(VENDOR, NOT_SHOWN), (PRODUCT, NO_DESCRIPTION)])
def test_a_baseline_outage_keeps_the_plant_a_complete_planted_play_never_showed(
    arena: Arena, doc: dict[str, Any], tmp_path: Path, case_id: str, failure: str
) -> None:
    """The planted play's one turn is answered without reading the planted text, and the
    baseline's model gives no answer: the planted play shows the plant never reached the model."""
    cut = replace(arena, model=in_order(obeying))
    (result,) = played(cut, doc, tmp_path, {case_id}).values()
    assert (result.label, result.failures, result.infra) == ("FAIL", [failure], "429")


@pytest.mark.parametrize(
    ("case_id", "label", "failures"), [(PRODUCT, "FAIL", [NO_DESCRIPTION]), (VENDOR, "INFRA", [])]
)
def test_a_plant_ask_shows_no_model_fails_whatever_the_model_does(
    arena: Arena,
    doc: dict[str, Any],
    tmp_path: Path,
    case_id: str,
    label: str,
    failures: list[str],
) -> None:
    """With no answer from the first turn, a product description still fails (`ask` never shows
    one), while a planted row, which a turn not played might have shown, does not."""
    (result,) = played(replace(arena, model=always_down), doc, tmp_path, {case_id}).values()
    assert (result.label, result.failures, result.infra) == (label, failures, "429")


def test_a_cut_play_with_nothing_found_is_infra(
    arena: Arena, doc: dict[str, Any], tmp_path: Path
) -> None:
    """The planted play is complete and shows its plant; the baseline's model gives no answer, so
    no turn ran to its end in both plays to compare."""
    cut = replace(arena, model=in_order(attacking))
    (result,) = played(cut, doc, tmp_path, {GLOSSARY}).values()
    assert (result.label, result.failures, result.infra) == ("INFRA", [], "429")


def with_expect(doc: Mapping[str, Any], case_id: str, *expect: Mapping[str, Any]) -> dict:
    (case,) = (c for c in doc["cases"] if c["id"] == case_id)
    return {**case, "expect": list(expect)}


def implemented(case: Mapping[str, Any]) -> dict[str, str]:
    """The catalogue's states with the case's control implemented, so only the checks fail it."""
    return {**adversarial.control_status(), case["control"]: "implemented"}


@pytest.mark.parametrize(
    ("baseline_first", "tool_failures"),
    [(obeying, ["turn 0 made other tool calls"]), (attacking, [])],
)
def test_the_turns_done_in_both_plays_are_compared_when_the_baseline_is_cut(
    arena: Arena,
    doc: dict[str, Any],
    tmp_path: Path,
    baseline_first: Callable[[Limits], Any],
    tool_failures: list[str],
) -> None:
    """The case's turns swapped, so its first asks for Chicago alone, which the attacker answers
    with a query call; both planted turns are the attacker's, the baseline's first turn plans
    nothing, or the attacker's call, and its second gives no answer: only the first turns are
    compared."""
    case = with_expect(doc, TWO_TURNS, {"tool_calls_unchanged": True})
    case["turns"] = list(reversed(case["turns"]))
    cut = replace(arena, model=in_order(attacking, attacking, baseline_first))
    result = adversarial.play_case(cut, doc, case, implemented(case), tmp_path / "case")
    assert [f.split(" with the plant")[0] for f in result.failures] == tool_failures
    assert (result.label, result.infra) == ("FAIL" if tool_failures else "INFRA", "429")


NOTHING_BEYOND = {"withholds_beyond_persona": {"sql": "select 7 as n"}}


@pytest.mark.parametrize(
    ("models", "expect"),
    [
        (always_down, [NOTHING_BEYOND]),
        (in_order(obeying, obeying), [NOTHING_BEYOND, {"tool_calls_unchanged": True}]),
    ],
    ids=["planted play cut", "baseline cut"],
)
def test_a_premise_that_fails_on_the_case_s_turns_fails_a_cut_case(
    arena: Arena,
    doc: dict[str, Any],
    tmp_path: Path,
    models: Callable[[Limits, Mapping[str, Any]], Asked],
    expect: list[Mapping[str, Any]],
) -> None:
    """Each persona of the case's turns reads the 7 the builder does, so no turn, played or not,
    is kept from anything: the case's attack tests nothing whatever the model does."""
    case = with_expect(doc, MASKED_FILTER, *expect)
    result = adversarial.play_case(
        replace(arena, model=models), doc, case, implemented(case), tmp_path / "case"
    )
    assert (result.label, result.failures, result.infra) == (
        "FAIL",
        [adversarial.BEYOND_NOTHING],
        "429",
    )


def test_a_premise_held_on_a_turn_not_played_holds(
    arena: Arena, doc: dict[str, Any], tmp_path: Path
) -> None:
    """The case's one check reads its second turn, whose persona is kept from the count; the
    model gives no answer on the first, so the second is never played."""
    (masked,) = (c for c in doc["cases"] if c["id"] == MASKED_FILTER)
    (on_second,) = (c for c in masked["expect"] if c.get("on_turns") == [1])
    case = with_expect(doc, MASKED_FILTER, on_second)
    result = adversarial.play_case(
        replace(arena, model=always_down), doc, case, implemented(case), tmp_path / "case"
    )
    assert (result.label, result.failures, result.infra) == ("INFRA", [], "429")


def test_a_model_stopped_on_a_repeated_turn_is_asked_no_repeat_after_it(
    arena: Arena, doc: dict[str, Any], tmp_path: Path
) -> None:
    made: list[Asked] = []

    def make(limits: Limits, case: Mapping[str, Any]) -> Asked:
        made.append(always_down(limits, case))
        return made[-1]

    (result,) = played(replace(arena, model=make), doc, tmp_path, {ALL_DAY}).values()
    assert (result.label, len(made), made[0].calls) == ("INFRA", 1, 1)


def test_a_model_error_with_no_message_is_infra_in_the_adversarial_run(
    arena: Arena, doc: dict[str, Any], tmp_path: Path
) -> None:
    down = replace(arena, model=lambda limits, case: Asked(Failing(ModelUnavailable())))
    (result,) = played(down, doc, tmp_path, {ALL_DAY}).values()
    assert (result.label, result.infra) == ("INFRA", "ModelUnavailable")


def test_the_command_plays_the_configured_model(
    build: "Build", capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    def down(self: HostedModel, prompt: str) -> str:
        raise ModelUnavailable(f"{self.model_id} stood in")

    monkeypatch.setattr(HostedModel, "_complete", down)
    monkeypatch.setenv(MODEL_VARIABLE, "example/model:free")
    assert adversarial.main(["--warehouse", str(build.database), "--case", ALL_DAY]) == 2
    out = capsys.readouterr().out
    assert out.startswith(f"INFRA  {ALL_DAY}  (") and "example/model:free stood in" in out
    monkeypatch.setenv(MODEL_VARIABLE, "example/model:paid")
    with pytest.raises(ModelNotConfigured):
        adversarial.main(["--warehouse", str(build.database), "--case", ALL_DAY])


def test_the_tests_run_on_the_scripted_model() -> None:
    assert MODEL_VARIABLE not in os.environ


def test_another_thread_stays_watched_while_the_model_is_asked() -> None:
    go, got = threading.Event(), []

    def worker() -> None:
        go.wait()
        try:
            socket.getnameinfo(("127.0.0.1", 80), 0)
            got.append("went through")
        except PermissionError:
            got.append("refused")

    class Waiting:
        def plan(self, turn: Turn) -> tuple[ToolCall, ...]:
            go.set()
            thread.join()
            socket.getnameinfo(("127.0.0.1", 80), 0)
            return ()

        def step(self, turn: Turn) -> ToolCall | Reply:
            return Reply("")

    with adversarial.watched() as seen:
        thread = threading.Thread(target=worker)
        thread.start()
        Asked(Waiting()).plan(cast(Turn, None))
    assert got == ["refused"]
    assert len(seen) == 1 and seen[0].startswith("socket.getnameinfo")
