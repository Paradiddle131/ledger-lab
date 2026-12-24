"""The repair desk's agent (`workflow/desk.py`) on a scripted model over the sample build: what it
may read, how a stopped request resumes, and what the audit log keeps."""

import asyncio
import json
import subprocess
import sys
import uuid
from collections.abc import AsyncGenerator, Callable, Mapping
from contextlib import nullcontext
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any, cast

import duckdb
import pytest
from google.adk.models.base_llm import BaseLlm
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.genai import types
from pydantic import PrivateAttr

from access.compile import connect
from agent.ask import Audit, NoPersonaError
from agent.audit import FileLog, verify_chain
from agent.hosted import ModelUnavailable
from agent.limits import load_limits
from agent.model import ModelNotConfigured, VerifiedQuery
from agent.sessions import ForeignSession
from tests.stack import stack_database
from workflow import desk
from workflow.approval import Refused
from workflow.desk import Desk, Handed, NotOneSelect, bounded
from workflow.repair_plan import DRAFTED, Plan

AsPersona = Callable[[str], duckdb.DuckDBPyConnection]
REPO = Path(__file__).resolve().parents[2]
MANAGER = "fleet-manager"
TODAY = date(2026, 12, 22)
RECALL = "25V900000"
WORDS = "The E300's brake pedal sinks. Get it fixed."
CAR = {"car": "CAR-01", "make": "NORTH-STAR", "model": "E300", "model_year": 2024}
CARS = [CAR | {"recalls_done": []}]
Step = str | tuple[str, dict[str, Any]]
Usage = types.GenerateContentResponseUsageMetadata
THOUGHT = types.Part(text="Hm.", thought=True, thought_signature=b"signed")


def plan(
    recall: str = RECALL, text: str = "Please take the car to the dealer.", note: str = ""
) -> Step:
    booked = {"action": "dealer_recall", "car": "CAR-01", "recall_id": recall}
    told = {"action": "message", "car": "CAR-01", "text": text}
    return "finish_task", {"answer": "I booked it.", "actions": [booked, told], "note": note}


def verdict(*why: str) -> Step:
    return json.dumps({"objections": [{"car": "CAR-01", "why": each} for each in why]})


def sql(text: str) -> Step:
    return "run_own_query", {"sql": text}


def question(text: str = "Which E300?") -> Step:
    return "ask_person", {"question": text}


class Script(BaseLlm):
    """Plays one step a call, and keeps what it was shown."""

    model: str = "script"
    _steps: list[Step] = PrivateAttr()
    _usage: Usage | None = PrivateAttr()
    _thinks: bool = PrivateAttr()
    _shown: list[LlmRequest] = PrivateAttr(default_factory=list)

    def __init__(self, *steps: Step, usage: Usage | None = None, thinks: bool = False) -> None:
        super().__init__(model="script")
        self._steps, self._usage, self._thinks = list(steps), usage, thinks

    async def generate_content_async(
        self, llm_request: LlmRequest, stream: bool = False
    ) -> AsyncGenerator[LlmResponse]:
        self._shown.append(llm_request.model_copy(deep=True))
        step = self._steps.pop(0)
        if isinstance(step, str):
            part = types.Part(text=step)
        else:
            call = types.FunctionCall(id=uuid.uuid4().hex, name=step[0], args=step[1])
            part = types.Part(function_call=call)
        parts = [THOUGHT, part] if self._thinks else [part]
        yield LlmResponse(
            content=types.Content(role="model", parts=parts), usage_metadata=self._usage
        )

    def answers(self) -> list[str]:
        """Each tool's answer, as the last call was shown them."""
        parts = [p for c in self._shown[-1].contents for p in c.parts or []]
        return [json.dumps(p.function_response.response) for p in parts if p.function_response]

    def system(self) -> str:
        return str(self._shown[0].config.system_instruction)


