"""The minimum group across a persona's turns (`agent/aggregates.py`): no answer of the own agent,
and no difference of two answers of one persona's, covers a group the minimum dropped.

Every aggregate table holds only kept groups, so the answers over one table are sums of kept
groups; the tests here show that, on the sample build, for each aggregate table holding rows there
(the group totals' own table holds none for any reader of the sample build), and that `ask` lets a
persona read one aggregate table: a second one is refused, in a later turn, in the same turn, in
another session and in a turn asked without a conversation, named plainly or hidden behind a CTE
or a table function, while the same table again runs. The verified queries are the tests' own,
over the group totals' two aggregate tables, which the committed metric context does not pair.
"""

from collections.abc import Callable
from typing import Any

import duckdb
import pytest
from sqlglot.expressions.core import Expression

from access.compile import quote
from agent import aggregates as minimum_group
from agent.ask import Answer, Audit, ask, load_context
from agent.evals.adversarial import MemoryStore
from agent.model import Citation, Reply, ToolCall, Turn, VerifiedQuery
from agent.native import NativeAnswer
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
    assert minimum_group.refusal(frozenset({"group_totals"}), frozenset({"group_totals"})) is None
    assert minimum_group.refusal(frozenset(), frozenset()) is None


def test_after_a_native_turn_the_own_agent_reads_no_aggregate_table_in_the_session(
    as_persona: Any, audit: Audit
) -> None:
    """The native agent's SQL is kept only sealed, so a native turn of the persona's counts as
    reading every aggregate table of the persona: the own agent's next query over one is refused,
    in the session and in a new one."""

    def native(persona: str, question: str, labels: Any) -> NativeAnswer:
        sql = ("select sum(figures) as figures from group_totals_left_out",)
        return NativeAnswer(persona, question, "42", sql, ("figures",), ((42,),), (), settled=True)

    store = MemoryStore()
    session = Conversation(store, store.start(PERSONA))
    ask(
        PERSONA,
        "What was left out?",
        as_persona=as_persona,
        audit=audit,
        native=native,
        conversation=session,
    )
    own = asked(TOTALS.question, (TOTALS.id,), as_persona, audit, session)
    assert ran(own) == []
    assert "a persona reads one aggregate table" in own.refusals[0].reason
    fresh = Conversation(store, store.start(PERSONA))
    assert ran(asked(TOTALS.question, (TOTALS.id,), as_persona, audit, fresh)) == []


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
