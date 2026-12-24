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

from agent.ask import AsPersona, Audit, ask, load_context, record
from agent.audit import FileLog
from agent.evals.score import personas_over
from operations import recall
from operations.recall import BOOKS, CHANGED, MAY, OPEN, SAME, Finding, Persona, Recall
from tests.models.dbt_build import Build
from tests.models.test_figure_lineage import stand_ins
from tests.workflow.test_desk import MANAGER, RECALL, WORDS, plan, question, sql
from tests.workflow.test_desk import make as make  # noqa: PLC0414
from tests.workflow.test_engine import KEY
from workflow.approval import Decision, sign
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
        ({"also": "chicago-contracts"}, "chicago-contracts changed too"),
        ({"commit": "0" * 40}, "the models changed too"),
    ],
)
def test_a_change_the_file_may_not_explain_is_undecided(
    found: Callable[..., list[Finding]], more: dict[str, str], why: str
) -> None:
    value, *_ = found(PAYMENTS, TENFOLD, **more)
    assert value.state == OPEN and f"but {why} and may be why" in value.why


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


def planned(audit: Audit, recall_id: str, end: str, **more: Any) -> None:
    """A plan of the newest answer, signed and booked, or `end`ed otherwise ("stopped": signed, no
    posting recorded); `more` replaces its fields."""
    assert isinstance(audit.log, FileLog)
    askers = [r["asker"] for r in audit.log.records() if r["kind"] == "answer"]
    booking = {"action": "dealer_recall", "car": "CAR-01", "recall_id": recall_id}
    plan = {"requester": askers and askers[-1], "actions": [booking]} | more
    log = Evidence(audit.log, audit.release, "repair-desk")
    proposed = log.proposed(plan)
    if end == "waiting":
        return
    signed = sign(KEY, "approver", plan, proposed["salt"])
    log.decided(
        proposed,
        plan,
        signed if end in ("booked", "stopped") else Decision(MANAGER, False),
        "run-1",
    )
    if end == "booked":
        log.posted(proposed, plan, "run-1")


REWORDED = f"update vehicle_recalls set remedy = 'Stop' where recall_id = '{RECALL}'"  # noqa: S608
BOOKED, WAITS = "signed by approver and carried out: run-1", "waits for a signature"
DONE = ("finish_task", {"answer": "Here.", "actions": [], "note": ""})


@pytest.mark.parametrize(
    "query",
    [
        "select recall_id, remedy from vehicle_recalls order by recall_id",
        f"select remedy from vehicle_recalls where recall_id = '{RECALL}'",  # noqa: S608
    ],
)
def test_each_plan_is_followed_to_its_booking(
    found: Callable[..., list[Finding]], make: Callable[..., Desk], audit: Audit, query: str
) -> None:
    make(sql(query), DONE).ask(MANAGER, WORDS)
    planned(audit, RECALL, "withdrawn")
    planned(audit, "none", "booked")
    planned(audit, RECALL, "booked")
    (answer,) = found(RECALLS, REWORDED)
    assert answer.state == CHANGED
    assert answer.plans == [("withdrawn", BOOKS), (BOOKED, ""), (BOOKED, BOOKS)]
    assert recall.told(RECALLS, [answer]).count("(books a changed recall)") == 2


def test_a_recall_new_to_the_corrected_file_counts_as_changed(
    found: Callable[..., list[Finding]], make: Callable[..., Desk], audit: Audit
) -> None:
    make(sql("select recall_id from vehicle_recalls"), DONE).ask(MANAGER, WORDS)
    planned(audit, "99V999999", "waiting")
    more = "insert into vehicle_recalls by name select * replace ('99V999999' as recall_id)"
    (answer,) = found(RECALLS, f"{more} from vehicle_recalls limit 1")
    assert answer.plans == [(WAITS, BOOKS)]


def test_a_plan_made_a_turn_after_the_query_still_belongs_to_it(
    found: Callable[..., list[Finding]], make: Callable[..., Desk], audit: Audit
) -> None:
    desk = make(sql("select count(*) as n from vehicle_complaints"), question(), plan())
    desk.ask(MANAGER, "The blue one", session=desk.ask(MANAGER, WORDS).session)
    planned(audit, RECALL, "waiting")
    first, second = found("nhtsa-complaints", "delete from vehicle_complaints")
    assert (first.state, first.plans) == (CHANGED, [(WAITS, "")])
    assert (second.state, second.plans) == (SAME, [(WAITS, "")])


def changed(action: str, booking: int, work: str, **more: Any) -> dict[str, Any]:
    """The fields of a plan that changes CAR-01's booking of `work`."""
    held = {"CAR-01": {"booked": [{"booking": booking, "work": work, "part": None}]}}
    step = {"action": action, "car": "CAR-01", "booking": booking, **more}
    return {"request": WORDS, "actions": [step], "read": held}


def workshop(work: str, part: str | None = None) -> dict[str, Any]:
    return {"action": "workshop", "car": "CAR-01", "work": work, "part": part}


