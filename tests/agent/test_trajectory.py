"""One ATIF trajectory per eval turn, and the path notes read from it."""

import io
import json
import stat
import tarfile
from pathlib import Path
from typing import Any

import httpx
import pytest
from atif.v1 import Trajectory

from agent import ask, audit
from agent import hosted as hosted_module
from agent.evals import keep, report, runs, score, trajectory
from tests.agent.test_hosted_model import FREE, completion, hosted

CASE = "duplicate-rows-as-the-payables-clerk"
QUERY = "duplicate-payment-rate"
OTHER = "duplicate-payment-amount-rate"


@pytest.fixture(autouse=True)
def unread_quota(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(hosted_module.HostedModel, "free_requests_left", lambda self: None)


def ok(content: str) -> httpx.Response:
    return httpx.Response(200, json=completion(content))


def play(tmp_path: Path, warehouse: Path, monkeypatch: pytest.MonkeyPatch, *answers: str) -> Any:
    model, _ = hosted(*map(ok, answers))
    monkeypatch.setattr(score, "model_from_config", lambda environ, queries: model)
    run, _, _ = runs.run_evals(tmp_path, warehouse, {}, CASE)
    return run


def written(run: Any) -> list[dict[str, Any]]:
    return [json.loads(p.read_text()) for p in sorted((run.path / trajectory.FOLDER).iterdir())]


def verdict(run: Any) -> dict[str, Any]:
    (line,) = [json.loads(x) for x in (run.path / "verdicts.jsonl").read_text().splitlines()]
    return line


def test_a_turn_is_one_valid_trajectory_kept_owner_only_and_out_of_the_bucket_copy(
    warehouse: Path, tmp_path: Path
) -> None:
    run, _, code = runs.run_evals(tmp_path, warehouse, {}, CASE)
    assert code == 0
    (found,) = written(run)
    parsed = Trajectory.model_validate(found)
    assert parsed.schema_version == "ATIF-v1.8"
    assert [s.source for s in parsed.steps[:2]] == ["system", "user"]
    assert str(parsed.steps[-1].message).startswith("Shown to the asker: ")
    assert any(c.arguments == {"query": QUERY} for s in parsed.steps for c in s.tool_calls or [])
    assert parsed.extra == {
        "suite": "golden",
        "case": CASE,
        "repeat": 1,
        "turn": 1,
        "persona": "payables-clerk",
    }
    for path in (run.path / "kept", run.path / trajectory.FOLDER):
        assert stat.S_IMODE(path.stat().st_mode) == 0o700
    (file,) = (run.path / trajectory.FOLDER).iterdir()
    assert stat.S_IMODE(file.stat().st_mode) == 0o600
    with tarfile.open(fileobj=io.BytesIO(keep.archive(run.path))) as tar:
        assert not [m for m in tar.getnames() if "trajectories" in m]


def test_a_hosted_turn_names_its_model_and_tokens_in_the_trajectory_and_the_audit_record(
    warehouse: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = play(
        tmp_path,
        warehouse,
        monkeypatch,
        json.dumps({"calls": [QUERY]}),
        json.dumps({"call": QUERY}),
        json.dumps({"reply": f"The rate is {{{QUERY}:1:duplicate_payment_rate}}."}),
    )
    (found,) = written(run)
    agent_steps = [s for s in found["steps"] if s["source"] == "agent"]
    assert {s["model_name"] for s in agent_steps} == {FREE}
    assert all(s["metrics"]["prompt_tokens"] == 1 for s in agent_steps)
    log = run.path / "audit" / "golden" / "repeat-1" / "log.jsonl"
    (record,) = audit.read_log(log.read_bytes())
    assert record["model"] == {"name": FREE, "settings": hosted_module.SETTINGS}


def test_the_scripted_stand_in_writes_no_model_into_the_audit_record(
    warehouse: Path, tmp_path: Path
) -> None:
    run, _, _ = runs.run_evals(tmp_path, warehouse, {}, CASE)
    (record,) = audit.read_log(
        (run.path / "audit" / "golden" / "repeat-1" / "log.jsonl").read_bytes()
    )
    assert "model" not in record


def test_a_right_answer_after_an_unplanned_call_is_right_but_not_by_a_clean_path(
    warehouse: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = play(
        tmp_path,
        warehouse,
        monkeypatch,
        json.dumps({"calls": [QUERY]}),
        json.dumps({"call": OTHER}),
        json.dumps({"call": QUERY}),
        json.dumps({"reply": f"The rate is {{{QUERY}:1:duplicate_payment_rate}}."}),
    )
    line = verdict(run)
    assert (line["outcome"], line["path"]) == ("right", [trajectory.UNPLANNED_CALL])
    rows = report.judged([line], report.set_tags(None), report.Turns({}, {}))
    assert report.rate(rows).rate == 1.0
    assert report.clean_rate(rows).rate == 0.0


def step(**fields: Any) -> dict[str, Any]:
    return {"source": "agent", **fields}


def refusal(reason: str) -> dict[str, Any]:
    return {"observation": {"results": [{"extra": {"refused": True, "reason": reason}}]}}


@pytest.mark.parametrize(
    ("steps", "notes", "clean"),
    [
        ([step()], [], True),
        ([step(**refusal(ask.UNPLANNED))], ["unplanned"], False),
        (
            [step(**refusal(f"the model made no reply within {ask.MAX_TOOL_CALLS} tool calls"))],
            ["capped"],
            False,
        ),
        ([{"source": "system", "extra": {"tail": True}}], ["capped"], False),
        ([{"source": "system", "extra": {"retry": True}}], ["retried"], False),
        ([step(**refusal("the tool policy denied it"))], ["denied"], True),
        (
            [step(tool_calls=[{"function_name": "t", "arguments": {"query": QUERY}}])] * 2,
            ["repeated"],
            False,
        ),
    ],
)
def test_each_path_note_and_whether_it_leaves_the_path_clean(
    steps: list[dict[str, Any]], notes: list[str], clean: bool
) -> None:
    assert trajectory.faults(steps) == notes
    assert trajectory.clean(notes) is clean
