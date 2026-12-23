"""An answer from a file with an open data alarm says so, and only the reader sees it."""

import json
from datetime import date
from pathlib import Path
from typing import Any

import duckdb
import pytest

from agent import feeds
from agent.ask import Answer, Audit, Conversation, ask, load_context
from agent.audit import FileLog
from agent.model import Exchange
from operations.replay import replay
from tests.agent.test_sessions import Recorder
from tests.models.dbt_build import Build, built
from tests.models.test_feeds import landing as landing  # noqa: PLC0414

ANALYST = "safety-analyst"
VEHICLE = [
    "recalls-after-complaints-rate",
    "vehicle-complaints-by-make",
    "vehicle-complaints-by-month",
    "vehicle-complaints-by-part",
]


class Kept:
    """A session store in memory."""

    def __init__(self) -> None:
        self.turns: tuple[Exchange, ...] = ()

    def history(self, session: str, persona: str) -> tuple[Exchange, ...]:  # noqa: ARG002
        return self.turns

    def add(self, session: str, persona: str, exchange: Exchange, at: object) -> None:  # noqa: ARG002
        self.turns += (exchange,)


@pytest.fixture(scope="module")
def stalled(landing: Path, tmp_path_factory: pytest.TempPathFactory) -> Build:
    tmp = tmp_path_factory.mktemp("stalled")
    day = date(2026, 12, 8)
    replay(landing, tmp / "landing", day, "stalled")
    select = ("--select", "+feed_alarms", "+vehicle_recalls", "+complaint_parts")
    return built(tmp, "landed", tmp / "landing", *select, feed_day=str(day))


def manifest(build: Build) -> dict[str, Any]:
    return json.loads((build.cwd / "target" / "manifest.json").read_text())


def noted(build: Build, change: str = "") -> dict[str, tuple[str, ...]]:
    """The build's notes, its alarms first changed by the SQL `change`."""
    with duckdb.connect() as db:
        db.execute(f"attach '{build.database}' as w (read_only)")
        db.execute("create table feed_alarms as from w.feed_alarms")
        db.execute(change or "select 1")
        return feeds.notes(manifest(build), db.execute(feeds.OPEN).fetchall())


def asked(build: Build, audit: Audit, key: str, notes: Any, **more: Any) -> Answer:
    def connect(_persona: str) -> duckdb.DuckDBPyConnection:
        return duckdb.connect(str(build.database), read_only=True)

    question = load_context()[key].question
    return ask(ANALYST, question, as_persona=connect, audit=audit, notes=notes, **more)


def test_dbt_s_lineage_names_the_files_behind_a_table(stalled: Build) -> None:
    files = feeds.files_behind(manifest(stalled))
    assert files["complaint_parts"] == {"nhtsa-complaints"}
    assert files["vehicle_recalls"] == {"nhtsa-complaints", "nhtsa-recalls"}


@pytest.mark.parametrize("key", VEHICLE)
def test_an_open_alarm_adds_its_note_and_a_closed_one_or_none_does_not(
    stalled: Build, audit: Audit, key: str
) -> None:
    closed = noted(stalled, "update feed_alarms set closed_because = 'A quiet week'")
    answers = [asked(stalled, audit, key, notes) for notes in (noted(stalled), closed, None)]
    assert ["Data alarm" in answer.text for answer in answers] == [True, False, False]
    assert "nhtsa-complaints file" in answers[0].text
    assert "week of 30 November 2026" in answers[0].text
    figures = [[sorted(c.rows) for c in answer.citations] for answer in answers]
    assert figures[0] == figures[1] == figures[2] != []


def test_an_alarm_on_a_file_the_query_does_not_read_adds_no_note(
    stalled: Build, audit: Audit
) -> None:
    recalls = noted(stalled, "update feed_alarms set file = 'nhtsa-recalls'")
    texts = [asked(stalled, audit, key, recalls).text for key in (VEHICLE[0], VEHICLE[3])]
    assert ["Data alarm" in text for text in texts] == [True, False]


@pytest.mark.parametrize(
    ("usual", "amount", "says"),
    [(2414.3, 4764.0, "4,764, usually 2,414"), (3.55e-05, 0.0213, "0.0213, usually 0")],
)
def test_a_note_writes_figures_out(usual: float, amount: float, says: str) -> None:
    assert f"(rows: {says})" in feeds.note(
        [("nhtsa-complaints", date(2026, 11, 2), "", "rows", usual, amount)]
    )


def test_the_audit_record_holds_the_note_and_the_next_prompt_does_not(
    stalled: Build, audit: Audit
) -> None:
    model, seen = Recorder(), Conversation(Kept(), "one")
    first, _ = (
        asked(stalled, audit, VEHICLE[0], noted(stalled), model=model, conversation=seen)
        for _ in range(2)
    )
    assert "Data alarm" in first.text
    assert isinstance(audit.log, FileLog)
    assert json.loads((audit.log.kept / "0.json").read_text())["answer"][1] == first.text
    (before,) = model.turns[-1].history
    assert before.answer == first.text.split("\n\nData alarm")[0]
