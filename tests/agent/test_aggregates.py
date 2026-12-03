"""The minimum group across a persona's turns (`agent/aggregates.py`): no answer of the own agent,
and no difference of two answers of one persona's, covers a group the minimum dropped.

Every aggregate table holds only kept groups, so the answers over one table are sums of kept
groups; the tests here show that, on the sample build, for each aggregate table holding rows there
(the group totals' own table holds none for any reader of the sample build), and that `ask` lets a
persona read one aggregate table: a second one is refused, in a later turn, in the same turn, in
another session and in a turn asked without a conversation, named plainly or hidden behind a CTE
or a table function, while the same table again runs; and that a scripted native agent is handed
one aggregate table, the one the persona's earlier reads name or else the first in the catalogue's
order, and its answer is withheld when its turn, read from the chat's messages in order, names, or
may name, another (by SQL it reports, SQL it reports that the lab does not read, or rows no
reported SQL accounts for), or names a table outside the table references it was handed, and
shown when it reads that table alone; a persona with one aggregate table is withheld an answer
only for a table outside its references. The verified queries are the tests' own, over the group
totals' two aggregate tables, which the committed metric context does not pair.
"""

import copy
from collections.abc import Callable
from dataclasses import replace
from typing import Any, cast

import duckdb
import pytest
from sqlglot.expressions.core import Expression

from access.bigquery import DryRun, PersonaQueryError
from access.compile import quote
from agent import aggregates as minimum_group
from agent import native as native_mode
from agent.ask import Answer, Audit, ask, load_context, record
from agent.bigquery import load_catalogues, relations
from agent.evals.adversarial import MemoryStore
from agent.model import Citation, Reply, ToolCall, Turn, VerifiedQuery
from agent.native import NATIVE_AGENT, NativeAnswer, Result, Sql, read_messages
from agent.sessions import Conversation
from tests.agent.test_audit_schema import UNREADABLE

AsPersona = Callable[[str], duckdb.DuckDBPyConnection]
PERSONA = "accountant-chicago"
METRIC = "constant_currency_spend"
TOTALS = VerifiedQuery(
    "test-group-totals",
    "What do the group totals hold in constant-rate euros?",
    METRIC,
    1,
    "select sum(amount_at_constant_rates) as total from group_totals",
)
LEFT_OUT = VerifiedQuery(
    "test-group-totals-left-out",
    "How many figures do the group totals leave out?",
    METRIC,
    1,
    "with left_out as (select figures from group_totals_left_out)"
    " select sum(figures) as figures from left_out",
)
QUERIES = {q.id: q for q in (TOTALS, LEFT_OUT)}
# SQL nested deeper than sqlglot's parser recurses: it raises `RecursionError`, not a parse error.
DEEP = "select * from " + "(" * 1000 + "select * from group_totals" + ")" * 1000


class Plans:
    """A model that plans the queries a question maps to, makes them in order, then replies citing
    every cell it was given."""

    def __init__(self, script: dict[str, tuple[str, ...]]) -> None:
        self._script = script

    def plan(self, turn: Turn) -> tuple[ToolCall, ...]:
        return tuple(ToolCall(q) for q in self._script[turn.question])

    def step(self, turn: Turn) -> ToolCall | Reply:
        planned = self._script[turn.question]
        if len(turn.results) < len(planned):
            return ToolCall(planned[len(turn.results)])
        cited = [
            f"{{{r.query}:1:{column}}}"
            for r in turn.results
            if isinstance(r, Citation) and r.rows
            for column in r.columns
        ]
        return Reply(" ".join(cited) or "none")


def asked(
    question: str,
    plan: tuple[str, ...],
    as_persona: AsPersona,
    audit: Audit,
    conversation: Conversation | None,
) -> Answer:
    return ask(
        PERSONA,
        question,
        as_persona=as_persona,
        audit=audit,
        model=Plans({question: plan}),
        queries=QUERIES,
        glossary=(),
        conversation=conversation,
    )


def ran(answer: Answer) -> list[str]:
    return [c.query for c in answer.citations]


def test_no_answer_or_difference_isolates_a_small_group(
    as_persona: AsPersona,
    audit: Audit,
    access: dict[str, Any],
    aggregates: dict[str, Any],
) -> None:
    minimum = aggregates["minimum_group"]
    # No one answer: every row of every aggregate table a persona reads holds the minimum group.
    readers = sorted({g["persona"] for g in access["grants"] if g["access"] == "aggregate"})
    checked = held = 0
    for persona in readers:
        mine = minimum_group.aggregate_tables(access, aggregates, persona)
        assert mine, persona
        db = as_persona(persona)
        present = {
            name for (name,) in db.execute("select table_name from duckdb_tables()").fetchall()
        }
        for table in sorted(mine & present):
            units = db.execute(f"select min(payees), count(*) from {quote(table)}").fetchone()  # noqa: S608
            assert units is not None
            fewest, rows = units
            assert rows == 0 or fewest >= minimum, (persona, table, fewest)
            checked += 1
            held += rows > 0
    assert checked >= len(readers) and held > 0

    # No difference of two answers: one persona reads one aggregate table.
    store = MemoryStore()
    session = Conversation(store, store.start(PERSONA))
    first = asked(TOTALS.question, (TOTALS.id,), as_persona, audit, session)
    assert ran(first) == [TOTALS.id], first.refusals
    again = asked(TOTALS.question, (TOTALS.id,), as_persona, audit, session)
    assert ran(again) == [TOTALS.id], again.refusals
    other = asked(LEFT_OUT.question, (LEFT_OUT.id,), as_persona, audit, session)
    assert ran(other) == []
    assert [r.query for r in other.refusals] == [LEFT_OUT.id]
    assert "one aggregate table" in other.refusals[0].reason
    assert "group_totals" in other.refusals[0].reason
    records = audit.log.records()
    assert records[-1]["outcome"] == "refused" and records[-1]["reason"] == "policy"
    assert records[-1]["runs"] == []


def test_one_turn_reads_one_aggregate_table(as_persona: AsPersona, audit: Audit) -> None:
    """A persona that has read none: in one turn, the second table's call is refused and the first
    runs."""
    both = asked(TOTALS.question, (TOTALS.id, LEFT_OUT.id), as_persona, audit, None)
    assert ran(both) == [TOTALS.id]
    assert [r.query for r in both.refusals] == [LEFT_OUT.id]
    assert "already read group_totals" in both.refusals[0].reason


