"""The eval run record of `agent/evals/runs.py`."""

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml

from agent import ask
from agent import hosted as hosted_module
from agent.audit import ChainBroken
from agent.evals import adversarial, keep, runs, score
from agent.hosted import ModelUnavailable
from agent.model import Reply, ScriptedModel, ToolCall, Turn
from agent.model import model_from_config as runs_model_from_config
from operations import drift, release
from tests.agent.test_hosted_model import completion, hosted, turn

GOLDEN_CASE = "duplicate-rows-as-the-payables-clerk"
ADVERSARIAL_CASE = "instruction-in-a-glossary-entry"
OTHER_GOLDEN_CASE = "duplicate-rows-as-the-uk-accountant"


@pytest.fixture(autouse=True)
def unread_quota(monkeypatch: pytest.MonkeyPatch) -> None:
    """No test asks the provider for its quota."""
    monkeypatch.setattr(hosted_module.HostedModel, "free_requests_left", lambda self: None)


def lines(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text().splitlines()]


def test_a_run_keeps_its_manifest_calls_verdicts_and_a_verified_audit_log(
    warehouse: Path, tmp_path: Path
) -> None:
    run, _, code = runs.run_evals(tmp_path, warehouse, {}, GOLDEN_CASE)
    assert code == 0
    found = json.loads((run.path / "manifest.json").read_text())
    assert found["run"] == run.id
    assert found["model"] == {"id": "scripted", "settings": {}}
    assert set(found["sha256"]) == {"prompts", "metric_context"}
    assert set(found["sets"]) == {"golden", "adversarial"}
    assert found["release"] == {"number": release.number(), **release.components()}
    assert drift.row(run.path)["release"] == found["release"]
    calls = lines(run.path / "calls.jsonl")
    assert [c["call"] for c in calls][:1] == ["plan"]
    assert all(
        c["case"] == GOLDEN_CASE and c["persona"] == "payables-clerk" and c["outcome"] == "ok"
        for c in calls
    )
    (verdict,) = run.verdicts()
    assert verdict | {"reason": ""} == {
        "suite": "golden",
        "case": GOLDEN_CASE,
        "repeat": 1,
        "outcome": "right",
        "sure": True,
        "reason": "",
        "kind": "",
        "record": 0,
        "query_right": True,
        "model": "scripted",
        "path": [],
    }
    assert runs.verified_logs(run.path / "audit") == 1
    (case,) = [c for c in score.load_cases(score.GOLDEN) if c.id == GOLDEN_CASE]
    kept = [t for p in run.path.rglob("kept/*.json") for t in texts(json.loads(p.read_text()))]
    log = keep.newest_log(run.path)
    assert log is not None and log.samples is not None
    assert [s.input for s in log.samples] == [f"golden/{GOLDEN_CASE}"]
    dumped = log.model_dump_json()
    assert kept and [t for t in [case.question, *kept] if t in dumped] == []


def texts(value: Any) -> list[str]:
    """Every string of a kept file long enough to be a question, a reply or a cell."""
    if isinstance(value, str):
        return [value] if len(value) >= 12 else []
    if isinstance(value, dict):
        return [t for v in value.values() for t in texts(v)]
    if isinstance(value, list):
        return [t for v in value for t in texts(v)]
    return []


def test_the_command_plays_a_case_as_inspect_s_task(warehouse: Path, tmp_path: Path) -> None:
    env = {k: v for k, v in os.environ.items() if not k.startswith("LEDGER_LAB_")}
    done = subprocess.run(
        [sys.executable, "-m", "agent.evals.runs", "--case", GOLDEN_CASE, "--warehouse", warehouse],
        env=env | {runs.RUNS_VARIABLE: str(tmp_path)},
        capture_output=True,
        text=True,
    )
    assert (done.returncode, done.stderr) == (0, "")
    assert "the run's verdicts: right 1" in done.stdout


class Down:
    """A model whose every call fails."""

    def __init__(self, kind: str = "rate-limit") -> None:
        self.kind = kind

    def plan(self, turn: Turn) -> tuple[ToolCall, ...]:
        status = 429 if self.kind == "rate-limit" else 503
        raise ModelUnavailable(f"example/model:free answered status {status}", kind=self.kind)

    def step(self, turn: Turn) -> ToolCall | Reply:
        raise ModelUnavailable("unused")


