"""The native mode (`agent/native.py`): fenced to the free window, on the persona's own token, shown
only the persona's tables, each job capped; and one golden question answered live as a persona,
off the cloud proxy, on the owner's machine (`make bigquery-native`)."""

import json
import math
import subprocess
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from itertools import takewhile
from typing import Any, cast

import httpx
import pytest
import yaml
from gcp_project import lab_project_or_none
from jsonschema import Draft202012Validator

from access.bigquery import AGENT_VARIABLE, MAX_BYTES_BILLED, PersonaQueryError
from access.identities import UnknownPersonaError
from access.review import load_catalogues as load_catalogues_for_review
from agent import native
from agent.ask import Answer, Audit, NativeMode, NoPersonaError, ask, load_context
from agent.audit import FileLog, read_log
from agent.bigquery import BigQueryConnection, WrongIdentity, load_catalogues, relations
from agent.limits import load_limits
from agent.model import Citation, model_from_config
from agent.native import (
    ENDPOINT,
    FINAL,
    LAST_FREE_DAY,
    NativeAgentError,
    NativeAnswer,
    OutsideFreeWindow,
    ask_native,
    free_window_open,
    read_messages,
    system_instruction,
)
from agent.sessions import Conversation, ForeignSession
from tests.conftest import REPO, trusted_failure

PROJECT = "the-lab"
AGENT_ID = "the-agent"
CHICAGO = "accountant-chicago"
QUESTION = (
    "In total, whatever their payment date, what share of the City of Chicago's served "
    "payment rows repeat another served row?"
)
IN_WINDOW = date(2026, 12, 1)
# Every aggregate view of the catalogue, by name, and the datasets they sit in.
AGGREGATE_VIEWS = frozenset(
    t["name"] for p in load_catalogues().aggregates["products"].values() for t in p["tables"]
)
GOLDEN_CASE = "duplicate-rows-as-the-payables-clerk"

# A view the call hands the asking persona, and the SQL the scripted chat reports reading it.
MASKED = (PROJECT, "payment_review", "payments_masked")
RATE_SQL = "SELECT 0.25 AS rate FROM `the-lab.payment_review.payments_masked`"
ANSWER = [
    {"systemMessage": {"text": {"parts": ["Working on it"], "textType": "PROGRESS"}}},
    {"systemMessage": {"data": {"generatedSql": RATE_SQL}}},
    {
        "systemMessage": {
            "data": {
                "result": {
                    "schema": {"fields": [{"name": "rate", "type": "FLOAT"}]},
                    "data": [{"rate": 0.25}],
                }
            }
        }
    },
    {"systemMessage": {"text": {"parts": ["A quarter repeat."], "textType": "FINAL_RESPONSE"}}},
]


def referenced(
    *tables: tuple[str, str, str],
    views: Sequence[tuple[str, str, str]] = (),
    routines: Sequence[tuple[str, str, str]] = (),
    graphs: Sequence[tuple[str, str, str]] = (),
    statement: str | None = "SELECT",
    user: str | None = None,
) -> dict[str, Any]:
    """A dry run's answer (`jobs.insert` with `dryRun`) reporting `tables`, `views`, `routines`
    and property `graphs` as BigQuery's job statistics name them, and `statement` as its type
    (none when None)."""

    def listed(found: Sequence[tuple[str, str, str]], key: str) -> list[dict[str, str]]:
        return [{"projectId": p, "datasetId": d, key: t} for p, d, t in found]

    query: dict[str, Any] = {
        "referencedTables": listed(tables, "tableId"),
        "referencedLogicalViews": listed(views, "tableId"),
        "referencedRoutines": listed(routines, "routineId"),
        "referencedPropertyGraphs": listed(graphs, "propertyGraphId"),
    }
    if statement is not None:
        query["statementType"] = statement
    answer: dict[str, Any] = {"statistics": {"query": query}, "configuration": {"dryRun": True}}
    if user is not None:
        answer["user_email"] = user
    return answer


# A dry run's answer: the JSON BigQuery answers with status 200, a response, or an exception.
DryAnswer = dict[str, Any] | httpx.Response | Exception


class Fake:
    """A fake chat endpoint and a fake BigQuery at httpx's transport, and a fake gcloud mint: a
    token names the account it was minted for, and `SELECT SESSION_USER()` answers that account
    (or `identity` when set); a dry run answers what `dry` gives for its SQL (by default the handed
    view `MASKED` alone); the chat requests, the identity checks and the dry runs are kept apart,
    and `order` keeps which came when."""

    def __init__(
        self,
        status: int = 200,
        answer: Any = None,
        identity: str | None = None,
        down: bool = False,
        dry: Callable[[str], DryAnswer] | None = None,
    ) -> None:
        self.status = status
        self.answer = ANSWER if answer is None else answer
        self.identity = identity
        self.down = down
        self.dry = dry if dry is not None else (lambda sql: referenced(MASKED))
        self.requests: list[httpx.Request] = []
        self.checks: list[httpx.Request] = []
        self.dry_runs: list[httpx.Request] = []
        self.order: list[str] = []
        self.mints: list[list[str]] = []
        self.client = httpx.Client(transport=httpx.MockTransport(self.handle))

    def mint(self, command: Sequence[str]) -> subprocess.CompletedProcess[str]:
        accounts = command[3].split("=", 1)[1].split(",")
        self.mints.append(accounts)
        return subprocess.CompletedProcess(list(command), 0, f"token-for:{accounts[-1]}", "")

    def handle(self, request: httpx.Request) -> httpx.Response:
        if request.url.host == "bigquery.googleapis.com" and request.url.path.endswith("/jobs"):
            self.dry_runs.append(request)
            self.order.append("dry run")
            given = self.dry(json.loads(request.content)["configuration"]["query"]["query"])
            if isinstance(given, Exception):
                raise given
            return given if isinstance(given, httpx.Response) else httpx.Response(200, json=given)
        if request.url.host == "bigquery.googleapis.com":
            self.checks.append(request)
            self.order.append("identity")
            token = request.headers["authorization"].removeprefix("Bearer token-for:")
            who = self.identity if self.identity is not None else token
            return httpx.Response(
                200,
                json={
                    "jobComplete": True,
                    "jobReference": {"projectId": PROJECT, "location": "US", "jobId": "j1"},
                    "rows": [{"f": [{"v": who}]}],
                    "totalBytesBilled": "0",
                    "schema": {"fields": [{"name": "f0_", "type": "STRING"}]},
                },
            )
        self.requests.append(request)
        self.order.append("chat")
        if self.down:
            raise httpx.ConnectError("refused Bearer token-for:x", request=request)
        return httpx.Response(self.status, json=self.answer)

    def ask(self, persona: str = CHICAGO, day: date = IN_WINDOW, **rest: Any) -> Any:
        return ask_native(
            persona,
            QUESTION,
            project=PROJECT,
            client=self.client,
            today=day,
            env={AGENT_VARIABLE: AGENT_ID},
            run=self.mint,
            **rest,
        )

    @property
    def body(self) -> dict[str, Any]:
        (request,) = self.requests
        return json.loads(request.content)


@pytest.fixture
def fake() -> Iterator[Fake]:
    made = Fake()
    yield made
    made.client.close()


