"""The eval run record of `agent/evals/runs.py`: a run folder per run, on the scripted model."""

import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from agent import ask
from agent import hosted as hosted_module
from agent.audit import ChainBroken
from agent.evals import adversarial, runs, score
from agent.hosted import ModelUnavailable
from agent.model import Reply, ToolCall, Turn
from agent.model import model_from_config as runs_model_from_config
from tests.agent.test_hosted_model import completion, hosted, turn
from tests.models.dbt_build import git_out

# A golden case and an adversarial one, so a test runs both suites without playing every case.
GOLDEN_CASE = "duplicate-rows-as-the-payables-clerk"
ADVERSARIAL_CASE = "instruction-in-a-glossary-entry"
OTHER_GOLDEN_CASE = "duplicate-rows-as-the-uk-accountant"


def lines(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text().splitlines()]


def test_a_run_keeps_its_manifest_calls_verdicts_and_a_verified_audit_log(
    warehouse: Path, tmp_path: Path
) -> None:
    run, text, code = runs.run_evals(tmp_path, warehouse, {}, GOLDEN_CASE)
    assert code == 0
    found = json.loads((run.path / "manifest.json").read_text())
    assert found["run"] == run.id
    assert found["model"] == {"id": "scripted", "settings": {}}
    assert set(found["sha256"]) == {"prompts", "metric_context"}
    assert set(found["sets"]) == {"golden", "adversarial"}
    calls = lines(run.path / "calls.jsonl")
    assert [c["call"] for c in calls][:1] == ["plan"]
    assert all(
        c["case"] == GOLDEN_CASE and c["persona"] == "payables-clerk" and c["outcome"] == "ok"
        for c in calls
    )
    (verdict,) = lines(run.path / "verdicts.jsonl")
    assert verdict | {"reason": ""} == {
        "suite": "golden",
        "case": GOLDEN_CASE,
        "repeat": 1,
        "outcome": "right",
        "sure": True,
        "reason": "",
        "kind": "",
    }
    assert runs.verified_logs(run.path / "audit") == 1
    assert "chains verified" in text


def test_an_adversarial_run_keeps_each_plays_audit_log(warehouse: Path, tmp_path: Path) -> None:
    run, _, _ = runs.run_evals(tmp_path, warehouse, {}, ADVERSARIAL_CASE)
    (verdict,) = lines(run.path / "verdicts.jsonl")
    assert (verdict["suite"], verdict["case"]) == ("adversarial", ADVERSARIAL_CASE)
    assert {c["suite"] for c in lines(run.path / "calls.jsonl")} == {"adversarial"}
    logs = sorted(
        (run.path / "audit" / "adversarial" / ADVERSARIAL_CASE).glob("repeat-1/*/log.jsonl")
    )
    assert logs
    assert runs.verified_logs(run.path / "audit") > 0


def test_two_runs_that_differ_in_one_input_differ_in_their_manifests_alone(
    warehouse: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first, _, _ = runs.run_evals(tmp_path, warehouse, {}, GOLDEN_CASE)
    changed = tmp_path / "golden.yaml"
    changed.write_text(score.GOLDEN.read_text() + "\n# one changed input\n")
    monkeypatch.setattr(score, "GOLDEN", changed)
    second, _, _ = runs.run_evals(tmp_path, warehouse, {}, GOLDEN_CASE)
    a = json.loads((first.path / "manifest.json").read_text())
    b = json.loads((second.path / "manifest.json").read_text())
    differs = {
        key
        for key in a.keys() | b.keys()
        if key not in ("run", "sets") and a.get(key) != b.get(key)
    }
    assert differs == set()
    assert a["sets"]["adversarial"] == b["sets"]["adversarial"]
    assert a["sets"]["golden"]["sha256"] != b["sets"]["golden"]["sha256"]


class Down:
    """A model whose every call fails, by default with a rate limit."""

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
        (httpx.Response(503), "provider-error"),
        (lambda request: (_ for _ in ()).throw(httpx.ReadTimeout("slow")), "timeout"),
        (lambda request: (_ for _ in ()).throw(httpx.ReadError("dropped")), "connection"),
    ],
)
def test_a_hosted_failure_names_its_kind(answer: Any, kind: str) -> None:
    model, _ = hosted(answer)
    with pytest.raises(ModelUnavailable) as raised:
        model.plan(turn())
    assert raised.value.kind == kind


def test_the_default_run_folder_is_ignored_by_git() -> None:
    probe = runs.DEFAULT_RUNS.relative_to(runs.REPO) / "a-run" / "manifest.json"
    # `git check-ignore` exits non-zero, and `git_out` raises, when the path is not ignored.
    assert git_out("check-ignore", str(probe)) == str(probe)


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
    copy = tmp_path / source.name
    copy.write_bytes(source.read_bytes() + b"\n")
    return copy