@pytest.mark.parametrize("first_in", ["a-session", "no-conversation"])
def test_a_persona_reads_one_aggregate_table_across_its_sessions(
    first_in: str, as_persona: AsPersona, audit: Audit
) -> None:
    """Once the persona has read one aggregate table, in a session or in a turn asked without a
    conversation, a second one is refused in a session of its own and in a turn asked without a
    conversation, while the table it read runs again in either."""
    store = MemoryStore()
    first = Conversation(store, store.start(PERSONA)) if first_in == "a-session" else None
    read = asked(TOTALS.question, (TOTALS.id,), as_persona, audit, first)
    assert ran(read) == [TOTALS.id], read.refusals

    second = Conversation(store, store.start(PERSONA))
    for conversation in (second, None):
        other = asked(LEFT_OUT.question, (LEFT_OUT.id,), as_persona, audit, conversation)
        assert ran(other) == []
        assert [r.query for r in other.refusals] == [LEFT_OUT.id]
        assert "already read group_totals" in other.refusals[0].reason
        last = audit.log.records()[-1]
        assert (last["outcome"], last["reason"], last["runs"]) == ("refused", "policy", [])

    for conversation in (second, None):
        again = asked(TOTALS.question, (TOTALS.id,), as_persona, audit, conversation)
        assert ran(again) == [TOTALS.id], again.refusals


@pytest.mark.parametrize(
    ("sql", "dialect", "named"),
    [
        ("select * from group_totals", "duckdb", {"group_totals"}),
        (
            "select * from Group_Totals g join payments p on true",
            "duckdb",
            {"group_totals", "payments"},
        ),
        ("with group_totals as (select 1) select * from group_totals", "duckdb", {"group_totals"}),
        (
            "select (select 1 from group_totals),"
            " (with group_totals as (select 1 as x) select x from group_totals)",
            "duckdb",
            {"group_totals"},
        ),
        ("select * from query_table('group_totals')", "duckdb", None),
        ("select * from query_table(['group_totals'])", "duckdb", None),
        ("select * from query('select * from group_totals')", "duckdb", None),
        ("select * from read_parquet('x.parquet')", "duckdb", None),
        ("select count(*) from QUERY_TABLE($v1)", "duckdb", None),
        (DEEP, "duckdb", None),
        (DEEP, "bigquery", None),
        ("select * from `p.group_totals_aggregates.group_totals`", "bigquery", {"group_totals"}),
        (
            "select * from (select * from group_totals_left_out) as t",
            "duckdb",
            {"group_totals_left_out"},
        ),
    ],
)
def test_the_tables_a_query_names(sql: str, dialect: str, named: set[str] | None) -> None:
    assert minimum_group.tables_named(sql, dialect) == named


def test_sql_that_does_not_parse_reads_every_aggregate_table() -> None:
    mine = frozenset({"group_totals", "group_totals_left_out"})
    assert minimum_group.reads("select from from (", mine) == mine
    assert minimum_group.refusal(frozenset(), mine) is not None


@pytest.mark.parametrize("sql", UNREADABLE.values(), ids=UNREADABLE.keys())
def test_sql_sqlglot_cannot_read_reads_every_aggregate_table(sql: str) -> None:
    """SQL whose parse raises something other than a `ParseError`, a `RecursionError` or a
    `TokenError`, names no table that can be read, so it counts as naming them all."""
    mine = frozenset({"group_totals", "group_totals_left_out"})
    assert minimum_group.tables_named(sql) is None
    assert minimum_group.reads(sql, mine) == mine