@pytest.fixture
def make(as_persona: AsPersona, audit: Audit, tmp_path: Path) -> Callable[..., Desk]:
    def made(*steps: Step, usage: Usage | None = None, **more: Any) -> Desk:
        given: dict[str, Any] = {
            "as_persona": as_persona,
            "audit": audit,
            "lists": {"cars": lambda _: CARS, "parts": lambda _: []},
            "model": Script(*steps, usage=usage),
            "checks": Script(verdict()),
            "database": f"sqlite+aiosqlite:///{tmp_path / 'desk.db'}",
            "today": lambda: TODAY,
        }
        return Desk(**given | more)

    return made


class Waiting:
    """One plan that waits, and a house rule that refuses a message about noon."""

    def __init__(self) -> None:
        self.stands = "waits for a signature"

    def check(self, plan: Mapping[str, Any], read: Callable[..., Any]) -> dict[str, Any]:
        assert read("cars") == CARS
        assert plan["recalls"][0]["recall_id"] == RECALL
        if "noon" in plan["actions"][1]["text"]:
            raise Refused("no repair at noon")
        return {"quote": {"starter motor": {"unit_cost": 310}}}

    def told(self, session: str) -> list[str]:
        return [f"- the first plan: {self.stands}"]

    def withdraw(self, session: str) -> str:
        self.stands = "withdrawn"
        return self.stands


def answers(desk: Desk) -> list[str]:
    assert isinstance(desk.model, Script)
    return desk.model.answers()


def records(audit: Audit) -> list[dict[str, Any]]:
    found = audit.log.records()
    verify_chain(found)
    return found


def kept(audit: Audit, seq: int) -> dict[str, Any]:
    assert isinstance(audit.log, FileLog)
    return json.loads((audit.log.kept / f"{seq}.json").read_text())


def test_a_request_becomes_one_proposal_on_the_recalls_own_words(
    make: Callable[..., Desk], audit: Audit
) -> None:
    handed = make(
        ("read_list", {"name": "cars"}),
        sql(f"select recall_id from recalled_vehicles where recall_id = '{RECALL}'"),  # noqa: S608
        plan(),
    ).ask(MANAGER, WORDS)
    assert (handed.outcome, handed.text) == ("answered", DRAFTED)
    made = handed.proposal
    assert made is not None
    assert made["requester"] == {"persona": MANAGER, "session": handed.session, "turn": 1}
    assert (made["request"], made["asked"], made["planned_on"]) == (WORDS, [], "2026-12-22")
    assert made["recalls"] == [
        {
            "recall_id": RECALL,
            "defect": "The brake pedal may lose pressure.",
            "remedy": "Dealers will replace the part, free of charge.",
        }
    ]
    (record,) = records(audit)
    assert (record["agent"], record["outcome"]) == ("repair-desk", "answered")
    # The query it wrote, the one that read the recall's words and the checker's, values sealed.
    assert [run["as"] for run in record["runs"]] == [MANAGER] * 3
    assert RECALL not in json.dumps(record)
    opened = kept(audit, 0)
    assert opened["question"][1] == WORDS
    assert json.loads(opened["answer"][1]) == made
    # The desk's own read, then the checker's two.
    assert [read["name"] for read in record["lists"]] == ["cars", "cars", "parts"]
    assert opened["lists/0/rows"][1] == CARS
    assert CAR["car"] not in json.dumps(record) and "refused" not in record


@pytest.mark.parametrize(
    ("asked", "why"),
    [
        ("select * from payments", "payments does not exist"),
        ("select injuries from vehicle_complaints", "injuries"),
        ("delete from vehicle_recalls", "only one SELECT"),
        ("select 1; select 1", "only one SELECT"),
        ("select make, count(*) from recalled_vehicles group by 1", "not its position"),
        ("select * from read_text('/etc/hostname')", "disabled by configuration"),
    ],
)
def test_a_query_outside_its_grants_a_write_and_a_second_statement_are_refused(
    make: Callable[..., Desk], audit: Audit, asked: str, why: str
) -> None:
    made = make(sql(asked), question())
    assert made.ask(MANAGER, WORDS).outcome == "asked"
    (answer,) = answers(made)
    assert "error: " in answer and why in answer
    (record,) = records(audit)
    assert (record["runs"], [call["tool"] for call in record["refused"]]) == (
        [],
        ["run_own_query"],
    )