def test_a_booking_changed_since_says_what_became_of_it(
    found: Callable[..., list[Finding]], make: Callable[..., Desk], audit: Audit
) -> None:
    desk = make(sql("select recall_id, remedy from vehicle_recalls"), question(), plan())
    session = desk.ask(MANAGER, WORDS).session
    recalled = f"Recall {RECALL}"
    planned(audit, RECALL, "booked")
    desk.ask(MANAGER, "On the 8th", session=session)
    planned(audit, "", "booked", **changed("move_booking", 7, recalled, date="2027-01-08"))
    planned(audit, "", "booked", **changed("cancel_booking", 8, "Recall 99V999999"))
    first, second = found(RECALLS, REWORDED)
    was = f"{BOOKED}; since then CAR-01's booking for '{recalled}' was"
    assert first.plans == [(f"{was} moved to 2027-01-08", BOOKS), (BOOKED, ""), (BOOKED, "")]
    assert (first.question, second.question) == (WORDS, f"{WORDS} Then: On the 8th")
    planned(audit, "", "withdrawn", **changed("cancel_booking", 7, recalled))
    assert found(RECALLS, REWORDED)[0].plans[0] == (f"{was} moved to 2027-01-08", BOOKS)
    planned(audit, "", "booked", **changed("cancel_booking", 7, recalled))
    plans = found(RECALLS, REWORDED)[0].plans
    assert plans[:2] == [(f"{was} cancelled", BOOKS), (f"{was} cancelled", "")]


@pytest.mark.parametrize(
    ("own", "held", "then"),
    [
        ("front pads", {"booking": 5, "work": "Pads", "part": "rear pads"}, []),
        (None, {"booking": 5, "work": "Pads", "part": None}, []),
        (None, None, [workshop("Pads")]),
        (None, {"booking": 5, "work": False, "part": None}, []),
    ],
)
def test_another_booking_of_the_same_work_is_not_taken_for_the_plans_own(
    audit: Audit, own: str | None, held: dict[str, Any] | None, then: list[dict[str, Any]]
) -> None:
    asker = {"persona": MANAGER, "session": "own", "turn": 1}
    read = {"CAR-01": {"booked": [held] if held else []}}
    steps = [workshop("Pads", own), workshop("Oil")]
    planned(audit, "", "booked", requester=asker, actions=steps, read=read)
    for step in then:
        planned(audit, "", "booked", requester=asker, actions=[step], read=read)
    cancel = changed("cancel_booking", 5, "Pads")
    fifth = held or {"booking": 5, "work": "Pads", "part": None}
    cancel["read"]["CAR-01"]["booked"] = [fifth]
    planned(audit, "", "booked", requester=asker, **cancel)
    planned(audit, "", "booked", requester=asker, **changed("cancel_booking", 6, "Oil"))
    assert isinstance(audit.log, FileLog)
    records = audit.log.records()
    first = next(r for r in records if r["kind"] == "proposal")
    assert recall.since(audit.log, records, first) == [("CAR-01", "Oil", "was cancelled")]


def test_a_change_the_erp_took_back_and_one_of_another_part_are_not_the_plans(
    audit: Audit,
) -> None:
    asker = {"persona": MANAGER, "session": "own", "turn": 1}
    pads = [workshop("Pads", "front pads"), workshop("Pads", "rear pads")]
    planned(audit, "", "booked", requester=asker, actions=pads)
    cancel = changed("cancel_booking", 5, "Pads")
    cancel["read"]["CAR-01"]["booked"][0]["part"] = "rear pads"
    planned(audit, "", "booked", requester=asker, **cancel)
    assert isinstance(audit.log, FileLog)
    records = audit.log.records()
    assert recall.since(audit.log, records, records[0]) == [("CAR-01", "Pads", "was cancelled")]
    records[-1]["undone"] = True
    assert recall.since(audit.log, records, records[0]) == []