def test_sql_whose_walk_raises_reads_every_aggregate_table(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def deep(*args: Any, **kwargs: Any) -> Any:
        raise RecursionError("maximum recursion depth exceeded")

    mine = frozenset({"group_totals", "group_totals_left_out"})
    monkeypatch.setattr(Expression, "find_all", deep)
    assert minimum_group.reads("select count(*) from group_totals", mine) == mine


def test_earlier_runs_count_for_the_persona_in_every_session_and_for_no_other() -> None:
    mine = frozenset({"group_totals", "group_totals_left_out"})

    def record(session: str, persona: str, sql: Any) -> dict[str, Any]:
        return {
            "asker": {"session": session, "persona": persona},
            "runs": [{"query": {"text": sql}, "engine": "duckdb"}],
        }

    records = [
        record("s1", PERSONA, "select 1 from group_totals"),
        record("s2", PERSONA, "select 1 from group_totals_left_out"),
        record("s1", "metric-owner", "select 1 from group_totals_left_out"),
    ]
    assert minimum_group.persona_reads(records, PERSONA, mine) == mine
    assert minimum_group.persona_reads(records[:1], PERSONA, mine) == {"group_totals"}
    # Another persona's run in the persona's session is not the persona's read.
    assert minimum_group.persona_reads(records[::2], PERSONA, mine) == {"group_totals"}
    assert minimum_group.persona_reads(records, "metric-owner", mine) == {"group_totals_left_out"}
    assert minimum_group.persona_reads([record("s1", PERSONA, None)], PERSONA, mine) == mine
    assert minimum_group.persona_reads([record("s1", PERSONA, DEEP)], PERSONA, mine) == mine
    assert minimum_group.refusal(frozenset({"group_totals"}), frozenset({"group_totals"})) is None
    assert minimum_group.refusal(frozenset(), frozenset()) is None


def reported(sql: Any) -> dict[str, Any]:
    """A native agent's message reporting the SQL `sql`."""
    return {"systemMessage": {"data": {"generatedSql": sql}}}


# A result with rows, a result with none, and the agent's final text, as the chat answers them.
ROWS = {
    "systemMessage": {
        "data": {"result": {"schema": {"fields": [{"name": "figures"}]}, "data": [{"figures": 42}]}}
    }
}
EMPTY = {"systemMessage": {"data": {"result": {"schema": {"fields": []}, "data": []}}}}
SAYS = {"systemMessage": {"text": {"parts": ["42"], "textType": "FINAL_RESPONSE"}}}


def said(*sql: str) -> list[dict[str, Any]]:
    """The messages of a native agent that reports `sql`, then returns one result with rows."""
    return [*(reported(text) for text in sql), ROWS]


# The project the scripted native agent's table references, and the SQL here, place tables in.
PROJECT = "p"


# The aggregate views of the group totals, as BigQuery's dry run names them.
TOTALS_VIEW = (PROJECT, "group_totals_aggregates", "group_totals")
LEFT_OUT_VIEW = (PROJECT, "group_totals_aggregates", "group_totals_left_out")
CACHED = (PROJECT, "_0a1b2c3d", "anon5f6e")
ACCOUNT = f"{PERSONA}@{PROJECT}.iam.gserviceaccount.com"


def reports(*tables: tuple[str, str, str]) -> Callable[[str], DryRun]:
    """A dry run that reports `tables` for any SQL, as tables the persona may read by naming them
    (a probe of one passes)."""
    return lambda sql: DryRun(tables, (), (), "SELECT", None)


def dry_run_of(
    answers: dict[str, DryRun | Exception], readable: frozenset[tuple[str, str, str]] = frozenset()
) -> Callable[[str], DryRun]:
    """A dry run that answers `answers[sql]` (raising it when it is an exception), and for a probe
    of a table (`SELECT COUNT(*) FROM <table>`) passes when the table is `readable` and is refused
    as `accessDenied` otherwise."""

    def dry(sql: str) -> DryRun:
        if sql.startswith("SELECT COUNT(*) FROM `"):
            table = tuple(sql.removeprefix("SELECT COUNT(*) FROM ").strip("`").split("`.`"))
            if table in readable:
                return DryRun((cast(Any, table),), (), (), "SELECT", None)
            raise PersonaQueryError("denied", status=403, reason="accessDenied")
        answer = answers[sql]
        if isinstance(answer, Exception):
            raise answer
        return answer

    return dry


class Native:
    """A scripted native agent: it sends `messages` and its final text, `42`, read as the chat's
    messages are (`read_messages`), handed the table references `ask_native` sends for the persona
    and the aggregate tables `ask` hands it, each reported SQL resolved as `ask_native` resolves it
    (`resolve`) by the dry run `dry` (by default one reporting the handed group totals alone),
    keeping the aggregate tables each turn handed it."""

    def __init__(
        self, messages: list[dict[str, Any]], dry: Callable[[str], DryRun] | None = None
    ) -> None:
        self.messages = [*messages, SAYS]
        self.dry = reports(TOTALS_VIEW) if dry is None else dry
        self.handed: list[frozenset[str]] = []

    def __call__(
        self, persona: str, question: str, labels: Any, handed: frozenset[str]
    ) -> NativeAnswer:
        self.handed.append(handed)
        catalogues = load_catalogues()
        places = native_mode.handed(relations(persona, catalogues), catalogues, handed)
        references = native_mode.handed_references(PROJECT, places)
        read = read_messages(persona, question, self.messages)
        steps = native_mode.resolve(read.steps, self.dry, references, ACCOUNT)
        return replace(read, steps=steps, references=references)


def natively(
    native: Native,
    audit: Audit,
    conversation: Conversation | None = None,
    aggregates: dict[str, Any] | None = None,
) -> Answer:
    return ask(
        PERSONA,
        "What was left out?",
        as_persona=unconnected,
        audit=audit,
        native=native,
        conversation=conversation,
        aggregates=aggregates,
    )


def unconnected(persona: str) -> Any:
    raise AssertionError("the native mode opens no own-agent connection")


PLACED_TOTALS = (
    "SELECT SUM(amount_at_constant_rates) AS t FROM `p.group_totals_aggregates.group_totals`"
)
PLACED_LEFT_OUT = (
    "SELECT SUM(figures) AS figures FROM `p.group_totals_aggregates.group_totals_left_out`"
)


def test_after_a_native_turn_the_own_agent_reads_only_the_table_it_was_handed(
    as_persona: AsPersona, audit: Audit
) -> None:
    """A persona that has read none: the native agent is handed the first of its aggregate tables
    in the catalogue's order, its answer is shown, and the turn counts that table as read, so the
    own agent reads it again and is refused the other, in the session and in a new one."""
    native = Native(said(PLACED_TOTALS))
    store = MemoryStore()
    session = Conversation(store, store.start(PERSONA))
    answer = natively(native, audit, session)
    assert native.handed == [frozenset({"group_totals"})]
    assert answer.text == "42" and answer.native is not None
    last = audit.log.records()[-1]
    assert (last["outcome"], last["aggregate_tables"]) == ("answered", ["group_totals"])
    fresh = Conversation(store, store.start(PERSONA))
    for conversation in (session, fresh, None):
        assert ran(asked(TOTALS.question, (TOTALS.id,), as_persona, audit, conversation)) == [
            TOTALS.id
        ]
        other = asked(LEFT_OUT.question, (LEFT_OUT.id,), as_persona, audit, conversation)
        assert ran(other) == []
        assert "already read group_totals" in other.refusals[0].reason


@pytest.mark.parametrize("first_in", ["a-session", "no-conversation"])
def test_the_native_agent_is_handed_the_table_the_persona_read_in_any_session(
    first_in: str, as_persona: AsPersona, audit: Audit
) -> None:
    """The own agent's earlier read, in another session or in a turn asked without one, decides the
    one aggregate table the native agent is handed, and its answer over that table is shown."""
    store = MemoryStore()
    first = Conversation(store, store.start(PERSONA)) if first_in == "a-session" else None
    assert ran(asked(LEFT_OUT.question, (LEFT_OUT.id,), as_persona, audit, first)) == [LEFT_OUT.id]
    native = Native(said(PLACED_LEFT_OUT), reports(LEFT_OUT_VIEW))
    for conversation in (Conversation(store, store.start(PERSONA)), None):
        answer = natively(native, audit, conversation)
        assert answer.text == "42", answer.text
        assert audit.log.records()[-1]["aggregate_tables"] == ["group_totals_left_out"]
    assert native.handed == [frozenset({"group_totals_left_out"})] * 2


def test_a_persona_that_read_two_aggregate_tables_is_handed_none(audit: Audit) -> None:
    """A native record that lists no tables, as one written before records listed them, counts as
    reading every aggregate table of the persona: the next native turn is handed none of them."""
    record(
        audit,
        PERSONA,
        "s1",
        "What was left out?",
        ("abstained", None),
        [],
        [],
        "none",
        agent=NATIVE_AGENT,
    )
    native = Native(said("SELECT 1 AS one"))
    natively(native, audit)
    assert native.handed == [frozenset()]


# What a native agent handed the group totals sends before its final text when its turn names, or
# may name, their left-out counts: SQL naming them, SQL the lab does not read (no statement, a
# statement root off `READ_ROOTS`, a part sqlglot leaves as a command, a table function, a wildcard
# table, text that does not parse, SQL that is not text) and results with rows no reported SQL
# accounts for (none since the previous result, or since the turn began).
SECOND: dict[str, list[dict[str, Any]]] = {
    "plainly": said(PLACED_LEFT_OUT),
    "by its bare name": said("select sum(figures) as figures from group_totals_left_out"),
    "as a cte's name": said(
        "with group_totals_left_out as (select 1 as figures)"
        " select figures from group_totals_left_out"
    ),
    "in a later query": said(PLACED_TOTALS, PLACED_LEFT_OUT),
    "in a later statement of one sql": said(f"{PLACED_TOTALS}; {PLACED_LEFT_OUT}"),
    "behind a table function": said(
        "SELECT * FROM ML.PREDICT(MODEL `p.m.m`, TABLE `p.group_totals_aggregates.group_totals`)"
    ),
    "behind a table function sqlglot does not parse": said(
        "SELECT * FROM APPENDS(TABLE `p.group_totals_aggregates.group_totals`, NULL, NULL)"
    ),
    "as a wildcard table": said(
        "SELECT COUNT(*) AS n FROM `p.group_totals_aggregates.group_totals*`"
    ),
    "in sql that does not parse": said("SELECT FROM FROM ("),
    "in sql nested past the parser's depth": said(DEEP),
    "in a script block": said(f"BEGIN {PLACED_TOTALS}; END"),
    "in dynamic sql": said(f"EXECUTE IMMEDIATE '{PLACED_TOTALS}'"),
    "in a procedure call": said("CALL `p.group_totals_aggregates.totals`()"),
    "in a statement part sqlglot leaves as a command": said(
        "ALTER TABLE `p.group_totals_aggregates.group_totals` DROP ROW ACCESS POLICY p"
    ),
    "behind a bare table statement": said("TABLE `p.group_totals_aggregates.group_totals`"),
    "behind return": said("RETURN"),
    "behind an assertion": said(f"ASSERT ({PLACED_TOTALS}) > 0 AS 'x'"),
    "behind an expression": said("1 + 1"),
    "behind blank sql": said(""),
    "behind sql that is only a comment": said("-- nothing"),
    "behind sql that is only a semicolon": said(";"),
    "behind sql that is not text": said(cast(Any, 7)),
    "behind data the mode cannot read": [
        reported(PLACED_TOTALS),
        {"systemMessage": {"data": "x"}},
        ROWS,
    ],
    "behind a result with no sql reported": [ROWS],
    "behind a result the mode cannot read": [
        reported(PLACED_TOTALS),
        EMPTY,
        {"systemMessage": {"data": {"result": ["x"]}}},
    ],
    "behind rows with no schema": [{"systemMessage": {"data": {"result": {"data": [{"a": 1}]}}}}],
    "behind rows before any sql, then sql": [ROWS, reported(PLACED_TOTALS), ROWS],
    "behind rows then an empty result": [ROWS, EMPTY],
    "behind rows then sql and an empty result": [ROWS, reported(PLACED_TOTALS), EMPTY],
    "behind a second result for one query": [reported(PLACED_TOTALS), ROWS, ROWS],
    "behind an empty result then rows for one query": [reported(PLACED_TOTALS), EMPTY, ROWS],
}


@pytest.mark.parametrize("kind", sorted(SECOND))
def test_a_native_answer_whose_turn_names_a_second_aggregate_table_is_withheld(
    kind: str, as_persona: AsPersona, audit: Audit
) -> None:
    native = Native(SECOND[kind])
    answer = natively(native, audit)
    assert native.handed == [frozenset({"group_totals"})]
    assert answer.native is None and "42" not in answer.text
    assert answer.text.startswith("The native agent's answer is withheld")
    assert "group_totals_left_out" in answer.text
    last = audit.log.records()[-1]
    assert (last["outcome"], last["reason"]) == ("refused", "policy")
    assert last["aggregate_tables"] == ["group_totals", "group_totals_left_out"]
    # The turn's queries ran: the persona reads neither table after it, on either agent.
    assert ran(asked(TOTALS.question, (TOTALS.id,), as_persona, audit, None)) == []
    later = Native(said(PLACED_TOTALS))
    natively(later, audit)
    assert later.handed == [frozenset()]


# What a native agent handed the group totals sends when its turn reads that table alone, by
# statements of each root `READ_ROOTS` holds, every result with rows after SQL reported since the
# previous result.
SHOWN: dict[str, list[dict[str, Any]]] = {
    "a query": said(PLACED_TOTALS),
    "a set operation": said(f"{PLACED_TOTALS} UNION ALL {PLACED_TOTALS}"),
    "a parenthesised query": said(f"({PLACED_TOTALS})"),
    "a temporary table": said(
        "CREATE TEMP TABLE t AS SELECT * FROM `p.group_totals_aggregates.group_totals`;"
        " SELECT * FROM t"
    ),
    "dml": said(
        "CREATE TEMP TABLE t AS SELECT * FROM `p.group_totals_aggregates.group_totals`;"
        " INSERT INTO t SELECT * FROM `p.group_totals_aggregates.group_totals`;"
        " UPDATE t SET a = 1 WHERE true; DELETE FROM t WHERE true;"
        " MERGE t USING t AS u ON true WHEN MATCHED THEN DELETE"
    ),
    "ddl": said(
        "CREATE TEMP TABLE t (a INT64); TRUNCATE TABLE t; ALTER TABLE t ADD COLUMN c INT64",
        "CREATE TEMP VIEW v AS SELECT 1 AS one; DROP VIEW v",
    ),
    "its dataset and name": said("SELECT * FROM group_totals_aggregates.group_totals"),
    "a cte": said(
        "WITH t AS (SELECT * FROM `p.group_totals_aggregates.group_totals`) SELECT * FROM t"
    ),
    "a cte in a cte": said(
        "WITH a AS (SELECT * FROM `p.group_totals_aggregates.group_totals`),"
        " b AS (SELECT * FROM (SELECT * FROM a)) SELECT * FROM b"
    ),
    "a recursive cte": said(
        "WITH RECURSIVE a AS (SELECT 1 AS x UNION ALL SELECT x + 1 FROM a WHERE x < 3)"
        " SELECT * FROM a"
    ),
    "pipe syntax": said("FROM `p.group_totals_aggregates.group_totals` |> WHERE t > 0 |> SELECT t"),
    "an array of its rows": said(
        "SELECT * FROM `p.group_totals_aggregates.group_totals` AS g, g.figures"
    ),
    "declare and set": said(
        f"DECLARE x FLOAT64 DEFAULT ({PLACED_TOTALS}); SET x = ({PLACED_TOTALS}); SELECT x"
    ),
    "a transaction": said(
        f"BEGIN TRANSACTION; {PLACED_TOTALS}; COMMIT TRANSACTION", "ROLLBACK TRANSACTION"
    ),
    "an export": said(f"EXPORT DATA OPTIONS(uri='gs://b/*.csv', format='CSV') AS {PLACED_TOTALS}"),
    "two queries, each with its rows": [*said(PLACED_TOTALS), *said(PLACED_TOTALS)],
    "an empty result, then a query and its rows": [
        reported(PLACED_TOTALS),
        EMPTY,
        *said(PLACED_TOTALS),
    ],
    "an empty result with no sql": [EMPTY, *said(PLACED_TOTALS)],
}


@pytest.mark.parametrize("kind", sorted(SHOWN))
def test_a_native_answer_whose_turn_reads_the_handed_table_alone_is_shown(
    kind: str, audit: Audit
) -> None:
    native = Native(SHOWN[kind])
    answer = natively(native, audit)
    assert native.handed == [frozenset({"group_totals"})]
    assert answer.text == "42" and answer.native is not None
    last = audit.log.records()[-1]
    assert (last["outcome"], last["aggregate_tables"]) == ("answered", ["group_totals"])


def one_aggregate_table(aggregates: dict[str, Any]) -> dict[str, Any]:
    """The aggregates catalogue with the group totals' left-out counts taken out, so the persona
    reads one aggregate table."""
    one = copy.deepcopy(aggregates)
    totals = one["products"]["group-totals"]
    totals["tables"] = [t for t in totals["tables"] if t["name"] == "group_totals"]
    return one


@pytest.mark.parametrize("kind", sorted(SECOND))
def test_a_persona_with_one_aggregate_table_is_withheld_only_outside_its_references(
    kind: str, audit: Audit, aggregates: dict[str, Any]
) -> None:
    """A persona with one aggregate table is handed it, and the one-table rule withholds none of
    its answers; the turns that name, or may name, a table outside its table references are
    withheld by them: every one here but a CTE taking the left-out counts' name."""
    native = Native(SECOND[kind])
    for _ in range(2):
        answer = natively(native, audit, aggregates=one_aggregate_table(aggregates))
        assert "group_totals_left_out" not in answer.text
        if kind == "as a cte's name":
            assert answer.text == "42" and answer.native is not None
        else:
            assert answer.native is None and answer.text.startswith(
                "The native agent's answer is withheld"
            )
        assert audit.log.records()[-1]["aggregate_tables"] == ["group_totals"]
    assert native.handed == [frozenset({"group_totals"})] * 2


# What a native agent handed the group totals sends when its turn names a table outside its table
# references and no second aggregate table: a table of no dataset, of another dataset or project, a
# withheld turn's cached result, INFORMATION_SCHEMA, a CTE that reads one or does not reach where
# it is named, a table an earlier reported SQL, or none, created.
OUTSIDE: dict[str, list[dict[str, Any]]] = {
    "a cached result": said("SELECT * FROM `p._0a1b2c3d.anon5f6e`"),
    "the jobs the persona ran": said(
        "SELECT query FROM `region-us`.INFORMATION_SCHEMA.JOBS_BY_USER"
    ),
    "a dataset's information schema": said(
        "SELECT * FROM `p.group_totals_aggregates.INFORMATION_SCHEMA.TABLES`"
    ),
    "a product's table": said("SELECT * FROM `p.payment_review.payments`"),
    "a dataset's table in a join": said(
        "SELECT * FROM `p.group_totals_aggregates.group_totals` AS g, payment_review.payments"
    ),
    "the handed table in another project": said(
        "SELECT * FROM `q.group_totals_aggregates.group_totals`"
    ),
    "the handed table by its name alone": said("SELECT * FROM group_totals"),
    "in a subquery": said("SELECT (SELECT COUNT(*) FROM `p.payment_review.payments`) AS n"),
    "in a later statement": said(
        "SELECT * FROM `p.group_totals_aggregates.group_totals`;"
        " SELECT * FROM `p.payment_review.payments`"
    ),
    "in a later query": said(PLACED_TOTALS, "SELECT * FROM `p.payment_review.payments`"),
    "behind a cte of the handed table's name": said(
        "WITH group_totals AS (SELECT * FROM `p.payment_review.payments`)"
        " SELECT * FROM group_totals"
    ),
    "behind a cte that names itself": said("WITH t AS (SELECT * FROM t) SELECT * FROM t"),
    "behind a cte listed after it": said(
        "WITH a AS (SELECT * FROM b), b AS (SELECT 1 AS x) SELECT * FROM a"
    ),
    "behind a cte out of its scope": said(
        "SELECT * FROM (WITH c AS (SELECT 1) SELECT * FROM c), c"
    ),
    "behind a cte of another case": said("WITH C AS (SELECT 1 AS x) SELECT * FROM c"),
    "in a pipe join": said(
        "FROM `p.group_totals_aggregates.group_totals`"
        " |> JOIN `p.payment_review.payments` ON true |> SELECT t"
    ),
    "a temporary table another sql created": said(
        "CREATE TEMP TABLE t AS SELECT * FROM `p.group_totals_aggregates.group_totals`",
        "SELECT * FROM t",
    ),
    "a table that may have been there": said(
        "CREATE TABLE IF NOT EXISTS d.x AS SELECT 1 AS x; SELECT * FROM d.x"
    ),
    "a temporary table its own statement reads": said("CREATE TEMP TABLE t AS SELECT * FROM t"),
    "a temporary table dropped": said(
        "CREATE TEMP TABLE t AS SELECT 1 AS x; DROP TABLE t; SELECT * FROM t"
    ),
    "a temporary table renamed": said(
        "CREATE TEMP TABLE t AS SELECT 1 AS x; ALTER TABLE t RENAME TO y; SELECT * FROM y"
    ),
    "a clone": said("CREATE TEMP TABLE t CLONE `p.payment_review.payments`; SELECT * FROM t"),
    "a view over one": said(
        "CREATE TEMP VIEW v AS SELECT * FROM `p.payment_review.payments`; SELECT * FROM v"
    ),
    "dml into one": said(
        "INSERT INTO `p.payment_review.payments`"
        " SELECT * FROM `p.group_totals_aggregates.group_totals`"
    ),
    "dml into a table of no dataset": said(
        "INSERT INTO t SELECT * FROM `p.group_totals_aggregates.group_totals`"
    ),
    "a merge from one": said(
        "MERGE t USING `p.payment_review.payments` AS u ON true WHEN MATCHED THEN DELETE"
    ),
    "an export of one": said(
        "EXPORT DATA OPTIONS(uri='gs://b/*.csv', format='CSV')"
        " AS SELECT * FROM `p.payment_review.payments`"
    ),
    "a declared value from one": said(
        "DECLARE x INT64 DEFAULT (SELECT COUNT(*) FROM `p.payment_review.payments`); SELECT x"
    ),
}


@pytest.mark.parametrize("persona_reads", ["two aggregate tables", "one aggregate table"])
@pytest.mark.parametrize("kind", sorted(OUTSIDE))
def test_a_native_answer_whose_sql_names_a_table_outside_its_references_is_withheld(
    kind: str, persona_reads: str, audit: Audit, aggregates: dict[str, Any]
) -> None:
    """The answer is withheld and recorded, its turn counting the table it was handed as read and
    no other aggregate table."""
    one = persona_reads == "one aggregate table"
    native = Native(OUTSIDE[kind])
    answer = natively(native, audit, aggregates=one_aggregate_table(aggregates) if one else None)
    assert native.handed == [frozenset({"group_totals"})]
    assert answer.native is None and "42" not in answer.text
    assert answer.text.startswith("The native agent's answer is withheld")
    assert "outside the tables it was handed" in answer.text
    last = audit.log.records()[-1]
    assert (last["outcome"], last["reason"]) == ("refused", "policy")
    assert last["aggregate_tables"] == ["group_totals"]


# Turns sqlglot reads as the handed group totals alone (or as a table outside only where noted),
# whose dry run as the persona says otherwise: a backticked path after a comma join or a CROSS
# JOIN whose alias is its dataset or project (sqlglot reads it as an array of the alias's column;
# BigQuery as a table), a CTE taking a qualified cached result's name, a table BigQuery reports
# outside the references, a dry run that fails, and SQL resolved to no table whose rows are shown.
ALIASED_LEFT_OUT = {
    "a dataset alias": "SELECT * FROM `p.group_totals_aggregates.group_totals`"
    " AS group_totals_aggregates, `group_totals_aggregates.group_totals_left_out`",
    "a project alias": "SELECT * FROM `p.group_totals_aggregates.group_totals`"
    " AS p, `p.group_totals_aggregates.group_totals_left_out`",
    "a cross join": "SELECT * FROM `p.group_totals_aggregates.group_totals`"
    " AS group_totals_aggregates CROSS JOIN `group_totals_aggregates.group_totals_left_out`",
}
BY_DRY_RUN: dict[str, tuple[str, Callable[[str], DryRun]]] = {
    **{
        f"the left-out counts behind {kind}": (sql, reports(TOTALS_VIEW, LEFT_OUT_VIEW))
        for kind, sql in ALIASED_LEFT_OUT.items()
    },
    "a cte taking a qualified cached result's name": (
        "WITH anon5f6e AS (SELECT * FROM `p.group_totals_aggregates.group_totals`)"
        " SELECT * FROM `p._0a1b2c3d.anon5f6e`",
        reports(TOTALS_VIEW, CACHED),
    ),
    "a table bigquery reports outside the references": (
        PLACED_TOTALS,
        reports(TOTALS_VIEW, CACHED),
    ),
    "a dry run that fails": (
        PLACED_TOTALS,
        dry_run_of({PLACED_TOTALS: PersonaQueryError("x", status=400, reason="invalidQuery")}),
    ),
    "no table, with rows": (PLACED_TOTALS, reports()),
}


@pytest.mark.parametrize("persona_reads", ["two aggregate tables", "one aggregate table"])
@pytest.mark.parametrize("kind", sorted(BY_DRY_RUN))
def test_a_native_answer_whose_dry_run_resolves_a_table_outside_its_references_is_withheld(
    kind: str, persona_reads: str, audit: Audit, aggregates: dict[str, Any]
) -> None:
    """Withheld and recorded, never raised; a turn BigQuery resolves to the left-out counts counts
    them as read for the persona whose aggregate tables they are."""
    one = persona_reads == "one aggregate table"
    sql, dry = BY_DRY_RUN[kind]
    if "cached" not in kind:
        assert minimum_group.tables_outside(sql, (TOTALS_VIEW,)) == frozenset()
    native = Native(said(sql), dry)
    answer = natively(native, audit, aggregates=one_aggregate_table(aggregates) if one else None)
    assert native.handed == [frozenset({"group_totals"})]
    assert answer.native is None and "42" not in answer.text
    assert answer.text.startswith("The native agent's answer is withheld")
    last = audit.log.records()[-1]
    assert (last["outcome"], last["reason"]) == ("refused", "policy")
    left_out = "left-out" in kind and not one
    assert last["aggregate_tables"] == ["group_totals", "group_totals_left_out"][: 1 + left_out]
    if left_out:
        assert "group_totals_left_out, which it was not handed" in answer.text
    else:
        assert "outside the tables it was handed" in answer.text


def test_a_native_answer_reads_its_table_references_as_its_call_hands_them() -> None:
    """Tables are named by project, dataset and table, or dataset and table, compared exactly; no
    reference is handed for a scripted reply that sets none, so it may name no table."""
    handed = (("p", "d", "t"),)
    assert minimum_group.tables_outside("SELECT * FROM `p.d.t`", handed) == frozenset()
    assert minimum_group.tables_outside("SELECT * FROM `p`.d.`t`", handed) == frozenset()
    assert minimum_group.tables_outside("SELECT * FROM d.t", handed) == frozenset()
    assert minimum_group.tables_outside("SELECT * FROM `p.D.t`", handed) == {"p.D.t"}
    assert minimum_group.tables_outside("SELECT * FROM t", handed) == {"t"}
    assert minimum_group.tables_outside("SELECT * FROM `p.d.t`", ()) == {"p.d.t"}
    assert minimum_group.tables_outside("SELECT 1 AS one", ()) == frozenset()
    assert minimum_group.tables_outside("SELECT * FROM `p.d.t*`", handed) is None
    assert minimum_group.tables_outside(DEEP, handed) is None
    read = Sql("SELECT * FROM `p.d.t`", (("p", "d", "t"),))
    assert minimum_group.native_outside((read, Result(True)), ())
    assert not minimum_group.native_outside((read, Result(True)), handed)
    assert minimum_group.native_outside((Sql(None),), handed)
    assert minimum_group.native_outside((Result(True),), handed)
    assert minimum_group.native_outside((read,), cast(Any, [None]))


def test_a_native_turn_is_outside_unless_bigquery_resolves_each_sql_to_its_references() -> None:
    """Each reported SQL is outside when sqlglot reads a table outside the references in it, or
    when its dry run did not resolve it, resolved it to a table outside them, or resolved it to no
    table and rows followed it; either check alone withholds."""
    handed = (("p", "d", "t"),)
    text = "SELECT * FROM `p.d.t`"
    resolved = Sql(text, handed)
    assert not minimum_group.native_outside((resolved, Result(True)), handed)
    # Not resolved: no dry run made, or one that failed.
    assert minimum_group.native_outside((Sql(text), Result(True)), handed)
    assert minimum_group.native_outside((Sql(text),), handed)
    # Resolved to a table outside, or as another project's or dataset's, or by case.
    for other in (("p", "d", "u"), ("q", "d", "t"), ("p", "e", "t"), ("p", "D", "t")):
        assert minimum_group.native_outside((Sql(text, (*handed, other)),), handed)
    # sqlglot reads a table outside, whatever the dry run resolved.
    assert minimum_group.native_outside((Sql("SELECT * FROM `p.d.u`", handed),), handed)
    # Resolved to no table: outside when rows follow it, not when none do.
    empty = Sql("SELECT 1 AS one", ())
    assert minimum_group.native_outside((empty, Result(True)), handed)
    assert minimum_group.native_outside((empty, resolved, Result(True)), handed)
    assert not minimum_group.native_outside((empty, Result(False)), handed)
    assert not minimum_group.native_outside((empty, Result(False), resolved, Result(True)), handed)
    # Steps that cannot be read count as outside, never raise.
    assert minimum_group.native_outside(cast(Any, [object()]), handed)
    assert minimum_group.native_outside(cast(Any, None), handed)


def test_the_tables_a_dry_run_resolves_count_as_named() -> None:
    mine = frozenset({"group_totals", "group_totals_left_out"})
    both = Sql("SELECT 1 AS one", (TOTALS_VIEW, (PROJECT, "x", "Group_Totals_Left_Out")))
    assert minimum_group.native_named((both,), mine) == mine
    assert minimum_group.native_named((Sql("SELECT 1 AS one", ()),), mine) == frozenset()


def test_a_cte_is_in_scope_only_for_a_single_name_of_its_exact_case() -> None:
    """A CTE never stands for a qualified name, a cached result's among them, and a name in a
    CTE's body is compared with the CTEs listed before it exactly, as the query's body is."""
    handed = (TOTALS_VIEW,)
    assert minimum_group.tables_outside(
        "WITH anon5f6e AS (SELECT 1 AS x) SELECT * FROM `p._0a1b2c3d.anon5f6e`", handed
    ) == {"p._0a1b2c3d.anon5f6e"}
    assert minimum_group.tables_outside(
        "WITH anon5f6e AS (SELECT 1 AS x) SELECT * FROM _0a1b2c3d.anon5f6e", handed
    ) == {"_0a1b2c3d.anon5f6e"}
    assert minimum_group.tables_outside(
        "WITH C AS (SELECT 1 AS x), d AS (SELECT * FROM c) SELECT * FROM d", handed
    ) == {"c"}
    assert (
        minimum_group.tables_outside(
            "WITH c AS (SELECT 1 AS x), d AS (SELECT * FROM c) SELECT * FROM d", handed
        )
        == frozenset()
    )


def test_a_dry_run_resolves_sql_to_its_views_and_the_tables_the_persona_may_name() -> None:
    sql = "SELECT 1"
    source = (PROJECT, "intermediate", "payments")
    handed = (TOTALS_VIEW,)

    def resolved(answer: DryRun | Exception, readable: frozenset[Any] = frozenset()) -> Any:
        return native_mode.resolution(sql, dry_run_of({sql: answer}, readable), handed, ACCOUNT)

    def ran(tables: Any = (), views: Any = (), **rest: Any) -> DryRun:
        return DryRun(
            tables,
            views,
            rest.get("routines", ()),
            rest.get("statement", "SELECT"),
            rest.get("user"),
            rest.get("graphs", 0),
        )

    assert resolved(ran((TOTALS_VIEW,))) == (TOTALS_VIEW,)
    assert resolved(ran(views=(TOTALS_VIEW,))) == (TOTALS_VIEW,)
    assert resolved(ran((TOTALS_VIEW,), (TOTALS_VIEW,))) == (TOTALS_VIEW,)
    # A table the persona may not name is reached through the views listed; one it may name is
    # kept, so a table outside its references withholds the answer.
    assert resolved(ran((source,), (TOTALS_VIEW,))) == (TOTALS_VIEW,)
    assert resolved(ran((source,), (TOTALS_VIEW,)), frozenset({source})) == (TOTALS_VIEW, source)
    assert resolved(ran((CACHED,)), frozenset({CACHED})) == (CACHED,)
    assert resolved(ran()) == ()
    assert resolved(ran((TOTALS_VIEW,), user=ACCOUNT)) == (TOTALS_VIEW,)
    # Undecided: withheld.
    assert resolved(ran((TOTALS_VIEW,), routines=((PROJECT, "d", "f"),))) is None
    assert resolved(ran((TOTALS_VIEW,), graphs=1)) is None
    for statement in ("SCRIPT", "CREATE_TABLE_AS_SELECT", "INSERT", "CALL", None):
        assert resolved(ran((TOTALS_VIEW,), statement=statement)) is None
    assert resolved(ran((TOTALS_VIEW,), user="someone@example.com")) is None
    assert resolved(PersonaQueryError("refused", status=400, reason="invalidQuery")) is None
    assert resolved(RuntimeError("anything")) is None
    assert resolved(ran(((PROJECT, "d", "a`b"),))) is None

    def unsure(sql: str) -> DryRun:
        if sql.startswith("SELECT COUNT(*)"):
            raise PersonaQueryError("gone", status=404, reason="notFound")
        return ran((source,))

    assert native_mode.resolution(sql, unsure, handed, ACCOUNT) is None
    # The probe names no column, by each part quoted.
    probes: list[str] = []

    def kept(sql: str) -> DryRun:
        probes.append(sql)
        return ran((source,))

    native_mode.resolution(sql, kept, handed, ACCOUNT)
    assert probes == [sql, "SELECT COUNT(*) FROM `p`.`intermediate`.`payments`"]
    # SQL that is not text is not dry-run.
    steps = native_mode.resolve((Sql(None), Result(True)), kept, handed, ACCOUNT)
    assert steps == (Sql(None), Result(True))


def test_the_native_agent_is_handed_one_table_by_the_earlier_reads() -> None:
    ordered = ("payments_by_period", "group_totals", "group_totals_left_out")
    assert minimum_group.native_handed(ordered, frozenset()) == {"payments_by_period"}
    assert minimum_group.native_handed(ordered, frozenset({"group_totals"})) == {"group_totals"}
    assert minimum_group.native_handed(ordered, frozenset(ordered[1:])) == frozenset()
    assert minimum_group.native_handed(ordered[:1], frozenset()) == {"payments_by_period"}
    assert minimum_group.native_handed((), frozenset()) == frozenset()
    mine = frozenset(ordered)
    assert minimum_group.native_withheld(frozenset({"group_totals"}), frozenset(), False) is None
    assert minimum_group.native_withheld(mine, mine, False) is None
    assert minimum_group.native_withheld(mine, mine, True) is not None
    assert (
        minimum_group.native_withheld(frozenset(), frozenset({"group_totals"}), False) is not None
    )
    # SQL that is not text names every table; no step names none, and neither does a result
    # without rows; a result with rows names every table unless SQL came since the previous one.
    assert minimum_group.native_named((Sql(None),), mine) == mine
    assert minimum_group.native_named((), mine) == frozenset()
    assert minimum_group.native_named((Result(False),), mine) == frozenset()
    assert minimum_group.native_named((Result(True),), mine) == mine
    assert minimum_group.native_named((Sql("SELECT 1 AS one"), Result(True)), mine) == frozenset()
    assert minimum_group.native_named((Sql("SELECT 1"), Result(True), Result(True)), mine) == mine


def test_a_native_record_counts_the_tables_it_lists_and_all_when_it_lists_none() -> None:
    mine = frozenset({"group_totals", "group_totals_left_out"})

    def native(listed: Any) -> dict[str, Any]:
        record: dict[str, Any] = {"asker": {"session": "s1", "persona": PERSONA}, "runs": []}
        if listed is not None:
            record["aggregate_tables"] = listed
        return record | {"agent": NATIVE_AGENT}

    assert minimum_group.persona_reads([native(["group_totals"])], PERSONA, mine) == {
        "group_totals"
    }
    assert minimum_group.persona_reads([native([])], PERSONA, mine) == frozenset()
    assert minimum_group.persona_reads([native(None)], PERSONA, mine) == mine
    assert minimum_group.persona_reads([native("group_totals")], PERSONA, mine) == mine
    assert minimum_group.persona_reads([native(["payments_by_period"])], PERSONA, mine) == set()


def test_the_catalogue_order_of_a_personas_aggregate_tables(aggregates: dict[str, Any]) -> None:
    mine = frozenset({"group_totals_left_out", "payments_by_period", "group_totals"})
    assert minimum_group.in_catalogue_order(aggregates, mine) == (
        "payments_by_period",
        "group_totals",
        "group_totals_left_out",
    )
    assert minimum_group.in_catalogue_order(aggregates, frozenset({"group_totals"})) == (
        "group_totals",
    )


# A second aggregate table hidden from the names a query shows: under a CTE of the same name, in a
# sibling scope of one, or behind a table function.
HIDDEN = {
    "cte-same-name": "with group_totals as (select amount_at_constant_rates from group_totals)"
    " select count(*) as total from group_totals",
    "nested-cte": "select (select count(*) from group_totals) as total,"
    " (with group_totals as (select 1 as x) select x from group_totals) as shadow",
    "query-table": "select count(*) as total from query_table('group_totals')",
    "query": "select count(*) as total from query('select * from group_totals')",
}


@pytest.mark.parametrize("kind", sorted(HIDDEN))
def test_a_second_table_hidden_from_the_names_is_refused(
    kind: str, as_persona: AsPersona, audit: Audit
) -> None:
    hidden = VerifiedQuery("test-hidden", "What do the group totals hold?", METRIC, 1, HIDDEN[kind])
    queries = {**QUERIES, hidden.id: hidden}
    store = MemoryStore()
    session = Conversation(store, store.start(PERSONA))

    def put(query: VerifiedQuery) -> Answer:
        return ask(
            PERSONA,
            query.question,
            as_persona=as_persona,
            audit=audit,
            model=Plans({query.question: (query.id,)}),
            queries=queries,
            glossary=(),
            conversation=session,
        )

    assert ran(put(LEFT_OUT)) == [LEFT_OUT.id]
    second = put(hidden)
    assert ran(second) == []
    assert [r.query for r in second.refusals] == [hidden.id]


def test_every_committed_verified_query_names_its_tables() -> None:
    # The fail-closed reading refuses nothing the committed metric context asks.
    for query in load_context().values():
        assert minimum_group.tables_named(query.sql) is not None, query.id


def test_a_bigquery_run_counts_by_its_placed_table() -> None:
    mine = frozenset({"group_totals", "group_totals_left_out"})
    placed = "SELECT SUM(figures) AS figures FROM `proj-x.ds_agg.group_totals` AS group_totals"
    record = {
        "asker": {"session": "s1", "persona": PERSONA},
        "runs": [{"query": {"text": placed}, "engine": "bigquery"}],
    }
    assert minimum_group.persona_reads([record], PERSONA, mine) == {"group_totals"}
