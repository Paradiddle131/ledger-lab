"""One conversation's page (`operations/trail.py`): every step of its record is drawn and linked,
and stays so once the kept values are purged."""

import json
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

import pytest

from agent.ask import Audit, Run, record
from agent.audit import FileLog
from agent.limits import load_limits
from operations import trail
from operations.trail import WHY, Conversation, step_line
from tests.models.dbt_build import Build
from tests.operations.test_recall import changed, planned
from tests.workflow.test_desk import (
    CARS,
    MANAGER,
    RECALL,
    WORDS,
    Script,
    plan,
    question,
    sql,
    verdict,
)
from tests.workflow.test_desk import make as make  # noqa: PLC0414
from workflow.desk import Desk
from workflow.repair_plan import DRAFTED

BEHIND = {"vehicle_recalls": frozenset({"nhtsa-recalls"})}
READ = "select recall_id from vehicle_recalls order by recall_id"
LANDED = {"name": "nhtsa-recalls", "sha256": "f" * 64, "landed_at": "2026-12-01T00:00:00Z"}
Card = dict[str, Any]


def test_every_refusal_reason_of_the_log_has_its_words() -> None:
    schema = json.loads(Path("agent/audit.schema.json").read_text())
    refused = schema["$defs"]["answer"]["properties"]["refused"]
    assert set(refused["items"]["properties"]["reason"]["enum"]) == set(WHY)


def cards(turn: dict[str, Any]) -> dict[str, Card]:
    return {c["id"]: c for column in turn["trail"]["columns"] for c in column["cards"]}


def drawn(audit: Audit, session: str) -> list[dict[str, Any]]:
    assert isinstance(audit.log, FileLog)
    turns = Conversation(audit.log, session, BEHIND, audit.data["build"]["id"]).turns()
    for turn in turns:
        ends = {end for edge in turn["trail"]["edges"] for end in edge}
        assert ends <= set(cards(turn))
        assert not turn["trail"]["edges"] or set(cards(turn)) == ends
    return turns


def test_a_booking_is_followed_from_its_source_file_through_every_turn(
    make: Callable[..., Desk], audit: Audit
) -> None:
    cast(Card, audit.data)["sources"] = [LANDED]
    tried = (sql(READ), sql("delete from vehicle_recalls"), ("read_list", {"name": "cars"}))
    desk = make(*tried, question(), plan(note="CAR-02 waits for its part."))
    session = desk.ask(MANAGER, WORDS).session
    desk.ask(MANAGER, "The blue one.", session=session)
    planned(audit, RECALL, "booked")
    make(question()).ask(MANAGER, "Another conversation")
    first, second = drawn(audit, session)

    assert (first["question"], first["answer"]) == (WORDS, "Which E300?")
    steps = cards(first)
    assert set(steps) == {
        "file-nhtsa-recalls",
        "table-vehicle_recalls",
        "run-0",
        "list-0",
        "refused-0",
        "answer",
    }
    assert ("SHA-256", LANDED["sha256"]) in steps["file-nhtsa-recalls"]["facts"]
    assert [RECALL] in steps["run-0"]["rows"]["rows"]
    assert steps["list-0"]["rows"]["rows"] == [list(CARS[0].values())]
    assert steps["refused-0"]["facts"] == [
        ("Tool", "run_own_query"),
        ("Why", WHY["not-one-select"]),
    ]

    assert (second["question"], second["answer"]) == (
        "The blue one.",
        f"{DRAFTED}\nCAR-02 waits for its part.",
    )
    steps = cards(second)
    assert [steps[key]["name"] for key in ("answer", "check", "signature", "booking")] == [
        "Plan",
        "Check",
        "Signed",
        "Carried out",
    ]
    # What the person was never shown stays off the chat.
    assert steps["answer"]["texts"][1][1] == "I booked it."
    # The recall's own words fed the plan; the last query and the lists are the second agent's.
    edges = second["trail"]["edges"]
    assert {start: end for start, end in edges if start.startswith(("run", "list"))} == {
        "run-0": "answer",
        "run-1": "check",
        "list-0": "check",
        "list-1": "check",
    }
    assert steps["answer"]["body"] == "Dealer recall, CAR-01; Message, CAR-01"
    assert f"Dealer recall, CAR-01. Recall id: {RECALL}" in steps["answer"]["texts"][0][1]
    assert ("Entry", "run-1") in steps["booking"]["facts"]
    assert steps["booking"]["look"] == "ok"