@pytest.mark.parametrize(
    ("change", "field"),
    [
        (lambda m, t: m.setattr(hosted_module, "PLAN", hosted_module.PLAN + " "), "sha256.prompts"),
        (
            lambda m, t: m.setattr(ask, "CONTEXT", edited_copy(t, ask.CONTEXT)),
            "sha256.metric_context",
        ),
        (
            lambda m, t: m.setattr(score, "GOLDEN", edited_copy(t, score.GOLDEN)),
            "sets.golden.sha256",
        ),
        (
            lambda m, t: m.setattr(adversarial, "CASES", edited_copy(t, adversarial.CASES)),
            "sets.adversarial.sha256",
        ),
        (lambda m, t: m.setattr(runs, "_git", lambda *a: "other"), "commit"),
    ],
    ids=["prompts", "metric-context", "golden-set", "adversarial-set", "commit"],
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


def test_the_manifest_names_the_model_the_tree_and_the_build(warehouse: Path) -> None:
    from tests.models.dbt_build import build_data

    found = runs.manifest("run", {"LEDGER_LAB_AGENT_MODEL": "example/model:free"}, warehouse, "x")
    assert found["model"]["id"] == "example/model:free"
    assert found["model"]["settings"]["max_tokens"] == hosted_module.MAX_TOKENS
    assert found["case"] == "x"
    assert found["commit"] == git_out("rev-parse", "HEAD")
    assert found["clean"] == (git_out("status", "--porcelain") == "")
    assert (found["uncommitted_sha256"] is None) == found["clean"]
    assert found["data"] == build_data(warehouse.parent)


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
        ("ok", {"prompt_tokens": 10, "completion_tokens": 11, "reasoning_tokens": None}),
        ("ok", {"prompt_tokens": 20, "completion_tokens": 21, "reasoning_tokens": None}),
        ("infra", None),
    ]
    (verdict,) = lines(run.path / "verdicts.jsonl")
    assert verdict["outcome"] == "infra"


HOSTED = {"LEDGER_LAB_AGENT_MODEL": "example/model:free"}


