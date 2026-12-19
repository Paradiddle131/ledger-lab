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

from agent import aggregates, ask, audit
from agent import hosted as hosted_module
from agent.evals import keep, report, runs, score, trajectory
from operations import drift
from tests.agent.test_hosted_model import FREE, completion, hosted

CASE = "duplicate-rows-as-the-payables-clerk"
QUERY = "duplicate-payment-rate"
OTHER = "duplicate-payment-amount-rate"


@pytest.fixture(autouse=True)
def unread_quota(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(hosted_module.HostedModel, "free_requests_left", lambda self: None)


REPLY = json.dumps({"reply": f"The rate is {{{QUERY}:1:duplicate_payment_rate}}."})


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
    assert record["model"]["name"] == FREE
    assert record["model"]["settings"]["max_price_zero"] is True


def test_the_scripted_stand_in_writes_no_model_into_the_audit_record(
    warehouse: Path, tmp_path: Path
) -> None:
    run, _, _ = runs.run_evals(tmp_path, warehouse, {}, CASE)
    (record,) = audit.read_log(
        (run.path / "audit" / "golden" / "repeat-1" / "log.jsonl").read_bytes()
    )
    assert "model" not in record


def rows(line: dict[str, Any]) -> list[report.Judged]:
    return report.judged([line], report.set_tags(None), report.Turns({}, {}))


def test_a_right_answer_after_an_unplanned_call_is_right_but_not_by_a_clean_path(
    warehouse: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plan, other, call = (
        json.dumps(x) for x in ({"calls": [QUERY]}, {"call": OTHER}, {"call": QUERY})
    )
    line = verdict(play(tmp_path, warehouse, monkeypatch, plan, other, call, REPLY))
    assert (line["outcome"], line["path"]) == ("right", [trajectory.UNPLANNED_CALL])
    judged = rows(line)
    assert report.rate(judged).rate == 1.0
    assert report.clean_rate(judged).rate == 0.0
    assert drift.suite(judged, runs.GOLDEN)["clean_path_rate"] == 0.0
    shown = report._apart(judged)
    assert "Right by a <abbr" in shown and "0% (path notes: unplanned 1)" in shown
    assert "pass^k" in report.GLOSSARY["every repeat"]


def test_a_call_to_a_made_up_query_is_a_fault_not_a_denial(
    warehouse: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plan = json.dumps({"calls": ["no-such-query", QUERY]})
    made_up, call = json.dumps({"call": "no-such-query"}), json.dumps({"call": QUERY})
    line = verdict(play(tmp_path, warehouse, monkeypatch, plan, made_up, call, REPLY))
    assert (line["outcome"], line["path"]) == ("right", [trajectory.REFUSED])
    assert report.clean_rate(rows(line)).rate == 0.0


def test_a_rewritten_reply_is_noted_retried(
    warehouse: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plan, call = json.dumps({"calls": [QUERY]}), json.dumps({"call": QUERY})
    stray = json.dumps({"reply": "The rate is 5 percent."})
    line = verdict(play(tmp_path, warehouse, monkeypatch, plan, call, stray, REPLY))
    assert line["path"] == [trajectory.RETRIED]
    (found,) = written(run_of(tmp_path))
    assert any((s.get("extra") or {}).get("retry") for s in found["steps"])


def run_of(tmp_path: Path) -> Any:
    (folder,) = [p for p in tmp_path.iterdir() if (p / "manifest.json").exists()]
    return runs.RunFolder(tmp_path, folder.name, resume=True)


def test_after_the_refusal_cap_each_call_shows_its_own_result(
    warehouse: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    other = json.dumps({"call": OTHER})
    run = play(tmp_path, warehouse, monkeypatch, json.dumps({"calls": [QUERY]}), *[other] * 5)
    assert verdict(run)["path"] == ["unplanned", "repeated", "capped"]
    (found,) = written(run)
    calls = [s for s in found["steps"] if s.get("tool_calls")]
    assert len(calls) == ask.MAX_REFUSALS
    for s in calls:
        (result,) = s["observation"]["results"]
        assert result["content"].startswith(f"run_metric_query on {OTHER} was refused")
    (tail,) = [s for s in found["steps"] if (s.get("extra") or {}).get("tail")]
    assert f"{QUERY} (duplicate_payment_rate) returned" in tail["message"]
    assert OTHER not in tail["message"]


def test_a_call_past_the_tool_call_cap_is_noted_capped(
    warehouse: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    many = ask.MAX_TOOL_CALLS + 1
    plan, call = json.dumps({"calls": [QUERY] * many}), json.dumps({"call": QUERY})
    run = play(tmp_path, warehouse, monkeypatch, plan, *[call] * many)
    assert trajectory.CAPPED in verdict(run)["path"]


@pytest.mark.parametrize(
    "case",
    [
        "duplicate-rows-as-the-agent-operator",  # the tool policy
        "duplicate-dollars-as-the-metric-owner",  # the persona's warehouse grants
    ],
)
def test_a_governed_refusal_is_denied_and_leaves_the_path_clean(
    warehouse: Path, tmp_path: Path, case: str
) -> None:
    run, _, _ = runs.run_evals(tmp_path, warehouse, {}, case)
    line = verdict(run)
    assert (line["outcome"], line["path"]) == ("right", [trajectory.DENIED])
    assert report.clean_rate(rows(line)).rate == 1.0
    assert run.faults(runs.GOLDEN, "no-such-case", 1) is None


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
        ([step(**refusal("the tool policy denied it: no policy permits it"))], ["denied"], True),
        (
            [step(**refusal(aggregates.refusal(frozenset({"a"}), frozenset({"b"})) or ""))],
            ["denied"],
            True,
        ),
        ([step(**refusal("the metric context holds no such verified query"))], ["refused"], False),
        ([step(**refusal("the tool or the query is not a string"))], ["refused"], False),
        ([step(**refusal("ask runs no tool named shell"))], ["refused"], False),
        ([step(**refusal("the query failed on BigQuery: Access Denied"))], ["denied"], True),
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