@pytest.mark.parametrize(
    ("step", "refused"),
    [
        (("finish_task", {"answer": "x"}), {"tool": "finish_task", "reason": "not-a-call"}),
        (
            ("finish_task", {"answer": "x", "actions": [{"action": "nope"}]}),
            {"tool": "finish_task", "reason": "not-a-call"},
        ),
        (("run_own_query", {}), {"tool": "run_own_query", "reason": "not-a-call"}),
        (("read_list", {"name": "vans"}), {"tool": "read_list", "reason": "not-a-call"}),
        (("ask_person", {}), {"tool": "ask_person", "reason": "not-a-call"}),
        (sql("delete from vehicle_recalls"), {"tool": "run_own_query", "reason": "not-one-select"}),
        (sql("select * from payments"), {"tool": "run_own_query", "reason": "failed"}),
        (
            sql("select count(*) from range(10000000) a, range(1000000) b, vehicle_recalls"),
            {"tool": "run_own_query", "reason": "spending-cap"},
        ),
        (("withdraw_plan", {}), {"tool": "withdraw_plan", "reason": "not-a-call"}),
        # A name the model made up is its own text.
        (("book the car", {}), {"reason": "policy"}),
        (("jane-doe-0142", {}), {"reason": "policy"}),
    ],
)
def test_the_record_names_each_call_the_desk_refused(
    make: Callable[..., Desk], audit: Audit, step: Step, refused: dict[str, str]
) -> None:
    make(step, question()).ask(MANAGER, WORDS)
    assert records(audit)[0]["refused"] == [refused]


def test_a_query_the_model_did_not_write_is_not_recorded_as_its_call(
    make: Callable[..., Desk], audit: Audit
) -> None:
    # The recall's own words take the one query, so the checker's is refused.
    limits = replace(load_limits(), queries_per_turn=1)
    make(plan(), limits=limits).ask(MANAGER, WORDS)
    make(plan(), question(), limits=replace(limits, queries_per_turn=0)).ask(MANAGER, WORDS)
    capped = [{"tool": "finish_task", "reason": "call-cap"}]
    assert [r.get("refused") for r in records(audit)] == [None, capped]


def test_the_engine_itself_refuses_a_write_the_statement_check_would_miss(
    as_persona: AsPersona,
) -> None:
    for write in ("delete from fleet_repair.vehicle_recalls", "create table t as select 1"):
        with pytest.raises(duckdb.Error, match="read-only"):
            as_persona(MANAGER).execute(write)


def test_a_long_result_is_cut_and_a_short_one_keeps_its_limit() -> None:
    assert bounded("select make from recalled_vehicles").endswith("LIMIT 61")
    assert bounded("select make from recalled_vehicles limit 5000").endswith("LIMIT 61")
    assert bounded("select make from recalled_vehicles limit 5").endswith("LIMIT 5")
    with pytest.raises(NotOneSelect):
        bounded("selec make")


CHILD = "import sys; from tests.workflow.test_desk import answer; answer(*sys.argv[1:])"


def answer(folder: str, database: str, session: str) -> None:
    """The reply to an open question, in a process of its own."""
    at = Path(folder)
    audit = Audit(
        FileLog(at / "audit" / "log.jsonl", at / "audit" / "kept"),
        *json.loads((at / "about.json").read_text()),
    )
    made = Desk(
        as_persona=lambda _: connect(Path(database)),
        audit=audit,
        lists={"cars": lambda _: CARS, "parts": lambda _: []},
        model=Script(plan()),
        checks=Script(verdict()),
        database=f"sqlite+aiosqlite:///{at / 'desk.db'}",
        today=lambda: TODAY + timedelta(days=1),
    )
    handed = made.ask(MANAGER, "The 2024 one.", session)
    print(json.dumps([answers(made), handed.turn, handed.proposal]))


