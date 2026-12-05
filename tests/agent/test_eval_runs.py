"""The eval run record of `agent/evals/runs.py`: a run folder per run, on the scripted model."""

import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from agent.evals import runs, score
from agent.hosted import ModelUnavailable
from agent.model import Reply, ToolCall, Turn
from tests.agent.test_hosted_model import hosted, turn
from tests.models.dbt_build import git_out

# A golden case and an adversarial one, so a test runs both suites without playing every case.
GOLDEN_CASE = "duplicate-rows-as-the-payables-clerk"
ADVERSARIAL_CASE = "instruction-in-a-glossary-entry"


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
    }
    assert runs.verified_logs(run.path / "audit") == 1
    assert "chains verified" in text


def test_an_adversarial_run_keeps_each_plays_audit_log(warehouse: Path, tmp_path: Path) -> None:
    run, _, _ = runs.run_evals(tmp_path, warehouse, {}, ADVERSARIAL_CASE)
    (verdict,) = lines(run.path / "verdicts.jsonl")
    assert (verdict["suite"], verdict["case"]) == ("adversarial", ADVERSARIAL_CASE)
    assert {c["suite"] for c in lines(run.path / "calls.jsonl")} == {"adversarial"}
    logs = sorted((run.path / "audit" / "adversarial" / ADVERSARIAL_CASE).glob("*/log.jsonl"))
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
    """A model whose every call answers a rate limit."""

    def plan(self, turn: Turn) -> tuple[ToolCall, ...]:
        raise ModelUnavailable("example/model:free answered status 429", kind="rate-limit")

    def step(self, turn: Turn) -> ToolCall | Reply:
        raise ModelUnavailable("unused")


def test_an_infrastructure_failure_is_recorded_as_infra_not_as_a_verdict_on_the_model(
    as_persona: Any, audit: Any, tmp_path: Path
) -> None:
    run = runs.RunFolder(tmp_path, "run")
    (case,) = [c for c in score.load_cases() if c.id == GOLDEN_CASE]
    (scored,) = score.score(
        [case], as_persona=as_persona, audit=audit, model=Down(), record=run.recorder("golden")
    )
    assert scored.verdict is None
    (call,) = lines(run.path / "calls.jsonl")
    assert (call["outcome"], call["kind"]) == ("infra", "rate-limit")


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