def test_a_booking_cancelled_since_is_no_green_card(
    make: Callable[..., Desk], audit: Audit
) -> None:
    session = make(plan()).ask(MANAGER, WORDS).session
    planned(audit, RECALL, "booked")
    make(plan()).ask(MANAGER, "Cancel it")
    planned(audit, "", "booked", **changed("cancel_booking", 7, f"Recall {RECALL}"))
    (turn,) = drawn(audit, session)
    booking = cards(turn)["booking"]
    gone = f"CAR-01's booking for 'Recall {RECALL}' was cancelled"
    assert (booking["look"], booking["body"]) == ("", "Changed since")
    assert booking["texts"] == [("Since then", gone)]
    assert isinstance(audit.log, FileLog)
    audit.log.purge(datetime.now(UTC))
    assert cards(drawn(audit, session)[0])["booking"]["look"] == ""


def test_a_plan_that_stopped_halfway_leaves_neither_card_sure(
    make: Callable[..., Desk], audit: Audit
) -> None:
    booked = make(plan()).ask(MANAGER, WORDS).session
    planned(audit, RECALL, "booked")
    stopped = make(plan()).ask(MANAGER, "Cancel it").session
    planned(audit, "", "stopped", **changed("cancel_booking", 7, f"Recall {RECALL}"))
    first, second = (cards(drawn(audit, s)[0])["booking"] for s in (booked, stopped))
    assert (first["look"], first["body"]) == ("", "May have changed since")
    assert "may have been cancelled" in first["texts"][0][1]
    assert (second["name"], second["look"]) == ("Not carried out in full", "bad")
    assert second["body"] == "Part of it may be done"


def test_a_steps_text_stays_on_its_line() -> None:
    step = {"action": "message", "car": "CAR-01", "text": "Dear Ana,\nplease come."}
    assert step_line(step) == "Message, CAR-01. Text: Dear Ana, please come."


@pytest.mark.parametrize(
    ("end", "name"), [("waiting", "Waits for a signature"), ("withdrawn", "Withdrawn")]
)
def test_a_plan_nobody_signed_ends_there(
    make: Callable[..., Desk], audit: Audit, end: str, name: str
) -> None:
    session = make(plan()).ask(MANAGER, WORDS).session
    planned(audit, RECALL, end)
    (turn,) = drawn(audit, session)
    assert cards(turn)["signature"]["name"] == name
    assert "booking" not in cards(turn)


def test_a_plan_that_was_never_put_up_for_signature_says_so(
    make: Callable[..., Desk], audit: Audit
) -> None:
    checks = Script(verdict("Wrong car."))
    (turn,) = drawn(audit, make(plan(), checks=checks).ask(MANAGER, WORDS).session)
    steps = cards(turn)
    assert steps["check"]["texts"][0][1] == "CAR-01: Wrong car."
    assert steps["signature"]["name"] == "Never put up for signature"


def test_a_booking_the_erp_refused_and_a_rejected_plan_are_no_success(
    make: Callable[..., Desk], audit: Audit
) -> None:
    session = make(plan()).ask(MANAGER, WORDS).session
    planned(audit, RECALL, "booked")
    assert isinstance(audit.log, FileLog)
    held = Conversation(audit.log, session, BEHIND, "")
    approval, posting = held.records[-2:]
    posting["undone"] = True
    booking = cards(held.turns()[0])["booking"]
    assert (booking["name"], booking["look"]) == ("Undone", "bad")
    approval["decision"] = "rejected"
    signature = cards(held.turns()[0])["signature"]
    assert (signature["name"], signature["look"]) == ("Rejected", "bad")


def test_a_failed_turn_keeps_its_query_and_claims_no_deleted_text(audit: Audit) -> None:
    cast(Card, audit.data)["sources"] = [LANDED]
    # A model may write a table's name in any case.
    text = "select recall_id from VEHICLE_RECALLS"
    run = Run(text, {}, "auditor", "job-1", "2026-12-01T00:00:00Z", ("recall_id",), ((RECALL,),))
    record(audit, "auditor", "own", "Which?", ("failed", "model-error"), [], [run], None)
    (turn,) = drawn(audit, "own")
    assert turn["silent"]
    steps = cards(turn)
    assert set(steps) == {"file-nhtsa-recalls", "table-vehicle_recalls", "run-0", "answer"}
    assert "texts" not in steps["run-0"]