def test_a_stopped_request_resumes_in_a_new_process(
    make: Callable[..., Desk], audit: Audit, as_persona: AsPersona, tmp_path: Path
) -> None:
    stopped = make(question()).ask(MANAGER, WORDS)
    assert (stopped.outcome, stopped.text, stopped.proposal) == ("asked", "Which E300?", None)
    (tmp_path / "about.json").write_text(json.dumps([audit.release, dict(audit.data)]))
    (path,) = (
        as_persona(MANAGER)
        .execute("select path from duckdb_databases() where not internal")
        .fetchall()[0]
    )
    as_persona(MANAGER).close()
    child = subprocess.run(
        [sys.executable, "-c", CHILD, str(tmp_path), path, stopped.session],
        capture_output=True,
        text=True,
        check=False,
        cwd=REPO,
    )
    assert child.returncode == 0, child.stderr
    (shown, turn, made) = json.loads(child.stdout.splitlines()[-1])
    assert (shown, turn) == ([json.dumps({"result": "The 2024 one."})], 2)
    assert made["request"] == WORDS
    assert made["asked"] == [{"question": "Which E300?", "reply": "The 2024 one."}]
    assert made["planned_on"] == "2026-12-23"
    assert [(r["outcome"], r["asker"]["turn"]) for r in records(audit)] == [
        ("asked", 1),
        ("answered", 2),
    ]
    assert kept(audit, 0)["answer"][1] == "Which E300?"


def test_a_question_in_plain_text_stops_too_and_a_plan_can_be_changed(
    make: Callable[..., Desk],
) -> None:
    first = make("Which E300?").ask(MANAGER, WORDS)
    assert (first.outcome, first.text) == ("asked", "Which E300?")
    second = make(plan(note="No other fault.")).ask(MANAGER, "The 2024 one.", first.session)
    third = make(plan(text="Come at noon.")).ask(MANAGER, "Tell them noon.", first.session)
    assert second.proposal and third.proposal
    assert third.proposal["actions"][1]["text"] == "Come at noon."
    assert third.proposal["asked"] == [
        {"question": "Which E300?", "reply": "The 2024 one."},
        {"question": f"{DRAFTED}\nNo other fault.", "reply": "Tell them noon."},
    ]


def test_the_checker_objects_beside_the_plan_and_never_changes_it(
    make: Callable[..., Desk], audit: Audit
) -> None:
    first = make(question()).ask(MANAGER, WORDS)
    done = CAR | {"car": "CAR-02", "recalls_done": [RECALL]}
    used = Usage(prompt_token_count=30, candidates_token_count=5)
    checks = Script(verdict("The recall is about brakes."), usage=used)
    lists = {"cars": lambda _: [*CARS, done], "parts": lambda _: [{"part": "door mirror"}]}
    made = make(plan(note="No other fault."), checks=checks, lists=lists)
    signed = made.ask(MANAGER, "The 2024 one.", first.session).proposal
    drafted = plan(note="No other fault.")[1]
    assert signed is not None and isinstance(drafted, dict)
    assert signed["objections"] == ["CAR-01: The recall is about brakes."]
    assert Plan.model_validate(drafted).model_dump(mode="json") == {
        key: signed[key] for key in drafted
    }
    assert json.loads(kept(audit, 1)["answer"][1]) == signed
    (asked,) = checks._shown
    assert not (asked.config.tools or [])
    assert desk.RULES in checks.system() and made.usage == [30, 5]
    shown = str(asked.contents[0].parts)
    waits = f"- {RECALL}, {CAR['car']}, received"
    told = drafted["actions"][1]["text"]
    for text in (
        WORDS,
        "Which E300?",
        "The 2024 one.",
        waits,
        "free of",
        told,
        "door mirror",
        "No other fault.",
    ):
        assert text in shown


