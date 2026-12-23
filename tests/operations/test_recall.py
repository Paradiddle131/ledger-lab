"""The answers a corrected file changes (`operations/recall.py`): found by running them again on a
sample build edited in place, and followed to their bookings."""

import copy
import json
import shutil
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import duckdb
import pytest

from agent.ask import AsPersona, Audit, ask, load_context
from agent.audit import FileLog
from agent.evals.score import personas_over
from operations import recall
from operations.recall import CHANGED, OPEN, SAME, Finding, Persona, Recall
from tests.models.dbt_build import Build
from tests.models.test_figure_lineage import stand_ins
from tests.workflow.test_desk import MANAGER, RECALL, WORDS, plan, question, sql
from tests.workflow.test_desk import make as make  # noqa: PLC0414
from tests.workflow.test_engine import KEY
from workflow.approval import sign
from workflow.desk import Desk
from workflow.evidence import Evidence

PAYMENTS, RECALLS, NEW = "chicago-payments", "nhtsa-recalls", "f" * 64
BY_VALUE, BY_ROW = "duplicate-payment-amount-rate", "duplicate-payment-rate"
TENFOLD = "update payments set amount = amount * 10 where is_repeat"
NOTHING = "select 1"


@pytest.fixture
def manifest(build: Build) -> dict[str, Any]:
    """The sample build's, each sample seed built from the landed file it stands in for."""
    held = json.loads((build.cwd / "target" / "manifest.json").read_text())
    source = {recall.file_of(s): key for key, s in held["sources"].items()}
    seeds = {n["name"]: key for key, n in held["nodes"].items() if n["resource_type"] == "seed"}
    for seed, file in stand_ins(build).items():
        if file in source:
            held["parent_map"][seeds[seed]] = [source[file]]
    return held


@pytest.fixture
def found(
    build: Build, manifest: dict[str, Any], audit: Audit, tmp_path: Path
) -> Callable[..., list[Finding]]:
    """The findings once `source` is another file and the build is changed by `edit`."""

    def find(source: str, edit: str, also: str = "", commit: str = "") -> list[Finding]:
        assert isinstance(audit.log, FileLog)
        corrected = tmp_path / "corrected.duckdb"
        shutil.copyfile(build.database, corrected)
        with duckdb.connect(str(corrected)) as db:
            db.execute(edit)
        data: dict[str, Any] = copy.deepcopy(dict(audit.data))
        sources = {s["name"]: s["sha256"] for s in data["sources"]} | {source: NEW}
        sources |= {also: NEW} if also else {}
        data["sources"] = [{"name": name, "sha256": sha} for name, sha in sources.items()]
        data["build"]["commit"] = commit or data["build"]["commit"]
        with personas_over(corrected) as act:
            return Recall(audit.log, source, data, manifest, act).findings()

    return find


@pytest.fixture
def asked(as_persona: AsPersona, audit: Audit) -> None:
    for key in (BY_VALUE, BY_ROW, "vehicle-complaints-by-make"):
        ask("auditor", load_context()[key].question, as_persona=as_persona, audit=audit)


@pytest.mark.usefixtures("asked")
def test_only_the_answer_whose_result_moved_is_changed(found: Callable[..., list[Finding]]) -> None:
    value, count, cars = found(PAYMENTS, TENFOLD)
    assert [f.state for f in (value, count, cars)] == [CHANGED, SAME, SAME]
    assert value.was and value.now and value.was["rows"] < value.now["rows"]
    assert (count.why, cars.why) == (
        "run again, same results",
        "read no table built from the file",
    )


def test_an_answer_given_on_the_corrected_file_stays(
    found: Callable[..., list[Finding]], as_persona: AsPersona, audit: Audit
) -> None:
    (payments,) = (s for s in audit.data["sources"] if s["name"] == PAYMENTS)
    payments["sha256"] = NEW
    ask("auditor", load_context()[BY_VALUE].question, as_persona=as_persona, audit=audit)
    (answer,) = found(PAYMENTS, TENFOLD)
    assert (answer.state, answer.why) == (SAME, "given on this same file")


@pytest.mark.usefixtures("asked")
@pytest.mark.parametrize(
    ("more", "why"),
    [
        ({"also": "chicago-contracts"}, "so did chicago-contracts"),
        ({"commit": "0" * 40}, "so did the models"),
    ],
)
def test_a_change_the_file_may_not_explain_is_undecided(
    found: Callable[..., list[Finding]], more: dict[str, str], why: str
) -> None:
    value, *_ = found(PAYMENTS, TENFOLD, **more)
    assert value.state == OPEN and value.why.endswith(why)


@pytest.mark.usefixtures("asked")
def test_an_answer_whose_values_were_purged_is_undecided_not_cleared(
    found: Callable[..., list[Finding]], audit: Audit
) -> None:
    assert isinstance(audit.log, FileLog)
    audit.log.purge(datetime.now(UTC))
    states = [(f.state, f.question) for f in found(PAYMENTS, NOTHING)]
    assert states == [(OPEN, None), (OPEN, None), (SAME, None)]


@pytest.mark.usefixtures("asked")
def test_a_file_the_build_does_not_read_is_refused(
    manifest: dict[str, Any], audit: Audit, as_persona: Persona
) -> None:
    assert isinstance(audit.log, FileLog)
    with pytest.raises(ValueError, match="built from a landed file chicago-payment$"):
        Recall(audit.log, "chicago-payment", audit.data, manifest, as_persona)