def test_what_the_second_agent_said_is_shown_and_so_is_its_absence(
    make: Callable[..., Desk], audit: Audit
) -> None:
    sessions = []
    for said in (verdict("The recall is another car's."), "not json"):
        sessions.append(make(plan(), checks=Script(said)).ask(MANAGER, WORDS).session)
        planned(audit, RECALL, "waiting")
    objected, silent = (cards(drawn(audit, s)[0])["check"] for s in sessions)
    assert (objected["body"], objected["texts"][0][1]) == (
        "1 objection",
        "CAR-01: The recall is another car's.",
    )
    assert (silent["body"], silent["texts"][0][1]) == ("Gave out", "Not checked")


def test_a_warning_code_found_is_not_the_second_agents_objection(
    make: Callable[..., Desk], audit: Audit, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("workflow.checker.undriveable", lambda *_: ["CAR-01: do not drive"])
    session = make(plan()).ask(MANAGER, WORDS).session
    planned(audit, RECALL, "waiting")
    check = cards(drawn(audit, session)[0])["check"]
    assert check["body"] == "no objections"
    assert dict(check["texts"]) == {
        "Objections": "None",
        "Warnings found by code": "CAR-01: do not drive",
    }


def test_the_second_agents_lists_are_its_own_even_when_its_query_was_refused(
    make: Callable[..., Desk], audit: Audit
) -> None:
    # The recall's own words take the one query.
    limits = replace(load_limits(), queries_per_turn=1)
    session = make(plan(), limits=limits).ask(MANAGER, WORDS).session
    planned(audit, RECALL, "waiting")
    (turn,) = drawn(audit, session)
    assert dict(turn["trail"]["edges"])["list-1"] == "check"
    assert isinstance(audit.log, FileLog)
    audit.log.purge(datetime.now(UTC))
    (after,) = drawn(audit, session)
    assert cards(turn)["check"] == cards(after)["check"]
    assert cards(after)["check"]["name"] == "Gave out"


def test_the_trail_stands_once_the_kept_values_are_purged(
    make: Callable[..., Desk], audit: Audit
) -> None:
    session = make(sql(READ), ("read_list", {"name": "cars"}), plan()).ask(MANAGER, WORDS).session
    planned(audit, RECALL, "booked")
    (before,) = drawn(audit, session)
    # The desk read the cars first; the second agent then read both lists.
    ends = dict(before["trail"]["edges"])
    assert [ends[f"list-{i}"] for i in range(3)] == ["answer", "check", "check"]
    assert isinstance(audit.log, FileLog)
    audit.log.purge(datetime.now(UTC))
    (after,) = drawn(audit, session)
    assert after["trail"]["edges"] == before["trail"]["edges"]
    assert [(c["id"], c["name"], c["facts"]) for c in cards(after).values()] == [
        (c["id"], c["name"], c["facts"]) for c in cards(before).values()
    ]
    assert (after["question"], after["answer"]) == (None, None)
    for card in cards(after).values():
        assert set(card) == set(cards(before)[card["id"]])
        assert (
            not card.get("body")
            and not card.get("rows")
            and not any(text for _, text in card.get("texts", ()))
        )
    assert WORDS not in json.dumps(after)
    assert not after["moved"]
    assert Conversation(audit.log, session, BEHIND, "another build").turns()[0]["moved"]


def test_an_answer_of_googles_own_agent_shows_the_rows_it_gave(audit: Audit) -> None:
    given = {"sql": ["select 1"], "columns": ["a"], "rows": [["5"]]}
    turn = ("auditor", "native", "Paid?", ("answered", None), [], [], "5", 1)
    record(audit, *turn, agent="native-agent", generated=given, aggregate_tables=[])
    (answer,) = drawn(audit, "native")
    shown = cards(answer)["generated"]
    assert (shown["texts"][0][1], shown["rows"]["rows"]) == ("select 1", [["5"]])


def test_the_command_writes_a_page_no_text_can_break_out_of(
    build: Build,
    audit: Audit,
    make: Callable[..., Desk],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert isinstance(audit.log, FileLog)
    monkeypatch.setattr(trail, "data_beside", lambda _: audit.data)
    monkeypatch.setattr(trail, "results_beside", lambda _: build.cwd)
    session = make(question("</script><b>Which?")).ask(MANAGER, WORDS).session
    page = tmp_path / "trail.html"
    log = str(audit.log.path)
    assert trail.main([log, session, str(page), "--warehouse", str(build.database)]) == 0
    written = page.read_text()
    assert "</script><b>" not in written and "\\u003c/script>\\u003cb>Which?" in written
    with pytest.raises(
        SystemExit, match=f"no conversation unknown, only:\n{session}  .*{WORDS[:9]}"
    ):
        trail.main([log, "unknown", str(page), "--warehouse", str(build.database)])