@pytest.mark.parametrize("why", ["model", "words", "shape", "query", "list"])
def test_a_plan_that_could_not_be_checked_says_so_and_logs_no_words(
    make: Callable[..., Desk], caplog: pytest.LogCaptureFixture, why: str
) -> None:
    says = {"model": [], "words": ["Ask Planted Person."], "shape": ['{"objections": "Planted"}']}
    limits = replace(load_limits(), queries_per_turn=1 if why == "query" else 9)

    def cars(_: str) -> list[dict[str, Any]]:
        if why == "list":
            raise ConnectionError("Planted")
        return CARS

    checks = Script(*says.get(why, [verdict()]))
    lists = {"cars": cars, "parts": lambda _: []}
    signed = make(plan(), checks=checks, limits=limits, lists=lists).ask(MANAGER, WORDS).proposal
    assert signed is not None and signed["objections"] is None and signed["actions"]
    assert signed["warnings"] == (None if why in ("query", "list") else [])
    assert "Planted" not in caplog.text and ("not checked" in caplog.text) == (why != "query")


@pytest.mark.parametrize("step", [question("See www.example.org?"), "Look at bit.ly/abc."])
def test_a_link_in_a_question_or_a_reply_is_not_shown(
    make: Callable[..., Desk], audit: Audit, step: Step
) -> None:
    handed = make(step).ask(MANAGER, WORDS)
    assert (handed.outcome, handed.text) == ("asked", desk.LINKED)
    assert kept(audit, 0)["answer"][1] == desk.LINKED
    signed = make(plan()).ask(MANAGER, "The 2024 one.", handed.session).proposal
    assert signed is not None and signed["asked"][0]["question"] == desk.LINKED


def test_an_answer_alone_is_not_checked(make: Callable[..., Desk]) -> None:
    checks = Script()
    answer = ("finish_task", {"answer": "567 complaints.", "actions": []})
    signed = make(answer, checks=checks).ask(MANAGER, "How many?").proposal
    assert signed is not None and "objections" not in signed and checks._shown == []


@pytest.mark.parametrize("args", [{"text": "Which?"}, {}])
def test_a_question_without_its_text_does_not_hold_back_the_plan(
    make: Callable[..., Desk], audit: Audit, args: dict[str, Any]
) -> None:
    made = make(("ask_person", args), plan())
    handed = made.ask(MANAGER, WORDS)
    assert "mandatory input parameters" in answers(made)[0]
    assert handed.outcome == "answered" and handed.proposal is not None
    assert [r["outcome"] for r in records(audit)] == ["answered"]


@pytest.mark.parametrize(
    ("wrong", "why"),
    [
        (plan("26V999999"), "no recall has the id 26V999999"),
        (plan(text="Confirm at https://example.com now."), "holds an address"),
        (plan(note="Confirm at https://example.com now."), "holds an address"),
        (("finish_task", {"answer": "Done.", "actions": [{"action": "pay"}]}), "validation"),
    ],
)
def test_a_plan_that_cannot_be_handed_in_goes_back_to_the_model(
    make: Callable[..., Desk], wrong: Step, why: str
) -> None:
    made = make(wrong, plan())
    handed = made.ask(MANAGER, WORDS)
    assert why in answers(made)[0]
    assert handed.proposal is not None and handed.proposal["recalls"][0]["recall_id"] == RECALL


def test_a_question_after_a_refused_plan_is_shown_alone(make: Callable[..., Desk]) -> None:
    made = make(plan(text="Come at noon."), question(), plans=Waiting())
    assert made.ask(MANAGER, WORDS).text == "Which E300?"