def test_a_plan_is_followed_to_its_signed_booking(
    found: Callable[..., list[Finding]], make: Callable[..., Desk], audit: Audit
) -> None:
    assert isinstance(audit.log, FileLog)
    for recall_id in (RECALL, "none"):
        read = sql("select recall_id, remedy from vehicle_recalls order by recall_id")
        make(read, plan()).ask(MANAGER, WORDS)
        *_, answer = (r for r in audit.log.records() if r["kind"] == "answer")
        booking = {"action": "dealer_recall", "car": "CAR-01", "recall_id": recall_id}
        proposal = {"requester": answer["asker"], "actions": [booking]}
        log = Evidence(audit.log, audit.release, "repair-desk")
        proposed = log.proposed(proposal)
        log.decided(proposed, proposal, sign(KEY, "approver", proposal, proposed["salt"]), "run-1")
        log.posted(proposed, proposal, "run-1")
    reworded = f"update vehicle_recalls set remedy = 'Stop' where recall_id = '{RECALL}'"  # noqa: S608
    first, second = found(RECALLS, reworded)
    earlier = found(RECALLS, f"delete from vehicle_recalls where recall_id = '{RECALL}'")  # noqa: S608
    assert [f.on_it for f in earlier] == [True, False]
    assert [f.state for f in (first, second)] == [CHANGED, CHANGED]
    assert first.plan == second.plan == "signed by approver and booked: run-1"
    assert (first.on_it, second.on_it) == (True, False)
    told = recall.told(RECALLS, [first, second])
    assert told.count("(books a changed recall)") == 1


def test_a_plan_made_a_turn_after_the_query_still_belongs_to_it(
    found: Callable[..., list[Finding]], make: Callable[..., Desk], audit: Audit
) -> None:
    desk = make(sql("select count(*) as n from vehicle_complaints"), question(), plan())
    desk.ask(MANAGER, "The blue one", session=desk.ask(MANAGER, WORDS).session)
    assert isinstance(audit.log, FileLog)
    *_, answer = (r for r in audit.log.records() if r["kind"] == "answer")
    Evidence(audit.log, audit.release, "repair-desk").proposed({"requester": answer["asker"]})
    first, second = found("nhtsa-complaints", "delete from vehicle_complaints")
    assert (first.state, first.plan) == (CHANGED, "waits for a signature")
    assert (second.state, second.plan) == (SAME, "waits for a signature")


@pytest.mark.parametrize(
    ("query", "edit", "state", "why"),
    [
        (
            "with vehicle_recalls as (select * from vehicle_recalls) select remedy"
            " from vehicle_recalls",
            "update vehicle_recalls set remedy = 'Stop'",
            CHANGED,
            "its result changed",
        ),
        (
            "select remedy from vehicle_recalls limit 1",
            "update vehicle_recalls set remedy = 'Stop'",
            OPEN,
            "a query cut its rows at a limit, so chance may have changed them",
        ),
        (
            "select remedy from vehicle_recalls",
            "alter table vehicle_recalls rename remedy to cure",
            OPEN,
            "a query no longer runs (CompileError)",
        ),
    ],
)
def test_each_query_is_settled_or_says_why_not(
    found: Callable[..., list[Finding]],
    make: Callable[..., Desk],
    query: str,
    edit: str,
    state: str,
    why: str,
) -> None:
    done = ("finish_task", {"answer": "Here.", "actions": [], "note": ""})
    make(sql(query), done).ask(MANAGER, WORDS)
    (answer,) = found(RECALLS, edit)
    assert (answer.state, answer.why) == (state, why)


@pytest.mark.usefixtures("asked")
@pytest.mark.parametrize(
    ("field", "value", "why"),
    [
        ("engine", "bigquery", "ran on BigQuery; only local answers are run again"),
        ("as", "left", "a query no longer runs (UnknownPersonaError)"),
    ],
)
def test_an_answer_that_cannot_be_run_here_is_undecided(
    manifest: dict[str, Any], audit: Audit, build: Build, field: str, value: str, why: str
) -> None:
    assert isinstance(audit.log, FileLog)
    with personas_over(build.database) as act:
        recalled = Recall(audit.log, PAYMENTS, audit.data, manifest, act)
        recalled.sha[PAYMENTS] = NEW
        answer = next(r for r in recalled.records if r["kind"] == "answer")
        for run in answer["runs"]:
            run[field] = value
        assert (recalled.finding(answer).state, recalled.finding(answer).why) == (OPEN, why)


def test_a_limit_counts_only_where_it_may_have_cut_rows() -> None:
    limited = "select a from t limit $v1"
    assert recall.cut(limited, "duckdb", {"v1": 3}, 3)
    assert not recall.cut(limited, "duckdb", {"v1": 3}, 2)
    assert not recall.cut("select a from t limit 3", "duckdb", {}, 2)
    assert not recall.cut("select a from t", "duckdb", {}, 9)
    assert recall.cut("select a from (select a from t limit 1)", "duckdb", {}, 1)


def test_the_command_writes_a_page_no_question_can_break_out_of(
    build: Build,
    audit: Audit,
    as_persona: AsPersona,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert isinstance(audit.log, FileLog)
    ask("auditor", "</script><b>What?", as_persona=as_persona, audit=audit)
    page = tmp_path / "page.html"
    given = [PAYMENTS, str(audit.log.path), "--warehouse", str(build.database)]
    with pytest.raises(SystemExit, match="built from a landed file"):
        recall.main(given)  # a sample build reads none
    monkeypatch.setattr(recall, "files_behind", lambda _: {"payments": {PAYMENTS}})
    assert recall.main([*given, "--page", str(page)]) == 0
    assert "1 recorded answers 0 changed" in capsys.readouterr().out
    (data,) = (li for li in page.read_text().splitlines() if 'id="data"' in li)
    held = json.loads(data.partition(">")[2].removesuffix("</script>"))
    assert held["findings"][0]["question"] == "</script><b>What?"