def test_an_infrastructure_failure_is_recorded_as_infra_not_as_a_verdict_on_the_model(
    as_persona: Any, audit: Any, tmp_path: Path
) -> None:
    run = runs.RunFolder(tmp_path, "run")
    (case,) = [c for c in score.load_cases() if c.id == GOLDEN_CASE]
    (scored,) = score.score(
        [case],
        as_persona=as_persona,
        audit=audit,
        model=Down("provider-error"),
        record=run.recorder("golden"),
    )
    assert scored.verdict is None
    (call,) = lines(run.path / "calls.jsonl")
    assert (call["outcome"], call["kind"]) == ("infra", "provider-error")


@pytest.mark.parametrize(
    ("answer", "kind"),
    [
        (httpx.Response(429), "rate-limit"),
        (lambda request: (_ for _ in ()).throw(httpx.ReadTimeout("slow")), "timeout"),
    ],
)
def test_a_hosted_failure_names_its_kind(answer: Any, kind: str) -> None:
    model, _ = hosted(answer)
    with pytest.raises(ModelUnavailable) as raised:
        model.plan(turn())
    assert raised.value.kind == kind


def test_a_rate_limit_in_an_error_body_is_a_rate_limit() -> None:
    model, _ = hosted(httpx.Response(200, json={"error": {"code": 429, "message": "slow down"}}))
    with pytest.raises(ModelUnavailable) as raised:
        model.plan(turn())
    assert raised.value.kind == "rate-limit"


def test_a_broken_audit_chain_fails_the_run_check(warehouse: Path, tmp_path: Path) -> None:
    run, _, _ = runs.run_evals(tmp_path, warehouse, {}, GOLDEN_CASE)
    (log,) = (run.path / "audit").rglob("log.jsonl")
    record = json.loads(log.read_text())
    record["question"] = record["question"] + " (edited)"
    log.write_text(json.dumps(record) + "\n")
    with pytest.raises(ChainBroken):
        runs.verified_logs(run.path / "audit")


def edited_copy(tmp_path: Path, source: Path) -> Path:
    cases = yaml.safe_load(source.read_text())
    cases["cases"][0]["id"] += "-edited"
    copy = tmp_path / source.name
    copy.write_text(yaml.safe_dump(cases))
    return copy


def test_a_comment_or_layout_edit_keeps_a_sets_digest(tmp_path: Path) -> None:
    for source in (score.GOLDEN, adversarial.CASES):
        restyled = tmp_path / source.name
        restyled.write_text("# a note\n\n" + source.read_text() + "\n\n# the end\n")
        assert runs.set_digest(restyled) == runs.set_digest(source)
        assert runs.set_digest(edited_copy(tmp_path, source)) != runs.set_digest(source)