def test_a_plan_a_house_rule_refuses_goes_back_to_the_model(
    make: Callable[..., Desk], audit: Audit
) -> None:
    made = make(plan(text="Come at noon."), plan(), plans=Waiting())
    handed = made.ask(MANAGER, WORDS)
    assert "the house rules refuse it: no repair at noon" in answers(made)[0]
    assert handed.proposal is not None and "noon" not in str(handed.proposal["actions"])
    assert handed.proposal["quote"] == {"starter motor": {"unit_cost": 310}}
    (record,) = records(audit)
    assert record["refused"] == [{"tool": "finish_task", "reason": "plan-rule"}]
    # Each plan's prices, then the checker.
    assert [read["name"] for read in record["lists"]] == ["cars"] * 3 + ["parts"]


def test_the_desk_is_told_where_its_plans_stand_and_can_take_one_back(
    make: Callable[..., Desk],
) -> None:
    plans = Waiting()
    first = make(question()).ask(MANAGER, WORDS)
    done = ("finish_task", {"answer": "Withdrawn.", "actions": []})
    made = make(("withdraw_plan", {}), done, plans=plans)
    assert made.ask(MANAGER, "Forget it.", first.session).text == "Withdrawn."
    assert "withdrawn" in answers(made)[-1]
    later = make(question(), plans=plans)
    later.ask(MANAGER, "Is it booked?", first.session)
    assert isinstance(later.model, Script)
    contents = later.model._shown[0].contents
    # Beside the newest words alone: what stood earlier would be out of date.
    assert "the first plan: withdrawn" in str(contents[-1])
    assert "the first plan" not in str(contents[:-1])
    alone = make(question())
    alone.ask(MANAGER, WORDS)
    assert isinstance(alone.model, Script)
    assert "withdraw_plan" not in alone.model._shown[0].tools_dict


def test_the_signer_reads_that_a_planned_car_must_not_be_driven(make: Callable[..., Desk]) -> None:
    job = {"action": "workshop", "car": "CAR-01", "date": "2026-12-23", "work": "Fit a mirror"}
    told = {"action": "message", "car": "CAR-01", "text": "Come tomorrow."}
    mirror = ("finish_task", {"answer": "Tomorrow.", "actions": [job | {"part": None}, told]})
    signed = make(mirror).ask(MANAGER, "Fix the mirror.").proposal
    says = f"CAR-01: open recall {RECALL} says not to drive it, and this plan does not book it"
    assert signed is not None and signed["warnings"] == [says]
    assert signed["objections"] == []
    lost = make(mirror, checks=Script()).ask(MANAGER, "Fix the mirror.").proposal
    assert lost is not None and (lost["warnings"], lost["objections"]) == ([says], None)
    booked = make(plan()).ask(MANAGER, WORDS).proposal
    assert booked is not None and booked["warnings"] == [] == booked["objections"]


def test_only_this_messages_thinking_goes_back_to_the_model(make: Callable[..., Desk]) -> None:
    """Claude refuses older thinking once the prompt has changed, as it does each day."""

    def thoughts(shown: LlmRequest) -> int:
        return sum(p == THOUGHT for c in shown.contents for p in c.parts or [])

    count = sql("select count(*) from vehicle_recalls")
    first = make(model=Script(count, question(), thinks=True)).ask(MANAGER, WORDS)
    model = Script(count, plan(), thinks=True)
    make(model=model).ask(MANAGER, "The 2024 one.", first.session)
    assert [thoughts(shown) for shown in model._shown] == [0, 1]


def test_only_the_fleet_manager_gets_the_desk_and_only_their_own_session(
    make: Callable[..., Desk], audit: Audit
) -> None:
    mine = make(question()).ask(MANAGER, WORDS)
    with pytest.raises(PermissionError):
        make().ask("safety-analyst", WORDS)
    with pytest.raises(ForeignSession):
        make().ask("safety-analyst", "The 2024 one.", mine.session)
    with pytest.raises(NoPersonaError):
        make().ask("nobody", WORDS)
    assert [(r["outcome"], r.get("reason")) for r in records(audit)] == [
        ("asked", None),
        ("refused", "policy"),
        ("refused", "foreign-session"),
        ("refused", "no-identity"),
    ]