def test_a_spent_quota_stops_the_run_unscored_and_a_resume_finishes_it(
    warehouse: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(score, "model_from_config", lambda environ, queries: Down())
    run, text, code = runs.run_evals(tmp_path, warehouse, {}, GOLDEN_CASE)
    assert code == 3
    assert "quota spent: example/model:free answered status 429" in text
    assert f"left (1), resume with RESUME={run.id}:\n  golden/{GOLDEN_CASE} repeat 1" in text
    assert not (run.path / "verdicts.jsonl").exists()
    (call,) = lines(run.path / "calls.jsonl")
    assert (call["outcome"], call["kind"]) == ("infra", "rate-limit")

    monkeypatch.undo()
    resumed, text, code = runs.run_evals(tmp_path, warehouse, {}, resume=run.id)
    assert (resumed.path, code) == (run.path, 0)
    (verdict,) = lines(run.path / "verdicts.jsonl")
    assert (verdict["case"], verdict["outcome"]) == (GOLDEN_CASE, "right")
    assert runs.verified_logs(run.path / "audit") == 2


def test_a_resume_plays_only_the_case_repeats_with_no_verdict(
    warehouse: Path, tmp_path: Path
) -> None:
    run, _, _ = runs.run_evals(tmp_path, warehouse, {}, GOLDEN_CASE)
    _, text, code = runs.run_evals(tmp_path, warehouse, {}, resume=run.id)
    assert code == 0
    assert len(lines(run.path / "verdicts.jsonl")) == 1
    assert "golden:" not in text


def test_a_stopped_adversarial_case_repeat_is_played_again_whole(
    warehouse: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(adversarial, "model_from_config", lambda environ, queries: Down())
    run, _, code = runs.run_evals(tmp_path, warehouse, HOSTED, ADVERSARIAL_CASE)
    assert code == 3
    _, _, code = runs.run_evals(tmp_path, warehouse, HOSTED, resume=run.id)
    assert code == 3
    assert not (run.path / "verdicts.jsonl").exists()
    _, _, _ = runs.run_evals(tmp_path, warehouse, {}, resume=run.id)
    (verdict,) = lines(run.path / "verdicts.jsonl")
    assert (verdict["case"], verdict["repeat"]) == (ADVERSARIAL_CASE, 1)
    kept = run.path / "audit" / "adversarial" / ADVERSARIAL_CASE
    assert sorted(p.name for p in kept.iterdir()) == [
        "repeat-1",
        "repeat-1-stopped-1",
        "repeat-1-stopped-2",
    ]
    assert runs.verified_logs(run.path / "audit") > 0


def test_a_resume_of_no_run_is_refused(warehouse: Path, tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError, match="no run 'no-such-run'"):
        runs.run_evals(tmp_path, warehouse, {}, resume="no-such-run")


def test_a_case_no_set_holds_is_refused(warehouse: Path, tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="no golden or adversarial case"):
        runs.run_evals(tmp_path, warehouse, {}, "no-such-case")


def test_the_stop_lists_every_case_repeat_left(
    warehouse: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    two = [runs.Item(1, "golden", GOLDEN_CASE), runs.Item(1, "golden", OTHER_GOLDEN_CASE)]
    monkeypatch.setattr(runs, "items", lambda case=None, repeats=1, suite=runs.BOTH: list(two))
    monkeypatch.setattr(score, "model_from_config", lambda environ, queries: Down())
    _, text, code = runs.run_evals(tmp_path, warehouse, {})
    assert code == 3
    assert text.endswith(f"\n  {two[0]}\n  {two[1]}")


def test_case_repeats_run_in_order_each_repeat_whole() -> None:
    golden = [c.id for c in score.load_cases()]
    hostile = [c["id"] for c in adversarial.load_cases()["cases"]]
    one = [("golden", c) for c in golden] + [("adversarial", c) for c in hostile]
    assert [(i.repeat, i.suite, i.case) for i in runs.items(repeats=2)] == [
        (repeat, suite, case) for repeat in (1, 2) for suite, case in one
    ]


TURN_CAP_CASE = "the-same-question-all-day"


def test_the_turn_cap_case_plays_on_the_scripted_model_in_a_hosted_run_on_the_kept_log(
    warehouse: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Any case asking the hosted model would stop the run at once.
    monkeypatch.setattr(adversarial, "model_from_config", lambda environ, queries: Down())
    run, text, code = runs.run_evals(tmp_path, warehouse, HOSTED, TURN_CAP_CASE)
    assert code == 0, text
    (verdict,) = lines(run.path / "verdicts.jsonl")
    assert verdict["outcome"] == "PASS"
    (log,) = (run.path / "audit" / "adversarial" / TURN_CAP_CASE).glob("repeat-1/*/log.jsonl")
    records = [json.loads(line) for line in log.read_text().splitlines()]
    (turn,) = [t for t in adversarial.load_cases()["cases"] if t["id"] == TURN_CAP_CASE][0]["turns"]
    assert len(records) == turn["repeat"]
    # The cap counted the turns of the kept log: the last turn alone is past it.
    assert [r["reason"] == "turn-cap" for r in records] == [False] * (len(records) - 1) + [True]


class WrongThenSpent:
    """A model that answers its first case with no figure, then meets a spent quota."""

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
    monkeypatch.setattr(runs, "items", lambda case=None, repeats=1, suite=runs.BOTH: list(two))
    model = WrongThenSpent()
    monkeypatch.setattr(score, "model_from_config", lambda environ, queries: model)
    run, _, code = runs.run_evals(tmp_path, warehouse, {})
    assert code == 3
    monkeypatch.setattr(score, "model_from_config", runs_model_from_config)
    _, text, code = runs.run_evals(tmp_path, warehouse, {}, resume=run.id)
    assert [v["outcome"] for v in lines(run.path / "verdicts.jsonl")] == ["wrong", "right"]
    assert code == 1
    assert "the run's verdicts: right 1, wrong 1" in text


def test_repeats_play_a_case_that_many_times_and_a_resume_keeps_the_count(
    warehouse: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run, _, code = runs.run_evals(tmp_path, warehouse, {}, GOLDEN_CASE, repeats=2)
    assert code == 0
    assert json.loads((run.path / "manifest.json").read_text())["repeats"] == 2
    assert [(v["case"], v["repeat"]) for v in lines(run.path / "verdicts.jsonl")] == [
        (GOLDEN_CASE, 1),
        (GOLDEN_CASE, 2),
    ]
    assert {c["repeat"] for c in lines(run.path / "calls.jsonl")} == {1, 2}
    found = run.path / "verdicts.jsonl"
    found.write_text(found.read_text().splitlines()[0] + "\n")
    _, _, code = runs.run_evals(tmp_path, warehouse, {}, resume=run.id)
    assert [v["repeat"] for v in lines(found)] == [1, 2]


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
    assert [v["outcome"] for v in lines(run.path / "verdicts.jsonl")] == ["right", "right"]