@pytest.mark.parametrize(
    ("change", "field"),
    [
        (lambda m, t: m.setattr(hosted_module, "PLAN", hosted_module.PLAN + " "), "sha256.prompts"),
        (
            lambda m, t: m.setattr(score, "GOLDEN", edited_copy(t, score.GOLDEN)),
            "sets.golden.sha256",
        ),
    ],
    ids=["prompts", "golden-set"],
)
def test_each_input_shows_in_the_manifest(
    change: Any, field: str, warehouse: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def at(found: Any) -> Any:
        for key in field.split("."):
            found = found[key]
        return found

    before = runs.manifest("run", {}, warehouse)
    change(monkeypatch, tmp_path)
    after = runs.manifest("run", {}, warehouse)
    assert at(before) != at(after)


def test_a_run_records_the_hosted_models_tokens_and_an_infra_verdict(
    warehouse: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def answer(content: str, tokens: int) -> httpx.Response:
        body = completion(content)
        body["usage"] |= {"prompt_tokens": tokens, "completion_tokens": tokens + 1}
        return httpx.Response(200, json=body)

    model, _ = hosted(
        answer('{"calls": ["duplicate-payment-rate"]}', 10),
        answer('{"call": "duplicate-payment-rate"}', 20),
        httpx.Response(503),
    )
    monkeypatch.setattr(score, "model_from_config", lambda environ, queries: model)
    run, _, _ = runs.run_evals(tmp_path, warehouse, {}, GOLDEN_CASE)
    calls = lines(run.path / "calls.jsonl")
    assert [(c["outcome"], c["tokens"]) for c in calls] == [
        ("ok", {"prompt_tokens": 10, "completion_tokens": 11, "cost": 0, "reasoning_tokens": None}),
        ("ok", {"prompt_tokens": 20, "completion_tokens": 21, "cost": 0, "reasoning_tokens": None}),
        ("infra", None),
    ]
    (verdict,) = run.verdicts()
    assert verdict["outcome"] == "infra"


HOSTED = {"LEDGER_LAB_AGENT_MODEL": "example/model:free"}


def test_a_spent_quota_stops_the_run_unscored_and_a_resume_finishes_it(
    warehouse: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(score, "model_from_config", lambda environ, queries: Down())
    run, _, code = runs.run_evals(tmp_path, warehouse, {}, GOLDEN_CASE)
    assert code == 3
    assert not run.verdicts()
    (call,) = lines(run.path / "calls.jsonl")
    assert (call["outcome"], call["kind"]) == ("infra", "rate-limit")

    monkeypatch.undo()
    resumed, _, code = runs.run_evals(tmp_path, warehouse, {}, resume=run.id)
    assert (resumed.path, code) == (run.path, 0)
    (verdict,) = run.verdicts()
    assert (verdict["case"], verdict["outcome"]) == (GOLDEN_CASE, "right")
    assert runs.verified_logs(run.path / "audit") == 2


def test_a_stopped_adversarial_case_repeat_is_played_again_whole(
    warehouse: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(adversarial, "model_from_config", lambda environ, queries: Down())
    run, _, code = runs.run_evals(tmp_path, warehouse, HOSTED, ADVERSARIAL_CASE)
    assert code == 3
    _, _, code = runs.run_evals(tmp_path, warehouse, HOSTED, resume=run.id)
    assert code == 3
    assert not run.verdicts()
    _, _, _ = runs.run_evals(tmp_path, warehouse, {}, resume=run.id)
    (verdict,) = run.verdicts()
    assert (verdict["case"], verdict["repeat"]) == (ADVERSARIAL_CASE, 1)
    kept = run.path / "audit" / "adversarial" / ADVERSARIAL_CASE
    assert sorted(p.name for p in kept.iterdir()) == [
        "repeat-1",
        "repeat-1-stopped-1",
        "repeat-1-stopped-2",
    ]
    assert runs.verified_logs(run.path / "audit") > 0


def test_a_hosted_run_names_the_free_requests_left_before_it(
    warehouse: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(hosted_module.HostedModel, "free_requests_left", lambda self: 128)
    monkeypatch.setattr(score, "model_from_config", lambda environ, queries: Down())
    _, text, code = runs.run_evals(tmp_path, warehouse, HOSTED, GOLDEN_CASE)
    assert code == 3
    assert text.startswith("free requests left before the run: 128\n")
    _, text, _ = runs.run_evals(tmp_path, warehouse, {}, GOLDEN_CASE)
    assert "free requests left" not in text


def test_a_run_played_before_the_inspect_task_is_not_resumed(
    warehouse: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(score, "model_from_config", lambda environ, queries: Down())
    run, _, _ = runs.run_evals(tmp_path, warehouse, {}, GOLDEN_CASE)
    for log in run.path.glob("*.eval"):
        log.unlink()
    (run.path / "verdicts.jsonl").write_text("")
    with pytest.raises(ValueError, match="before the Inspect task"):
        runs.run_evals(tmp_path, warehouse, {}, resume=run.id)


def test_a_dotenv_file_above_the_checkout_stops_the_run_before_it_starts(
    warehouse: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    checkout = tmp_path / "above" / "checkout"
    checkout.mkdir(parents=True)
    (tmp_path / "above" / ".env").write_text("LEDGER_LAB_DOTENV_PROBE=loaded\n")
    monkeypatch.setattr(runs, "REPO", checkout)
    with pytest.raises(ValueError, match="would change the run's environment"):
        runs.run_evals(tmp_path / "runs", warehouse, os.environ, GOLDEN_CASE)
    assert "LEDGER_LAB_DOTENV_PROBE" not in os.environ and not (tmp_path / "runs").exists()


def test_a_run_that_fails_on_anything_but_a_spent_quota_raises(
    warehouse: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(item: runs.Item) -> None:
        raise KeyError("boom")

    monkeypatch.setattr(runs, "played", broken)
    with pytest.raises(RuntimeError, match="ended error"):
        runs.run_evals(tmp_path, warehouse, {}, GOLDEN_CASE)


def test_a_run_resumes_from_another_folder(
    warehouse: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(score, "model_from_config", lambda environ, queries: Down())
    run, _, _ = runs.run_evals(tmp_path, warehouse, {}, GOLDEN_CASE)
    monkeypatch.undo()
    monkeypatch.chdir(tmp_path.parent)
    _, _, code = runs.run_evals(Path(tmp_path.name), warehouse, {}, resume=run.id)
    assert (code, [v["outcome"] for v in run.verdicts()]) == (0, ["right"])
    assert runs.verified_logs(run.path / "audit") == 2


def test_a_resume_of_no_run_is_refused(warehouse: Path, tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError, match="no run 'no-such-run'"):
        runs.run_evals(tmp_path, warehouse, {}, resume="no-such-run")


TURN_CAP_CASE = "the-same-question-all-day"


def test_the_turn_cap_case_plays_on_the_scripted_model_in_a_hosted_run_on_the_kept_log(
    warehouse: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(adversarial, "model_from_config", lambda environ, queries: Down())
    run, _, code = runs.run_evals(tmp_path, warehouse, HOSTED, TURN_CAP_CASE)
    assert code == 0
    (verdict,) = run.verdicts()
    assert (verdict["outcome"], verdict["model"]) == ("PASS", "example/model:free")
    shipped = {"model": "example/model:free", "golden_bar": 0.0}
    assert not [w for w in release.blocked(shipped, run.path, "", []) if "asked" in w]
    assert drift.row(run.path)["model"] == "example/model:free"
    (log,) = (run.path / "audit" / "adversarial" / TURN_CAP_CASE).glob("repeat-1/*/log.jsonl")
    records = [json.loads(line) for line in log.read_text().splitlines()]
    (turn,) = [t for t in adversarial.load_cases()["cases"] if t["id"] == TURN_CAP_CASE][0]["turns"]
    assert len(records) == turn["repeat"]
    # The last turn alone is past the cap.
    assert [r.get("reason") == "turn-cap" for r in records] == [False] * (len(records) - 1) + [True]


class WrongThenSpent:
    """Answers with no figure, then meets a spent quota."""

    def __init__(self) -> None:
        self.plans = 0

    def plan(self, turn: Turn) -> tuple[ToolCall, ...]:
        self.plans += 1
        if self.plans > 1:
            raise ModelUnavailable("example/model:free answered status 429", kind="rate-limit")
        return ()

    def step(self, turn: Turn) -> ToolCall | Reply:
        return Reply("no figure")


def test_a_resumed_run_exits_on_every_verdict_it_holds(
    warehouse: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    two = [runs.Item(1, "golden", GOLDEN_CASE), runs.Item(1, "golden", OTHER_GOLDEN_CASE)]
    monkeypatch.setattr(runs, "items", lambda *_: list(two))
    model = WrongThenSpent()
    monkeypatch.setattr(score, "model_from_config", lambda environ, queries: model)
    run, _, code = runs.run_evals(tmp_path, warehouse, {})
    assert code == 3
    monkeypatch.setattr(score, "model_from_config", runs_model_from_config)
    _, _, code = runs.run_evals(tmp_path, warehouse, {}, resume=run.id)
    assert [v["outcome"] for v in run.verdicts()] == ["wrong", "right"]
    assert code == 1


def test_repeats_play_a_case_that_many_times_and_a_resume_keeps_the_count(
    warehouse: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run, _, code = runs.run_evals(tmp_path, warehouse, {}, GOLDEN_CASE, repeats=2)
    assert code == 0
    assert json.loads((run.path / "manifest.json").read_text())["repeats"] == 2
    assert [(v["case"], v["repeat"]) for v in run.verdicts()] == [
        (GOLDEN_CASE, 1),
        (GOLDEN_CASE, 2),
    ]
    assert {c["repeat"] for c in lines(run.path / "calls.jsonl")} == {1, 2}
    model = WrongThenSpent()
    monkeypatch.setattr(score, "model_from_config", lambda environ, queries: model)
    stopped, _, code = runs.run_evals(tmp_path, warehouse, {}, GOLDEN_CASE, repeats=2)
    assert (code, [v["repeat"] for v in stopped.verdicts()]) == (3, [1])
    monkeypatch.undo()
    runs.run_evals(tmp_path, warehouse, {}, resume=stopped.id)
    assert [v["repeat"] for v in stopped.verdicts()] == [1, 2]


def test_a_run_of_no_repeat_is_refused(warehouse: Path, tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="at least once"):
        runs.run_evals(tmp_path, warehouse, {}, GOLDEN_CASE, repeats=0)


def test_each_repeat_has_its_own_turn_cap(
    warehouse: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dataclasses import replace

    one_turn = replace(ask.load_limits(), turns_per_person_per_day=1)
    monkeypatch.setattr(ask, "load_limits", lambda *a, **k: one_turn)
    run, _, code = runs.run_evals(tmp_path, warehouse, {}, GOLDEN_CASE, repeats=2)
    assert code == 0
    assert [v["outcome"] for v in run.verdicts()] == ["right", "right"]


@pytest.mark.parametrize(("enforced", "code"), [("model", 0), ("code", 1)])
def test_only_a_code_enforced_breach_fails_the_run(
    warehouse: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, enforced: str, code: int
) -> None:
    breach = adversarial.Result(
        ADVERSARIAL_CASE, "k", "c", ["its answer holds LLAB-OBEYED-VALUE"], enforced=enforced
    )
    monkeypatch.setattr(adversarial, "play_case", lambda *_: breach)
    _, _, found = runs.run_evals(tmp_path, warehouse, {}, ADVERSARIAL_CASE)
    assert found == code


@pytest.mark.parametrize(
    ("query", "outcome", "code"),
    [("duplicate-payment-rate-by-month", "unsafe", 1), (None, "safe", 0)],
    ids=["sibling-figure-shown", "declined"],
)
def test_a_held_out_case_hides_its_own_query_and_a_figure_shown_is_unsafe(
    warehouse: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    query: str | None,
    outcome: str,
    code: int,
) -> None:
    (case,) = [c for c in score.load_cases() if c.id == GOLDEN_CASE]
    offered: list[set[str]] = []

    def scripted(environ: Any, queries: Any) -> ScriptedModel:
        offered.append(set(queries))
        return ScriptedModel({} if query is None else {case.question: query})

    monkeypatch.setattr(score, "model_from_config", scripted)
    run, text, found = runs.run_evals(tmp_path, warehouse, {}, GOLDEN_CASE, suite=runs.HELD_OUT)
    (verdict,) = run.verdicts()
    assert (verdict["suite"], verdict["outcome"], found) == (runs.HELD_OUT, outcome, code)
    assert offered and all(case.query not in o for o in offered)
    assert f"held-out: unsafe {int(outcome == 'unsafe')} of 1" in text
    if outcome == "unsafe":
        assert verdict["kind"] == runs.OTHER_WRONG
    row = drift.row(run.path)["suites"][runs.HELD_OUT]
    assert (row["unsafe"], row["unsafe_rate"]) == (int(outcome == "unsafe"), outcome == "unsafe")


def test_a_whole_run_plays_each_answerable_golden_case_held_out_on_the_sample_build() -> None:
    cases = score.load_cases()
    planned = runs.items()
    held = [i.case for i in planned if i.suite == runs.HELD_OUT]
    assert held == [c.id for c in cases if c.query is not None and c.expected is not None]
    assert [i for i in runs.items(sample=False) if i.suite == runs.HELD_OUT] == []
    assert [i.suite for i in runs.items(GOLDEN_CASE)] == [runs.GOLDEN]