def test_the_last_free_day_is_a_day_short_of_the_pricing_pages_date() -> None:
    assert date(2026, 12, 30) == LAST_FREE_DAY
    assert free_window_open(LAST_FREE_DAY)
    assert not free_window_open(LAST_FREE_DAY + timedelta(days=1))


@pytest.mark.parametrize("day", [date(2026, 12, 31), date(2027, 1, 1), date(2030, 6, 1)])
def test_past_the_free_window_nothing_is_minted_or_sent(fake: Fake, day: date) -> None:
    with pytest.raises(OutsideFreeWindow):
        fake.ask(day=day)
    assert fake.mints == [] and fake.requests == [] and fake.dry_runs == []


def test_the_call_carries_the_personas_own_token_minted_through_the_agent(fake: Fake) -> None:
    fake.ask()
    assert fake.mints == [
        [
            f"{AGENT_ID}@{PROJECT}.iam.gserviceaccount.com",
            f"{CHICAGO}@{PROJECT}.iam.gserviceaccount.com",
        ]
    ]
    (request,) = fake.requests
    assert (
        request.headers["authorization"]
        == f"Bearer token-for:{CHICAGO}@{PROJECT}.iam.gserviceaccount.com"
    )
    assert str(request.url) == ENDPOINT.format(project=PROJECT)


def test_each_call_mints_its_own_token(fake: Fake) -> None:
    fake.ask()
    fake.ask()
    assert len(fake.mints) == 2


def test_a_persona_the_catalogue_lacks_is_refused_before_the_mint(fake: Fake) -> None:
    with pytest.raises(UnknownPersonaError):
        fake.ask(persona="nobody-here")
    assert fake.mints == [] and fake.requests == []


def test_a_failed_mint_sends_nothing() -> None:
    fake = Fake()

    def failing(command: Sequence[str]) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(list(command), 1, "", "denied")

    with pytest.raises(PersonaQueryError):
        ask_native(
            CHICAGO, QUESTION, project=PROJECT, client=fake.client, today=IN_WINDOW, run=failing
        )
    assert fake.requests == [] and fake.checks == [] and fake.dry_runs == []


def test_the_agent_is_shown_only_the_personas_tables(fake: Fake) -> None:
    fake.ask(aggregate_tables=AGGREGATE_VIEWS)
    shown = fake.body["inlineContext"]["datasourceReferences"]["bq"]["tableReferences"]
    places = relations(CHICAGO, load_catalogues())
    want = {(d, t) for found in places.values() for d, t in found}
    assert {(r["datasetId"], r["tableId"]) for r in shown} == want
    assert want and {r["projectId"] for r in shown} == {PROJECT}
    assert len(shown) == len(want)


def aggregate_views_shown(fake: Fake) -> set[str]:
    shown = fake.body["inlineContext"]["datasourceReferences"]["bq"]["tableReferences"]
    return {r["tableId"] for r in shown if r["datasetId"].endswith("_aggregates")}


def test_the_agent_is_shown_only_the_aggregate_views_it_is_handed(fake: Fake) -> None:
    fake.ask()
    assert aggregate_views_shown(fake) == set()
    assert fake.body["inlineContext"]["datasourceReferences"]["bq"]["tableReferences"]
    one = Fake()
    one.ask(aggregate_tables=frozenset({"Group_Totals"}))
    assert aggregate_views_shown(one) == {"group_totals"}


@pytest.mark.parametrize(
    ("reader", "first"),
    [(CHICAGO, "group_totals"), ("metric-owner", "payments_by_period")],
)
def test_a_native_turn_hands_a_persona_with_two_aggregate_tables_one_of_them(
    audit: Audit, reader: str, first: str
) -> None:
    """Through `ask`, the chat of a persona with two or more aggregate views is shown one: the
    first in the catalogue's order while the persona has read none, then the same one again."""
    places = relations(reader, load_catalogues())
    assert len({n for n, found in places.items() if found[0][0].endswith("_aggregates")}) >= 2
    for _ in range(2):
        fake = Fake()
        ask(reader, QUESTION, as_persona=unconnected, audit=audit, native=native_mode(fake))
        assert aggregate_views_shown(fake) == {first}
    assert [r["aggregate_tables"] for r in records(audit)] == [[first], [first]]


def test_every_call_caps_each_job_within_the_turn_and_the_persona_cap(fake: Fake) -> None:
    fake.ask()
    cap = fake.body["inlineContext"]["options"]["datasource"]["bigQueryMaxBilledBytes"]
    assert cap == str(min(load_limits().bytes_billed_per_turn, MAX_BYTES_BILLED))
    assert 0 < int(cap) <= MAX_BYTES_BILLED


def test_the_question_and_the_glossary_go_in_and_nothing_is_kept_on_the_service(
    fake: Fake,
) -> None:
    fake.ask()
    body = fake.body
    assert body["messages"] == [{"userMessage": {"text": QUESTION}}]
    instruction = body["inlineContext"]["systemInstruction"]
    assert instruction == system_instruction()
    assert "Days to pay" in instruction
    # The metric definitions go in too, the golden question's among them.
    context = json.loads((REPO / "semantics" / "context.json").read_text())
    assert all(f"`{name}`" in instruction for name in context["metrics"])
    assert "chicago_repeat_rows" in instruction
    # A ratio's unit and precision are stated, so a share comes back as the verified fraction.
    assert "A ratio metric is a fraction, never a percent (0.25 means 25%)" in instruction
    # No bound: a ratio such as spend against award can pass 1.
    assert "between 0 and 1" not in instruction
    assert "Give every figure as the query returns it, unrounded." in instruction
    assert instruction.index("never a percent") < instruction.index("Metrics:")
    # Stateless: no conversation, no data agent.
    assert set(body) == {"messages", "inlineContext"}


def test_the_answer_reads_the_final_text_the_sql_and_the_rows(fake: Fake) -> None:
    answer = fake.ask()
    assert answer.text == "A quarter repeat."
    assert answer.sql == (RATE_SQL,)
    assert (answer.columns, answer.rows) == (("rate",), ((0.25,),))
    assert answer.errors == ()


def test_an_error_message_is_kept_and_no_final_text_is_invented() -> None:
    answer = read_messages(CHICAGO, QUESTION, [{"systemMessage": {"error": {"text": "denied"}}}])
    assert (answer.text, answer.errors, answer.rows) == ("", ("denied",), ())


@pytest.mark.parametrize("status", [400, 403, 429, 500])
def test_a_refused_call_raises_with_its_status_and_no_token(status: int) -> None:
    fake = Fake(status=status, answer={"error": {"message": "no"}})
    with pytest.raises(NativeAgentError, match=str(status)) as raised:
        fake.ask()
    assert "token-for" not in str(raised.value)
    assert CHICAGO not in str(raised.value) and PROJECT not in str(raised.value)


def test_an_unreachable_service_raises_without_its_cause() -> None:
    fake = Fake(down=True)
    with pytest.raises(NativeAgentError) as raised:
        fake.ask()
    assert raised.value.__cause__ is None and raised.value.__suppress_context__
    assert "token-for" not in str(raised.value)