def test_a_plan_that_stopped_halfway_may_have_changed_a_booking(audit: Audit) -> None:
    asker = {"persona": MANAGER, "session": "own", "turn": 1}
    moves = changed("move_booking", 5, "Pads", date="2027-01-08")
    cancels = changed("cancel_booking", 5, "Pads")
    planned(audit, "", "booked", requester=asker, actions=[workshop("Pads")])
    planned(audit, "", "booked", requester=asker, actions=[workshop("Pads") | {"car": "CAR-02"}])
    assert isinstance(audit.log, FileLog)
    for end, steps, fate in (
        ("stopped", moves, "may have been moved to 2027-01-08"),
        ("booked", moves, "was moved to 2027-01-08"),
        ("stopped", cancels, "was moved to 2027-01-08 and may have been cancelled"),
    ):
        planned(audit, "", end, requester=asker, **steps)
        records = audit.log.records()
        assert recall.since(audit.log, records, records[0]) == [("CAR-01", "Pads", fate)]
    stopped = [r for r in records if r["kind"] == "proposal"][-1]
    said = "signed by approver, not carried out in full: part may be done"
    assert recall.stands(records, stopped) == said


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
            "a query cut its rows at a limit, so its result may have moved by chance",
        ),
        (
            "select remedy from vehicle_recalls",
            "alter table vehicle_recalls rename remedy to cure",
            OPEN,
            "its persona cannot be opened (CompileError)",
        ),
        (
            "select max(now() - received_on) as oldest from vehicle_recalls",
            NOTHING,
            OPEN,
            "a query reads the clock or a random sample, so its result may have moved by chance",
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
    make(sql(query), DONE).ask(MANAGER, WORDS)
    (answer,) = found(RECALLS, edit)
    assert (answer.state, answer.why) == (state, why)


@pytest.mark.usefixtures("asked")
@pytest.mark.parametrize(
    ("field", "value", "why"),
    [
        ("engine", "bigquery", "ran on BigQuery; only local answers are run again"),
        ("as", "left", "its persona cannot be opened (UnknownPersonaError)"),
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


def test_an_answer_of_googles_own_agent_is_undecided(
    found: Callable[..., list[Finding]], audit: Audit
) -> None:
    given = {"sql": ["select 1"], "columns": ["a"], "rows": [["5"]]}
    turn = ("auditor", "native", "Paid?", ("answered", None), [], [], "5", 1)
    record(audit, *turn, agent="native-agent", generated=given, aggregate_tables=[])
    assert [f.state for f in found(PAYMENTS, TENFOLD)] == [OPEN]


def test_a_file_whose_source_has_a_shorter_name_can_be_recalled(
    found: Callable[..., list[Finding]],
) -> None:
    assert found("ecb-rates", NOTHING) == []


@pytest.mark.parametrize("more", ["", " and remedy <> 'Stop'"])
def test_a_plan_that_may_rest_on_a_result_cut_at_a_limit_says_so(
    found: Callable[..., list[Finding]], make: Callable[..., Desk], audit: Audit, more: str
) -> None:
    count = sql("select count(*) as n from vehicle_recalls where remedy = 'Stop'")
    cut = f"select remedy from vehicle_recalls where recall_id = '{RECALL}'{more} limit 1"  # noqa: S608
    make(count, sql(cut), DONE).ask(MANAGER, WORDS)
    planned(audit, RECALL, "booked")
    (answer,) = found(RECALLS, REWORDED)
    assert (answer.state, answer.plans) == (CHANGED, [(BOOKED, MAY)])
    assert "cut its rows at a limit" in answer.why


def test_answers_of_a_persona_that_does_not_open_are_undecided(
    found: Callable[..., list[Finding]],
    as_persona: AsPersona,
    audit: Audit,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for _ in range(2):
        ask("auditor", load_context()[BY_VALUE].question, as_persona=as_persona, audit=audit)

    def broken(*_: object) -> None:
        raise duckdb.IOException

    monkeypatch.setattr("access.compile.open_persona", broken)
    assert [f.state for f in found(PAYMENTS, NOTHING)] == [OPEN, OPEN]


def test_a_file_posted_from_the_corrected_one_changes_with_it(
    found: Callable[..., list[Finding]], as_persona: AsPersona, audit: Audit
) -> None:
    (payments,) = (s for s in audit.data["sources"] if s["name"] == PAYMENTS)
    payments["sha256"] = NEW
    asked = load_context()["posted-amount-by-account-in-june"].question
    ask("auditor", asked, as_persona=as_persona, audit=audit)
    (answer,) = found(PAYMENTS, "update ledger set debit = debit * 10", also="erp-journal-lines")
    assert answer.state == CHANGED


def test_a_limit_counts_only_where_it_may_have_cut_rows() -> None:
    limited = "select a from t limit $v1"
    assert recall.chancy(limited, "duckdb", {"v1": 3}, 3)
    assert not recall.chancy(limited, "duckdb", {"v1": 3}, 2)
    assert not recall.chancy("select a from t limit 3", "duckdb", {}, 2)
    assert not recall.chancy("select a from t", "duckdb", {}, 9)
    assert recall.chancy("select a from (select a from t limit 1)", "duckdb", {}, 1)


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
    with pytest.raises(SystemExit, match="no audit log at"):
        recall.main([PAYMENTS, str(tmp_path / "typo.log")])
    monkeypatch.setattr(recall, "files_behind", lambda _: {"payments": {PAYMENTS}})
    assert recall.main([*given, "--page", str(page)]) == 0
    assert "1 recorded answers 0 changed" in capsys.readouterr().out
    (data,) = (li for li in page.read_text().splitlines() if 'id="data"' in li)
    held = json.loads(data.partition(">")[2].removesuffix("</script>"))
    assert held["findings"][0]["question"] == "</script><b>What?"


def test_a_booking_taken_back_reads_as_undone() -> None:
    signed = {"kind": "approval", "seq": 2, "proposal": {"seq": 1}, "decision": "approved"}
    posting = {"kind": "posting", "approval": {"seq": 2}, "entry": "run-1", "undone": {}}
    records = [signed | {"approver": "approver"}, posting]
    assert recall.stands(records, {"seq": 1}) == "signed by approver and undone: run-1"
