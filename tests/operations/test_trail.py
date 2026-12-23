"""One conversation's page (`operations/trail.py`): every step of its record is drawn and linked,
and stays so once the kept values are purged."""

import json
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

import pytest

from agent.ask import Audit, record
from agent.audit import FileLog
from operations import trail
from operations.trail import WHY, Conversation
from tests.models.dbt_build import Build
from tests.operations.test_recall import planned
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
    desk = make(*tried, question(), plan())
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

    assert (second["question"], second["answer"]) == ("The blue one.", "I booked it.")
    steps = cards(second)
    assert [steps[key]["name"] for key in ("answer", "check", "signature", "booking")] == [
        "Plan",
        "Checked",
        "Signed",
        "Booked",
    ]
    assert steps["answer"]["body"] == "Dealer recall, CAR-01; Message, CAR-01"
    assert ("Entry", "run-1") in steps["booking"]["facts"]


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


def test_what_the_second_agent_said_is_shown_and_so_is_its_absence(
    make: Callable[..., Desk], audit: Audit
) -> None:
    sessions = []
    for said in (verdict("The recall is another car's."), "not json"):
        sessions.append(make(plan(), checks=Script(said)).ask(MANAGER, WORDS).session)
        planned(audit, RECALL, "waiting")
    objected, silent = (cards(drawn(audit, s)[0])["check"] for s in sessions)
    assert (objected["body"], objected["text"]) == (
        "1 objection",
        "CAR-01: The recall is another car's.",
    )
    assert silent["body"] == "Gave out"


def test_the_trail_stands_once_the_kept_values_are_purged(
    make: Callable[..., Desk], audit: Audit
) -> None:
    session = make(sql(READ), ("read_list", {"name": "cars"}), plan()).ask(MANAGER, WORDS).session
    planned(audit, RECALL, "booked")
    (before,) = drawn(audit, session)
    assert isinstance(audit.log, FileLog)
    audit.log.purge(datetime.now(UTC))
    (after,) = drawn(audit, session)
    assert after["trail"]["edges"] == before["trail"]["edges"]
    assert [(c["id"], c["name"], c["facts"]) for c in cards(after).values()] == [
        (c["id"], c["name"], c["facts"]) for c in cards(before).values()
    ]
    assert (after["question"], after["answer"]) == (None, None)
    held = [c.get(key) for c in cards(after).values() for key in ("body", "rows", "text")]
    assert not any(held)
    assert WORDS not in json.dumps(after)
    assert not after["moved"]
    assert Conversation(audit.log, session, BEHIND, "another build").turns()[0]["moved"]


def test_an_answer_of_googles_own_agent_shows_the_rows_it_gave(audit: Audit) -> None:
    given = {"sql": ["select 1"], "columns": ["a"], "rows": [["5"]]}
    turn = ("auditor", "native", "Paid?", ("answered", None), [], [], "5", 1)
    record(audit, *turn, agent="native-agent", generated=given, aggregate_tables=[])
    (answer,) = drawn(audit, "native")
    shown = cards(answer)["generated"]
    assert (shown["text"], shown["rows"]["rows"]) == ("select 1", [["5"]])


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
    with pytest.raises(SystemExit, match="no conversation unknown"):
        trail.main([log, "unknown", str(page), "--warehouse", str(build.database)])