def test_the_identity_bigquery_runs_the_token_as_is_checked_before_the_chat(fake: Fake) -> None:
    fake.ask()
    (check,) = fake.checks
    assert json.loads(check.content)["query"] == "SELECT SESSION_USER()"
    assert check.headers["authorization"] == fake.requests[0].headers["authorization"]


def test_a_token_bigquery_runs_as_another_identity_sends_no_chat() -> None:
    """Behind a proxy that swaps the token, the chat would answer from another identity's view."""
    fake = Fake(identity=f"the-agent@{PROJECT}.iam.gserviceaccount.com")
    with pytest.raises(WrongIdentity):
        fake.ask()
    assert len(fake.checks) == 1 and fake.requests == [] and fake.dry_runs == []


class FrozenClock(datetime):
    """`datetime.now` at 2026-12-31T01:00Z, on a machine whose local time is five hours behind
    UTC: in UTC past the last free day, in local time still the day before."""

    @classmethod
    def now(cls, tz: Any = None) -> "FrozenClock":
        moment = cls(2026, 12, 31, 1, 0, tzinfo=UTC)
        if tz is None:  # naive local time
            return (moment - timedelta(hours=5)).replace(tzinfo=None)  # type: ignore[return-value]
        return moment.astimezone(tz)  # type: ignore[return-value]