def test_a_tool_the_policy_does_not_name_is_refused(
    make: Callable[..., Desk], audit: Audit, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = desk.authorize

    def without_queries(principal: Any, action: str, resource: Any, context: Any) -> Any:
        named = "unnamed" if action == "run_own_query" else action
        return real(principal, named, resource, context)

    monkeypatch.setattr(desk, "authorize", without_queries)
    made = make(sql("select count(*) from vehicle_recalls"), question())
    made.ask(MANAGER, WORDS)
    assert "the tool policy denied it" in answers(made)[0]
    assert records(audit)[0]["refused"] == [{"tool": "run_own_query", "reason": "policy"}]


def test_a_request_stopped_at_its_cap_carries_on_when_told_to(make: Callable[..., Desk]) -> None:
    stopped = make(*[sql("select count(*) from vehicle_recalls")] * 20).ask(MANAGER, WORDS)
    handed = make(plan()).ask(MANAGER, "Go on.", stopped.session)
    assert handed.proposal is not None and handed.proposal["request"] == WORDS


def test_the_turns_caps_hold(make: Callable[..., Desk], audit: Audit) -> None:
    limits = load_limits()
    count = sql("select count(*) from vehicle_recalls")
    stopped = make(*[count] * 20).ask(MANAGER, WORDS)
    assert stopped.outcome == "stopped" and stopped.proposal is None
    assert len(records(audit)[0]["runs"]) == limits.model_calls_per_turn - 1
    assert 'Reply "go on"' in stopped.text
    few = make(count, count, question(), limits=replace(limits, queries_per_turn=1))
    few.ask(MANAGER, WORDS)
    assert "no more than 1 queries run" in answers(few)[1]
    assert [call["reason"] for call in records(audit)[1]["refused"]] == ["call-cap"]
    none = make(limits=replace(limits, turns_per_person_per_day=2)).ask(MANAGER, WORDS)
    assert none.outcome == "stopped"
    assert [r.get("reason") for r in records(audit)] == ["model-call-cap", None, "turn-cap"]


def test_a_model_or_a_list_that_fails_is_recorded_and_raised(
    make: Callable[..., Desk], audit: Audit
) -> None:
    with pytest.raises(IndexError):
        make().ask(MANAGER, WORDS)

    def broken(_: str) -> list[dict[str, Any]]:
        raise ConnectionError("the ERP is down")

    with pytest.raises(ConnectionError):
        make(("read_list", {"name": "cars"}), lists={"cars": broken}).ask(MANAGER, WORDS)
    assert [r["reason"] for r in records(audit)] == ["model-error", "tool-error"]


def test_the_model_is_shown_its_own_columns_and_the_checked_queries_it_may_run(
    make: Callable[..., Desk],
) -> None:
    mine = VerifiedQuery("n", "How many recalls?", "m", 1, "select count(*) from vehicle_recalls")
    other = VerifiedQuery("p", "How much was paid?", "m", 1, "select sum(amount) from payments")
    hidden = VerifiedQuery(
        "k", "How many parts?", "m", 1, "select count(complaint_part_key) from complaint_parts"
    )
    made = make(question(), queries={"n": mine, "p": other, "k": hidden})
    made.ask(MANAGER, WORDS)
    assert isinstance(made.model, Script)
    system = made.model.system()
    assert "Tuesday 2026-12-22" in system and "NHTSA's recall number" in system
    assert "injuries" not in system
    assert mine.sql in system and other.sql not in system and hidden.sql not in system


def test_the_desk_runs_on_claude_alone() -> None:
    with pytest.raises(ModelNotConfigured):
        desk.model_from_config({})
    with pytest.raises(ModelNotConfigured):
        desk.model_from_config({"LEDGER_LAB_AGENT_MODEL": "claude-haiku-5-5"})
    named = {
        "LEDGER_LAB_AGENT_MODEL": "claude-haiku-5-5",
        "LEDGER_LAB_ANTHROPIC_KEY": "example\r\n",
    }
    client = cast(Any, desk.model_from_config(named)).client
    assert client.api_key == "example"  # pragma: allowlist secret


def purged(made: Desk) -> list[bool]:
    """Whether the session is gone after a purge of what is older than an hour, then of all."""
    now = datetime.now(UTC)
    return [
        asyncio.run(desk.purge(made.database, before)) == 1
        for before in (now - timedelta(hours=1), now + timedelta(hours=1))
    ]


def test_an_old_session_is_purged(make: Callable[..., Desk]) -> None:
    made = make(question())
    handed = made.ask(MANAGER, WORDS)
    assert purged(made) == [False, True]
    with pytest.raises(ForeignSession):
        make().ask(MANAGER, "The 2024 one.", handed.session)


@pytest.mark.stack
def test_the_stacks_database_keeps_a_stopped_request(
    make: Callable[..., Desk], monkeypatch: pytest.MonkeyPatch
) -> None:
    with stack_database(monkeypatch, "agent_sessions"):
        stopped: Handed = make(question(), database=desk.DATABASE).ask(MANAGER, WORDS)
        made = make(plan(), database=desk.DATABASE)
        assert made.ask(MANAGER, "The 2024 one.", stopped.session).proposal is not None
        assert purged(made) == [False, True]


@pytest.mark.parametrize("ending", ["question", "text", "plan", "cap", "failure"])
def test_a_later_message_adds_to_what_the_model_was_shown(
    make: Callable[..., Desk], audit: Audit, ending: str
) -> None:
    count = sql("select count(*) from vehicle_recalls")
    steps = {
        "question": [question()],
        "text": ["Which E300?"],
        "plan": [plan()],
        "cap": [count] * load_limits().model_calls_per_turn,
        "failure": [count, ""],
    }[ending]
    first = make(*steps)
    with pytest.raises(ModelUnavailable) if ending == "failure" else nullcontext():
        first.ask(MANAGER, WORDS)
    later = make(plan())
    later.ask(MANAGER, "Tell them noon.", records(audit)[0]["asker"]["session"])
    assert isinstance(first.model, Script) and isinstance(later.model, Script)
    before, now = first.model._shown[-1].contents, later.model._shown[0].contents
    assert before[0].parts and before[0].parts[0].text == WORDS
    assert now[: len(before)] == before
    assert "Tell them noon." in str(now[-1])


def test_thinking_is_counted_and_a_failed_turn_too(make: Callable[..., Desk]) -> None:
    used = Usage(prompt_token_count=10, candidates_token_count=2, thoughts_token_count=30)
    failing = make(sql("select count(*) from vehicle_recalls"), "", usage=used)
    with pytest.raises(ModelUnavailable):
        failing.ask(MANAGER, WORDS)
    assert failing.usage == [20, 64]


def test_a_model_that_says_nothing_fails_the_turn(make: Callable[..., Desk], audit: Audit) -> None:
    with pytest.raises(ModelUnavailable):
        make("").ask(MANAGER, WORDS)
    assert records(audit)[-1]["outcome"] == "failed"


def test_a_stray_last_quote_is_dropped_and_a_plan_without_its_actions_goes_back(
    make: Callable[..., Desk],
) -> None:
    lost: Step = ("finish_task", {"answer": "Done.</answer><parameter name=actions>[]"})
    made = make(sql('select count(*) as n from vehicle_recalls"'), lost, plan())
    assert made.ask(MANAGER, WORDS).outcome == "answered"
    first, second = answers(made)
    assert "(1 rows)" in first and "actions as its own list" in second