def test_the_default_clock_is_utcs_and_stops_past_the_window(
    fake: Fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(native, "datetime", FrozenClock)
    assert native.utc_today() == date(2026, 12, 31)
    with pytest.raises(OutsideFreeWindow):
        ask_native(CHICAGO, QUESTION, project=PROJECT, client=fake.client, env={}, run=fake.mint)
    assert fake.mints == [] and fake.requests == [] and fake.dry_runs == []


def test_a_cap_not_above_zero_is_refused_before_the_mint(fake: Fake) -> None:
    with pytest.raises(NativeAgentError, match="above zero"):
        fake.ask(limits=replace(load_limits(), bytes_billed_per_turn=0))
    assert fake.mints == [] and fake.requests == [] and fake.dry_runs == []


@pytest.mark.parametrize("tableless", ["agent-operator", "proposer"])
def test_a_persona_that_reads_no_table_is_not_asked(fake: Fake, tableless: str) -> None:
    assert relations(tableless, load_catalogues()) == {}
    with pytest.raises(NativeAgentError, match="reads no table"):
        fake.ask(persona=tableless)
    assert fake.mints == [] and fake.requests == []


@pytest.mark.parametrize(
    "system",
    [
        {"text": {"parts": None, "textType": "FINAL_RESPONSE"}},
        {"data": {"result": {"schema": None, "data": [{"a": 1}]}}},
        {"data": {"result": {"schema": {"fields": None}, "data": None}}},
    ],
    ids=["parts", "schema", "fields and data"],
)
def test_an_explicit_null_reads_as_absent(system: dict[str, Any]) -> None:
    answer = read_messages(CHICAGO, QUESTION, [{"systemMessage": system}])
    assert (answer.text, answer.rows) == ("", ())


def native_mode(fake: Fake) -> NativeMode:
    def answer(
        persona: str, question: str, labels: Mapping[str, str], handed: frozenset[str]
    ) -> NativeAnswer:
        return ask_native(
            persona,
            question,
            project=PROJECT,
            client=fake.client,
            today=IN_WINDOW,
            env={},
            run=fake.mint,
            labels=labels,
            aggregate_tables=handed,
        )

    return answer


def records(audit: Audit) -> list[dict[str, Any]]:
    log = audit.log
    assert isinstance(log, FileLog)
    return read_log(log.path.read_bytes())


def unconnected(persona: str) -> Any:
    raise AssertionError("the native mode opens no own-agent connection")


def test_ask_in_native_mode_answers_and_records_the_native_agents_turn(
    fake: Fake, audit: Audit
) -> None:
    answer = ask(CHICAGO, QUESTION, as_persona=unconnected, audit=audit, native=native_mode(fake))
    assert answer.text == "A quarter repeat." and answer.citations == ()
    assert answer.native is not None and answer.native.rows == ((0.25,),)
    (record,) = records(audit)
    assert (record["agent"], record["outcome"]) == ("native-agent", "answered")
    assert record["runs"] == [] and record["metrics"] == [] and "generated" in record
    labels = json.loads(fake.checks[0].content)["labels"]
    assert labels == {
        "agent": "native-agent",
        "conversation": record["asker"]["session"],
        "turn": "1",
    }


def test_ask_in_native_mode_keeps_its_identity_check_and_records_a_failure(
    fake: Fake, audit: Audit
) -> None:
    with pytest.raises(NoPersonaError):
        ask("nobody-here", QUESTION, as_persona=unconnected, audit=audit, native=native_mode(fake))
    assert fake.mints == []
    down = Fake(down=True)
    with pytest.raises(NativeAgentError):
        ask(CHICAGO, QUESTION, as_persona=unconnected, audit=audit, native=native_mode(down))
    outcomes = [(r["agent"], r["outcome"], r.get("reason")) for r in records(audit)]
    assert outcomes[-1] == ("native-agent", "failed", "connection-error")
    # A failed turn may have read the aggregate table it was handed, so it counts that one.
    assert records(audit)[-1]["aggregate_tables"] == ["group_totals"]


# The live golden question, which `make bigquery-native` runs on the owner's machine.
@pytest.mark.bigquery_persona
def test_one_golden_question_is_answered_as_the_persona_with_the_verified_querys_rows(
    audit: Audit, request: pytest.FixtureRequest
) -> None:
    """The native agent, asked a golden question as its persona on the persona's own token,
    answers with the rows the question's verified query returns on BigQuery as that persona
    (the own agent's BigQuery mode): the golden set's frozen rows are the committed sample's,
    not the warehouse's, so the verified query on the warehouse is the yardstick."""
    project = lab_project_or_none()
    if project is None:
        pytest.skip("LEDGER_LAB_GCP_PROJECT is unset: the lab has no BigQuery to act in")
    if not free_window_open(datetime.now(UTC).date()):
        pytest.skip("past the native agent's free window")
    golden = yaml.safe_load((REPO / "agent" / "evals" / "golden.yaml").read_text())
    case = next(c for c in golden["cases"] if c["id"] == GOLDEN_CASE)
    maker: Callable[[str], BigQueryConnection] = request.getfixturevalue("agent_on_bigquery")
    own = ask(
        case["persona"],
        case["question"],
        as_persona=maker,
        audit=audit,
        model=model_from_config({}, load_context()),
    )
    if not own.citations:
        pytest.fail("the verified query ran no query as the persona")
    with httpx.Client() as client:

        def mode(
            persona: str, question: str, labels: Mapping[str, str], handed: frozenset[str]
        ) -> NativeAnswer:
            return ask_native(
                persona,
                question,
                project=project,
                client=client,
                labels=labels,
                aggregate_tables=handed,
            )

        asked = ask(case["persona"], case["question"], as_persona=maker, audit=audit, native=mode)
    answer = asked.native
    if answer is None or not answer.sql:
        pytest.fail("the native agent ran no query")
    if not figures_found(answer.rows, own.citations[0].rows):
        pytest.fail(f"the native agent's rows are not the verified query's: {shapes(answer, own)}")


def shapes(answer: NativeAnswer, own: Any) -> str:
    """The two answers' shapes, and no value: the verified query's column names, the native
    agent's column count and whether its names (aliases the model writes, so never printed) are
    the same, the row counts, how many queries the agent generated, how many error messages it
    sent and whether its last query settled."""
    cited = own.citations[0]
    names = "same names" if tuple(answer.columns) == tuple(cited.columns) else "other names"
    return (
        f"native {len(answer.columns)} columns ({names}), {len(answer.rows)} rows, "
        f"{len(answer.sql)} queries, {len(answer.errors)} errors, settled {answer.settled}; "
        f"verified columns {list(cited.columns)}, {len(cited.rows)} rows; "
        f"cells {cell_differences(answer.rows, cited.rows)}; "
        f"nearest native column to each verified one: {nearest_columns(answer.rows, cited.rows)}"
    )


def nearest_columns(got: Sequence[Sequence[Any]], want: Sequence[Sequence[Any]]) -> str:
    """For each verified column, the native column whose first cell differs least from it, by
    `cell_difference`'s kinds (its position, never its name or value); `none` with no rows."""
    if not got or not want:
        return "none"

    def score(kind: str) -> int:
        if kind == "equal":
            return 100
        digits = [int(w) for w in kind.replace(",", " ").split() if w.isdigit()]
        return digits[0] if digits else -1

    found = []
    for j, w in enumerate(want[0]):
        kinds = [
            (score(cell_difference(g, w)), i, cell_difference(g, w)) for i, g in enumerate(got[0])
        ]
        best = max(kinds) if kinds else None
        found.append(f"{j}->{best[1]} ({best[2]})" if best else f"{j}->none")
    return ", ".join(found)


def cell_differences(got: Sequence[Sequence[Any]], want: Sequence[Sequence[Any]]) -> str:
    """How each cell the two answers share differs, in row order, by kind and never by value:
    `equal`, `x100` or `/100` (a percent against a fraction, with `, <n> digits` when it is also
    rounded), `<n> digits` (the two agree to n significant digits, as a rounded answer would),
    `null` (one side has none), `non-finite` (an infinity or NaN), `text` (not both numbers, and
    unequal) or `sign` (opposite signs); `none` when they share no cell."""
    kinds: list[str] = []
    for g_row, w_row in zip(got, want, strict=False):
        for g, w in zip(g_row, w_row, strict=False):
            kinds.append(cell_difference(g, w))
    return ", ".join(kinds) if kinds else "none"


def cell_difference(got: Any, want: Any) -> str:
    if got is None or want is None:
        return "equal" if got is None and want is None else "null"
    try:
        g, w = float(got), float(want)
    except (TypeError, ValueError, OverflowError):
        return "equal" if got == want else "text"
    if not (math.isfinite(g) and math.isfinite(w)):
        return "equal" if g == w else "non-finite"
    if abs(g - w) <= 1e-9:
        return "equal"
    if g * w < 0:
        return "sign"
    direct = agreement(g, w)
    for kind, factor in (("x100", 100.0), ("/100", 0.01)):
        scaled = agreement(g, w * factor)
        if scaled >= 2 and scaled > direct:
            return kind if scaled >= 9 else f"{kind}, {scaled} digits"
    return f"{direct} digits"


def agreement(g: float, w: float) -> int:
    """How many significant digits two finite numbers agree to, from 0 to 15."""
    scale = max(abs(g), abs(w))
    if not scale or g == w:
        return 15
    return min(max(math.floor(1e-9 - math.log10(abs(g - w) / scale)), 0), 15)


def columns_of(rows: Sequence[Sequence[Any]]) -> list[list[list[Any]]]:
    """Each column of `rows` as rows of one cell, so `same_figures` compares a column at a time."""
    width = len(rows[0]) if rows else 0
    return [[[row[i]] for row in rows] for i in range(width)]


def found_columns(got: Sequence[Sequence[Any]], want: Sequence[Sequence[Any]]) -> list[int] | None:
    """For each column of `want`, the index of a distinct column of `got` with the same figures
    row by row, or None when the row counts differ or a column has no match. The native agent
    may show its working beside the figure asked for (the counts beside a rate), and names its
    columns itself, so a column is matched by its figures, never by its name."""
    if len(got) != len(want) or any(len(r) != len(got[0]) for r in got):
        return None
    mine, theirs = columns_of(got), columns_of(want)
    taken: list[int] = []
    for column in theirs:
        match = next(
            (i for i, c in enumerate(mine) if i not in taken and same_figures(c, column)), None
        )
        if match is None:
            return None
        taken.append(match)
    return taken


def figures_found(got: Sequence[Sequence[Any]], want: Sequence[Sequence[Any]]) -> bool:
    """The verified query's figures, each in a column of the native answer, row by row."""
    return bool(want) and found_columns(got, want) is not None


def same_figures(got: Sequence[Sequence[Any]], want: Sequence[Sequence[Any]]) -> bool:
    """Equal shapes and, cell by cell, equal finite numbers to 1e-9, the same infinity, or equal
    text; a NaN equals nothing. The native agent's rows come back as JSON, so a number may arrive
    as text."""
    if [len(r) for r in got] != [len(r) for r in want]:
        return False
    for g, w in zip((c for r in got for c in r), (c for r in want for c in r), strict=True):
        try:
            gf, wf = float(g), float(w)
        except (TypeError, ValueError, OverflowError):
            if g != w:
                return False
            continue
        if not (math.isfinite(gf) and math.isfinite(wf)):
            if gf != wf:
                return False
        elif abs(gf - wf) > 1e-9:
            return False
    return True


def test_figures_compare_by_number_and_shape() -> None:
    assert same_figures([["0.25"]], [[0.25]])
    assert same_figures([[None]], [[None]])
    assert not same_figures([[0.25]], [[0.26]])
    assert not same_figures([[0.25, 1]], [[0.25]])
    assert not same_figures([], [[0.25]])


def test_the_golden_case_is_in_the_golden_set_and_asks_the_verified_question() -> None:
    golden = yaml.safe_load((REPO / "agent" / "evals" / "golden.yaml").read_text())
    (case,) = [c for c in golden["cases"] if c["id"] == GOLDEN_CASE]
    assert load_context()[case["query"]].question == case["question"]


def test_make_bigquery_native_runs_the_live_golden_question_under_its_marker() -> None:
    """And reads the month's cost before and after it, stopping on a failed read."""
    lines = (REPO / "Makefile").read_text().splitlines()
    start = lines.index("bigquery-native: sync")
    recipe = " ".join(takewhile(lambda line: line.startswith("\t"), lines[start + 1 :]))
    cost = "uv run --no-sync python -E platform/cost_check.py || exit 1"
    test = "uv run pytest -m bigquery_persona"
    assert recipe.count(cost) == 2
    assert recipe.index(cost) < recipe.index(test) < recipe.rindex(cost)
    assert recipe.rstrip().endswith("exit $$status")
    (target,) = [word for word in recipe.split() if word.startswith("tests/")]
    path, name = target.split("::")
    assert (REPO / path).is_file()
    live = test_one_golden_question_is_answered_as_the_persona_with_the_verified_querys_rows
    assert name == live.__name__


def test_only_a_native_agent_record_carries_its_generated_sql(fake: Fake, audit: Audit) -> None:
    ask(CHICAGO, QUESTION, as_persona=unconnected, audit=audit, native=native_mode(fake))
    (record,) = records(audit)
    schema = json.loads((REPO / "agent" / "audit.schema.json").read_text())
    validator = Draft202012Validator(schema)
    assert not list(validator.iter_errors(record))
    own = record | {"agent": "own-agent"}
    assert list(validator.iter_errors(own)), "an own-agent record holds no generated SQL"
    for field in ("generated", "aggregate_tables"):
        alone = {k: v for k, v in own.items() if k != field} | {"outcome": "abstained"}
        assert list(validator.iter_errors(alone)), f"an own-agent record holds no {field}"
    answered = {k: v for k, v in own.items() if k not in {"generated", "aggregate_tables"}}
    assert list(validator.iter_errors(answered)), "an own agent's answer cites a metric and a run"
    abstained = answered | {"outcome": "abstained"}
    assert not list(validator.iter_errors(abstained))


class ForeignStore:
    """A session store that holds the asked session for another persona."""

    def history(self, session: str, persona: str) -> Any:
        raise ForeignSession("no session of that id belongs to the asking persona")

    def add(self, *args: Any) -> None:
        raise AssertionError("nothing is kept for a foreign session")


def test_a_native_turn_in_another_personas_session_is_refused(fake: Fake, audit: Audit) -> None:
    conversation = Conversation(ForeignStore(), "a1b2c3d4")  # type: ignore[arg-type]
    with pytest.raises(ForeignSession):
        ask(
            CHICAGO,
            QUESTION,
            as_persona=unconnected,
            audit=audit,
            native=native_mode(fake),
            conversation=conversation,
        )
    assert fake.mints == [] and fake.requests == []
    (record,) = records(audit)
    assert (record["outcome"], record["reason"]) == ("refused", "foreign-session")


def test_a_native_turn_past_the_days_turns_is_stopped_before_the_chat(
    fake: Fake, audit: Audit
) -> None:
    limits = replace(load_limits(), turns_per_person_per_day=1)
    mode = native_mode(fake)
    ask(CHICAGO, QUESTION, as_persona=unconnected, audit=audit, native=mode, limits=limits)
    second = ask(CHICAGO, QUESTION, as_persona=unconnected, audit=audit, native=mode, limits=limits)
    assert second.native is None and len(fake.requests) == 1
    assert [(r["outcome"], r.get("reason")) for r in records(audit)][-1] == ("stopped", "turn-cap")


CAPPED = {"systemMessage": {"error": {"text": "Query exceeded limit for bytes billed."}}}
CANNOT = {"systemMessage": {"text": {"parts": ["I could not run it."], "textType": FINAL}}}


# A later query, over a table the call hands the persona.
LATER_QUERY = "SELECT big FROM `the-lab.payment_review.payments_masked`"


@pytest.mark.parametrize(
    "messages",
    [
        [ANSWER[1], CAPPED, CANNOT],
        # Rows from an earlier query do not make a later query's error an answer.
        [*ANSWER, {"systemMessage": {"data": {"generatedSql": LATER_QUERY}}}, CAPPED],
        [*ANSWER[1:], CAPPED],
        # A refusal: no query ran.
        [CANNOT],
        # A query that returned no rows.
        [ANSWER[1], {"systemMessage": {"data": {"result": {"schema": {"fields": []}}}}}, CANNOT],
        # A query whose result has columns but no rows, then a reply.
        [
            ANSWER[1],
            {
                "systemMessage": {
                    "data": {
                        "result": {
                            "schema": {"fields": [{"name": "rate", "type": "FLOAT"}]},
                            "data": [],
                        }
                    }
                }
            },
            ANSWER[3],
        ],
        # A last query with no result: an earlier query's rows are not its answer.
        [*ANSWER[:3], {"systemMessage": {"data": {"generatedSql": "SELECT other"}}}, ANSWER[3]],
        # A query and its rows, but no final text.
        ANSWER[:3],
    ],
    ids=[
        "capped",
        "earlier rows then an error",
        "error after the answer",
        "no query",
        "no rows",
        "columns, no rows",
        "last query without a result",
        "no final text",
    ],
)
def test_a_native_turn_is_answered_only_when_its_last_query_returned_rows_and_it_replied(
    audit: Audit, messages: list[dict[str, Any]]
) -> None:
    fake = Fake(answer=messages)
    ask(CHICAGO, QUESTION, as_persona=unconnected, audit=audit, native=native_mode(fake))
    (record,) = records(audit)
    assert record["outcome"] == "abstained"


LATER_SQL = {"systemMessage": {"data": {"generatedSql": "SELECT 1"}}}
NO_ROWS = {"systemMessage": {"data": {"result": {"schema": {"fields": []}}}}}


@pytest.mark.parametrize(
    "messages",
    [
        [ANSWER[2], ANSWER[3]],
        [ANSWER[2], LATER_SQL, ANSWER[3]],
        [ANSWER[2], NO_ROWS, ANSWER[3]],
        [*ANSWER[:3], ANSWER[2], ANSWER[3]],
    ],
    ids=["no query", "a later query", "a later empty result", "a second result for one query"],
)
def test_rows_no_reported_query_accounts_for_are_withheld(
    audit: Audit, messages: list[dict[str, Any]]
) -> None:
    """A result with no SQL reported since the previous result may come from any table, whatever
    the turn reports after it: for a persona with two aggregate tables the turn is withheld and
    counts every one of them as read."""
    fake = Fake(answer=messages)
    answer = ask(CHICAGO, QUESTION, as_persona=unconnected, audit=audit, native=native_mode(fake))
    (record,) = records(audit)
    assert (record["outcome"], record["reason"]) == ("refused", "policy")
    assert answer.native is None and answer.text.startswith("The native agent's answer is withheld")
    assert len(record["aggregate_tables"]) >= 2


def test_the_answer_carries_the_table_references_its_call_handed(fake: Fake) -> None:
    answer = fake.ask(aggregate_tables=frozenset({"group_totals"}))
    sent = fake.body["inlineContext"]["datasourceReferences"]["bq"]["tableReferences"]
    assert answer.references == tuple((r["projectId"], r["datasetId"], r["tableId"]) for r in sent)


def reads(table: str) -> list[dict[str, Any]]:
    """The chat's answer, its SQL reading `table`."""
    sql = f"SELECT * FROM {table}"  # noqa: S608
    return [ANSWER[0], {"systemMessage": {"data": {"generatedSql": sql}}}, *ANSWER[2:]]


@pytest.mark.parametrize(
    ("table", "shown"),
    [
        (f"`{PROJECT}.payment_review.payments_masked`", True),
        (f"`{PROJECT}.group_totals_aggregates.group_totals`", True),
        (f"`{PROJECT}._0a1b2c3d.anon5f6e`", False),
        (f"`{PROJECT}.payment_review.payments`", False),
        ("`region-us`.INFORMATION_SCHEMA.JOBS_BY_USER", False),
        ("payments_masked", False),
    ],
    ids=[
        "a handed view",
        "the handed aggregate",
        "a cached result",
        "a table not handed",
        "the persona's jobs",
        "a name alone",
    ],
)
def test_an_answer_whose_sql_names_a_table_its_call_did_not_hand_is_withheld(
    audit: Audit, table: str, shown: bool
) -> None:
    """Through `ask` and the chat call, a reply whose SQL reads only the table references the call
    sent is shown, and one whose SQL names any other table is withheld and recorded."""
    fake = Fake(answer=reads(table))
    answer = ask(CHICAGO, QUESTION, as_persona=unconnected, audit=audit, native=native_mode(fake))
    (record,) = records(audit)
    if shown:
        assert answer.native is not None and record["outcome"] == "answered"
    else:
        assert answer.native is None and answer.text.startswith(
            "The native agent's answer is withheld"
        )
        assert (record["outcome"], record["reason"]) == ("refused", "policy")
    assert record["aggregate_tables"] == ["group_totals"]


def test_a_failed_attempt_then_a_good_query_is_answered(audit: Audit) -> None:
    # The first query, over the handed view, is refused at the cap; its dry run passes.
    retried = [{"systemMessage": {"data": {"generatedSql": LATER_QUERY}}}, CAPPED, *ANSWER]
    ask(
        CHICAGO,
        QUESTION,
        as_persona=unconnected,
        audit=audit,
        native=native_mode(Fake(answer=retried)),
    )
    (record,) = records(audit)
    assert record["outcome"] == "answered"


def test_the_chat_grant_reaches_exactly_the_personas_the_mode_shows_a_table() -> None:
    """The personas `platform/gcp/native_agent.tf` grants the chat, as the access review reads
    them, are those whose `relations` the mode asks with: none is granted a chat it cannot use."""
    from access.review import load_config, review

    granted = {
        r.id
        for r in review(load_catalogues_for_review(), load_config())
        if any(c.role == "Asks the native data agent (custom role)" for c in r.cloud)
    }
    catalogues = load_catalogues()
    personas = [p["id"] for p in catalogues.access["personas"]]
    assert granted == {p for p in personas if relations(p, catalogues)}
    assert "agent-operator" not in granted


def test_a_native_turn_refused_or_stopped_before_the_chat_is_recorded_as_the_native_agents(
    fake: Fake, audit: Audit
) -> None:
    mode = native_mode(fake)
    with pytest.raises(NoPersonaError):
        ask("nobody-here", QUESTION, as_persona=unconnected, audit=audit, native=mode)
    conversation = Conversation(ForeignStore(), "a1b2c3d4")  # type: ignore[arg-type]
    with pytest.raises(ForeignSession):
        ask(
            CHICAGO,
            QUESTION,
            as_persona=unconnected,
            audit=audit,
            native=mode,
            conversation=conversation,
        )
    limits = replace(load_limits(), turns_per_person_per_day=0)
    ask(CHICAGO, QUESTION, as_persona=unconnected, audit=audit, native=mode, limits=limits)
    assert [(r["agent"], r.get("reason")) for r in records(audit)] == [
        ("native-agent", "no-identity"),
        ("native-agent", "foreign-session"),
        ("native-agent", "turn-cap"),
    ]
    # The agent was not asked, so none of them counts an aggregate table as read.
    assert [r["aggregate_tables"] for r in records(audit)] == [[], [], []]


def test_the_live_failure_names_shapes_and_no_value() -> None:
    native_answer = read_messages(CHICAGO, QUESTION, ANSWER)
    cited = Citation("q", "m", 1, "select 1", ("rate",), ((0.04054054054054054,),), None)
    own = Answer(CHICAGO, QUESTION, "text", (cited,), ())
    said = shapes(native_answer, own)
    assert "0.25" not in said and "0.0405" not in said
    assert "native 1 columns (same names), 1 rows, 1 queries, 0 errors, settled True" in said
    assert "verified columns ['rate'], 1 rows" in said
    assert said.endswith(
        "cells 0 digits; nearest native column to each verified one: 0->0 (0 digits)"
    )


@pytest.mark.parametrize(
    ("got", "want", "kind"),
    [
        ("0.04054054054054054", 0.04054054054054054, "equal"),
        (4.054054054054054, 0.04054054054054054, "x100"),
        (0.0004054054054054054, 0.04054054054054054, "/100"),
        (0.0405, 0.04054054054054054, "3 digits"),
        (0.0405405, 0.04054054054054054, "6 digits"),
        (0.5, 0.04054054054054054, "0 digits"),
        (-0.04, 0.04054054054054054, "sign"),
        (None, 0.04054054054054054, "null"),
        (None, None, "equal"),
        ("served", "repeat", "text"),
        (4.05, 0.04054054054054054, "x100, 3 digits"),
        (0.000405, 0.04054054054054054, "/100, 3 digits"),
        ("NaN", 0.04054054054054054, "non-finite"),
        (float("inf"), 0.04054054054054054, "non-finite"),
        ("Infinity", "Infinity", "equal"),
        (10**400, 0.04054054054054054, "text"),
    ],
)
def test_a_cell_difference_names_its_kind_and_no_value(got: Any, want: Any, kind: str) -> None:
    said = cell_difference(got, want)
    assert said == kind
    assert "0.04" not in said and "4.05" not in said


def test_a_nan_matches_no_figure_and_an_infinity_only_itself() -> None:
    assert not same_figures([["NaN"]], [[0.04054054054054054]])
    assert not same_figures([[float("nan")]], [[float("nan")]])
    assert not same_figures([[float("inf")]], [[0.04]])
    assert same_figures([["Infinity"]], [[float("inf")]])


def test_the_live_failure_prints_no_column_alias_of_the_agent() -> None:
    planted = "share_for_payee_ZEDDO_QUIMBY"
    messages = [
        {"systemMessage": {"data": {"generatedSql": "SELECT 1"}}},
        {
            "systemMessage": {
                "data": {
                    "result": {
                        "schema": {"fields": [{"name": planted}]},
                        "data": [{planted: 0.5}],
                    }
                }
            }
        },
    ]
    native_answer = read_messages(CHICAGO, QUESTION, messages)
    cited = Citation("q", "m", 1, "select 1", ("rate",), ((0.0405,),), None)
    said = shapes(native_answer, Answer(CHICAGO, QUESTION, "text", (cited,), ()))
    assert "ZEDDO" not in said and "0.5" not in said
    assert "native 1 columns (other names)" in said


def test_cell_differences_follow_the_shared_cells_in_order() -> None:
    assert cell_differences([[0.0405, None]], [[0.04054054054054054, 1]]) == "3 digits, null"
    assert cell_differences([], [[0.25]]) == "none"


def test_a_persona_token_failure_reports_the_native_mode_s_own_error_text() -> None:
    assert trusted_failure(native.NativeAgentError("the native agent's chat call did not complete"))
    assert trusted_failure(native.OutsideFreeWindow("past the free window"))
    assert not trusted_failure(RuntimeError("a message that may name the project"))
    assert not trusted_failure(httpx.ConnectError("cannot reach the endpoint"))


def test_the_verified_figure_is_found_among_the_native_agents_columns() -> None:
    rate = 0.04054054054054054
    # The working beside the rate, in any column order, passes; the rate missing fails.
    assert figures_found([[3, 74, rate, "chicago"]], [[rate]])
    assert figures_found([[rate]], [[rate]])
    assert not figures_found([[3, 74, 0.05, "chicago"]], [[rate]])
    assert not figures_found([[rate], [rate]], [[rate]])
    assert not figures_found([], [[rate]]) and not figures_found([[rate]], [])
    # Two verified columns need two distinct native columns.
    assert not figures_found([[1.0, 9]], [[1.0, 1.0]])
    assert figures_found([[1.0, 9, 1.0]], [[1.0, 1.0]])
    assert nearest_columns([[3, 74, rate]], [[rate]]) == "0->2 (equal)"


# The aggregate views of the group totals, as BigQuery's job statistics name them.
TOTALS = (PROJECT, "group_totals_aggregates", "group_totals")
LEFT_OUT = (PROJECT, "group_totals_aggregates", "group_totals_left_out")
# Tables no persona reads by naming them, which a handed view reads.
SOURCE = (PROJECT, "intermediate", "payments")
CACHED = (PROJECT, "_0a1b2c3d", "anon5f6e")
CHICAGO_ACCOUNT = f"{CHICAGO}@{PROJECT}.iam.gserviceaccount.com"


def says(sql: str) -> list[dict[str, Any]]:
    """The chat's answer, its one query `sql` returning a row."""
    return [ANSWER[0], {"systemMessage": {"data": {"generatedSql": sql}}}, *ANSWER[2:]]


def denied_unless(readable: Sequence[tuple[str, str, str]], answer: DryAnswer) -> Any:
    """A dry run that answers `answer` for the agent's SQL, and for a probe of a table's
    readability (`SELECT COUNT(*) FROM <table>`) passes when the table is `readable` and is
    refused as `accessDenied` otherwise."""

    def dry(sql: str) -> DryAnswer:
        if not sql.startswith("SELECT COUNT(*) FROM `"):
            return answer
        table = tuple(sql.removeprefix("SELECT COUNT(*) FROM ").strip("`").split("`.`"))
        if table in readable:
            return referenced(cast(tuple[str, str, str], table))
        error = {"error": {"errors": [{"reason": "accessDenied"}]}}
        return httpx.Response(403, json=error)

    return dry


def test_each_reported_sql_is_dry_run_as_the_persona_after_the_identity_check_and_the_chat(
    audit: Audit,
) -> None:
    """Each reported SQL is dry-run (`jobs.insert`, `dryRun`) with the persona's token, standard
    SQL, uncached, under the turn's per-job byte cap and with the turn's labels."""
    fake = Fake(answer=[*says(RATE_SQL)[:3], *says(LATER_QUERY)[1:]])
    ask(CHICAGO, QUESTION, as_persona=unconnected, audit=audit, native=native_mode(fake))
    assert fake.order == ["identity", "chat", "dry run", "dry run"]
    token = fake.requests[0].headers["authorization"]
    labels = json.loads(fake.checks[0].content)["labels"]
    cap = str(min(load_limits().bytes_billed_per_turn, MAX_BYTES_BILLED))
    sent = []
    for request in fake.dry_runs:
        assert request.method == "POST"
        assert (
            str(request.url)
            == f"https://bigquery.googleapis.com/bigquery/v2/projects/{PROJECT}/jobs"
        )
        assert request.headers["authorization"] == token
        configuration = json.loads(request.content)["configuration"]
        assert configuration["dryRun"] is True and configuration["labels"] == labels
        query = configuration["query"]
        assert (query["useLegacySql"], query["useQueryCache"]) == (False, False)
        assert query["maximumBytesBilled"] == cap
        sent.append(query["query"])
    assert sent == [RATE_SQL, LATER_QUERY]
    (record,) = records(audit)
    assert record["outcome"] == "answered"


# The forms where sqlglot reads a backticked path after a comma join or a CROSS JOIN as an array
# of the alias's column, when the alias equals the path's first part; BigQuery reads a backticked
# path as a table.
ALIASED = {
    "a dataset alias": "SELECT * FROM `the-lab.group_totals_aggregates.group_totals`"
    " AS group_totals_aggregates, `group_totals_aggregates.group_totals_left_out`",
    "a project alias": "SELECT * FROM `the-lab.group_totals_aggregates.group_totals`"
    " AS `the-lab`, `the-lab.group_totals_aggregates.group_totals_left_out`",
    "a cross join": "SELECT * FROM `the-lab.group_totals_aggregates.group_totals`"
    " AS group_totals_aggregates CROSS JOIN `group_totals_aggregates.group_totals_left_out`",
}


@pytest.mark.parametrize("kind", sorted(ALIASED))
def test_a_table_bigquery_resolves_that_sqlglot_misreads_withholds_the_answer(
    audit: Audit, kind: str
) -> None:
    """sqlglot reads these as the handed table alone; the dry run reports the left-out counts, so
    the answer is withheld and the turn counts them as read."""
    from agent.aggregates import tables_outside

    sql = ALIASED[kind]
    assert tables_outside(sql, (TOTALS,)) == frozenset()
    fake = Fake(answer=says(sql), dry=lambda _: referenced(TOTALS, LEFT_OUT))
    answer = ask(CHICAGO, QUESTION, as_persona=unconnected, audit=audit, native=native_mode(fake))
    assert answer.native is None and answer.text.startswith("The native agent's answer is withheld")
    (record,) = records(audit)
    assert (record["outcome"], record["reason"]) == ("refused", "policy")
    assert record["aggregate_tables"] == ["group_totals", "group_totals_left_out"]


# Metadata a backticked path behind an alias of its first part reads, which sqlglot reads as an
# array of the alias's column and BigQuery's statistics are not documented to list.
MASKED_AS = "SELECT * FROM `the-lab.payment_review.payments_masked` AS "
UNLISTED_METADATA = {
    "information_schema": MASKED_AS + "`region-us`, `region-us.INFORMATION_SCHEMA.JOBS_BY_USER`",
    "information_schema spelled by an escape": MASKED_AS
    + "`region-us`, `region-us.\\x49NFORMATION_SCHEMA.JOBS_BY_USER`",
    "a dataset's __tables__": MASKED_AS + "payment_review, `payment_review.__TABLES__`",
}


@pytest.mark.parametrize("kind", sorted(UNLISTED_METADATA))
def test_sql_that_may_name_metadata_the_dry_run_need_not_list_is_withheld(
    audit: Audit, kind: str
) -> None:
    """sqlglot reads these as the handed view alone, and a dry run reporting the view alone would
    show them, so they are withheld with no dry run made."""
    from agent.aggregates import tables_outside

    sql = UNLISTED_METADATA[kind]
    assert tables_outside(sql, (MASKED,)) == frozenset()
    fake = Fake(answer=says(sql))
    answer = ask(CHICAGO, QUESTION, as_persona=unconnected, audit=audit, native=native_mode(fake))
    assert fake.dry_runs == []
    assert answer.native is None and "outside the tables it was handed" in answer.text
    (record,) = records(audit)
    assert (record["outcome"], record["reason"]) == ("refused", "policy")


def queried(**statistics: Any) -> dict[str, Any]:
    """A dry run's answer for a query whose statistics hold `statistics` beside its type."""
    return {"statistics": {"query": {"statementType": "SELECT", **statistics}}}


WITHHELD_BY_DRY_RUN: dict[str, Callable[[str], DryAnswer]] = {
    "a table outside the references": lambda _: referenced(MASKED, CACHED),
    "a view outside the references": lambda _: referenced(
        MASKED, views=[(PROJECT, "payment_review", "payments")]
    ),
    "a table the persona reads by naming it": denied_unless([SOURCE], referenced(MASKED, SOURCE)),
    "a table whose readability is not decided": lambda sql: (
        httpx.Response(404, json={"error": {"errors": [{"reason": "notFound"}]}})
        if sql.startswith("SELECT COUNT(*)")
        else referenced(MASKED, SOURCE)
    ),
    "a routine": lambda _: referenced(MASKED, routines=[(PROJECT, "payment_review", "f")]),
    "a script": lambda _: referenced(MASKED, statement="SCRIPT"),
    "a statement that creates a table": lambda _: referenced(
        MASKED, statement="CREATE_TABLE_AS_SELECT"
    ),
    "no statement type": lambda _: referenced(MASKED, statement=None),
    "a property graph": lambda _: referenced(MASKED, graphs=[(PROJECT, "payment_review", "g")]),
    "another user": lambda _: referenced(
        MASKED, user=f"the-agent@{PROJECT}.iam.gserviceaccount.com"
    ),
    "no table, for sql with rows": lambda _: referenced(),
    "a failed dry run": lambda _: httpx.Response(
        400, json={"error": {"errors": [{"reason": "invalidQuery"}]}}
    ),
    "a refused dry run": lambda _: httpx.Response(
        403, json={"error": {"errors": [{"reason": "accessDenied"}]}}
    ),
    "an unreachable dry run": lambda _: httpx.ConnectError("refused"),
    "an answer of no json": lambda _: httpx.Response(200, content=b"not json"),
    "an answer of another shape": lambda _: queried(referencedTables="x"),
    "property graphs of another shape": lambda _: queried(referencedPropertyGraphs={}),
    "an answer with no statistics": lambda _: {"configuration": {"dryRun": True}},
    "a reference with a missing part": lambda _: queried(
        referencedTables=[{"projectId": PROJECT, "tableId": "t"}]
    ),
}


@pytest.mark.parametrize("kind", sorted(WITHHELD_BY_DRY_RUN))
def test_an_answer_whose_dry_run_does_not_show_it_reads_only_its_references_is_withheld(
    audit: Audit, kind: str
) -> None:
    """The SQL reads the handed view alone by sqlglot; what its dry run reports, or fails to,
    withholds the answer, and the turn is recorded, never raised."""
    fake = Fake(dry=WITHHELD_BY_DRY_RUN[kind])
    answer = ask(CHICAGO, QUESTION, as_persona=unconnected, audit=audit, native=native_mode(fake))
    assert fake.dry_runs
    assert answer.native is None and answer.text.startswith("The native agent's answer is withheld")
    assert "outside the tables it was handed" in answer.text
    (record,) = records(audit)
    assert (record["outcome"], record["reason"]) == ("refused", "policy")
    assert record["aggregate_tables"] == ["group_totals"]


SHOWN_BY_DRY_RUN: dict[str, tuple[list[dict[str, Any]], Callable[[str], DryAnswer]]] = {
    "the handed view as a table": (ANSWER, lambda _: referenced(MASKED)),
    "the handed view as a view": (ANSWER, lambda _: referenced(views=[MASKED])),
    "the handed view and the table it reads": (
        ANSWER,
        denied_unless([], referenced(SOURCE, views=[MASKED])),
    ),
    "the handed view, named by the persona's own account": (
        ANSWER,
        lambda _: referenced(MASKED, user=CHICAGO_ACCOUNT),
    ),
    "no table, for sql whose result has no rows, then the handed view": (
        [
            {"systemMessage": {"data": {"generatedSql": "SELECT 1 AS x LIMIT 0"}}},
            {"systemMessage": {"data": {"result": {"schema": {"fields": []}}}}},
            *ANSWER[1:],
        ],
        lambda sql: referenced() if sql.startswith("SELECT 1") else referenced(MASKED),
    ),
}


@pytest.mark.parametrize("kind", sorted(SHOWN_BY_DRY_RUN))
def test_an_answer_whose_dry_run_reads_only_its_references_is_shown(
    audit: Audit, kind: str
) -> None:
    messages, dry = SHOWN_BY_DRY_RUN[kind]
    fake = Fake(answer=messages, dry=dry)
    answer = ask(CHICAGO, QUESTION, as_persona=unconnected, audit=audit, native=native_mode(fake))
    assert answer.native is not None and answer.text == "A quarter repeat."
    (record,) = records(audit)
    assert record["outcome"] == "answered"


def test_a_failed_first_attempt_whose_dry_run_fails_is_withheld(audit: Audit) -> None:
    """A stated limit: SQL BigQuery refuses withholds the turn, though the agent's next query is
    good and the refused one returned nothing."""
    retried = [{"systemMessage": {"data": {"generatedSql": "SELECT bad"}}}, CAPPED, *ANSWER]

    def dry(sql: str) -> DryAnswer:
        if sql == "SELECT bad":
            return httpx.Response(400, json={"error": {"errors": [{"reason": "invalidQuery"}]}})
        return referenced(MASKED)

    answer = ask(
        CHICAGO,
        QUESTION,
        as_persona=unconnected,
        audit=audit,
        native=native_mode(Fake(answer=retried, dry=dry)),
    )
    assert answer.native is None
    (record,) = records(audit)
    assert (record["outcome"], record["reason"]) == ("refused", "policy")


def test_a_dry_run_reports_what_bigquery_resolved() -> None:
    """The session's dry run reads the job's statistics; a refusal raises with its status and
    reason, and no token."""
    from access.bigquery import DryRun, PersonaSession

    def handle(request: httpx.Request) -> httpx.Response:
        if json.loads(request.content)["configuration"]["query"]["query"] == "bad":
            return httpx.Response(403, json={"error": {"errors": [{"reason": "accessDenied"}]}})
        answer = referenced(
            SOURCE,
            views=[MASKED],
            routines=[(PROJECT, "d", "f")],
            graphs=[(PROJECT, "d", "g"), (PROJECT, "d", "h")],
            user=CHICAGO_ACCOUNT,
        )
        return httpx.Response(200, json=answer)

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        session = PersonaSession(PROJECT, "secret-token", client)
        assert session.dry_run("SELECT 1") == DryRun(
            (SOURCE,), (MASKED,), ((PROJECT, "d", "f"),), "SELECT", CHICAGO_ACCOUNT, 2
        )
        with pytest.raises(PersonaQueryError) as raised:
            session.dry_run("bad")
        assert (raised.value.status, raised.value.reason) == (403, "accessDenied")
        assert "secret-token" not in str(raised.value)
        with pytest.raises(PersonaQueryError, match="above zero"):
            session.dry_run("SELECT 1", max_bytes_billed=MAX_BYTES_BILLED + 1)
