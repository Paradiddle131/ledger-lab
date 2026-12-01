"""The minimum group across a persona's turns (`agent/aggregates.py`): no answer of the own agent,
and no difference of two answers of one persona's, covers a group the minimum dropped.

Every aggregate table holds only kept groups, so the answers over one table are sums of kept
groups; the tests here show that, on the sample build, for each aggregate table holding rows there
(the group totals' own table holds none for any reader of the sample build), and that `ask` lets a
persona read one aggregate table: a second one is refused, in a later turn, in the same turn, in
another session and in a turn asked without a conversation, named plainly or hidden behind a CTE
or a table function, while the same table again runs; and that a scripted native agent is handed
one aggregate table, the one the persona's earlier reads name or else the first in the catalogue's
order, and its answer is withheld when its reported SQL names, or may name, another, never for a
persona with one aggregate table. The verified queries are the tests' own, over the group totals'
two aggregate tables, which the committed metric context does not pair.
"""

import copy
from collections.abc import Callable
from typing import Any, cast

import duckdb
import pytest

from access.compile import quote
from agent import aggregates as minimum_group
from agent.ask import Answer, Audit, ask, load_context, record
from agent.evals.adversarial import MemoryStore
from agent.model import Citation, Reply, ToolCall, Turn, VerifiedQuery
from agent.native import NATIVE_AGENT, NativeAnswer
from agent.sessions import Conversation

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


class Native:
    """A scripted native agent: it reports `sql` and answers `42`, keeping the aggregate tables
    each turn handed it."""

    def __init__(self, *sql: str) -> None:
        self.sql = sql
        self.handed: list[frozenset[str]] = []

    def __call__(
        self, persona: str, question: str, labels: Any, handed: frozenset[str]
    ) -> NativeAnswer:
        self.handed.append(handed)
        return NativeAnswer(
            persona,
            question,
            "42",
            self.sql,
            ("figures",),
            ((42,),),
            (),
            settled=True,
            unreported=not self.sql,
        )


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
    native = Native(PLACED_TOTALS)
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
    native = Native(PLACED_LEFT_OUT)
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
    native = Native("SELECT 1 AS one")
    natively(native, audit)
    assert native.handed == [frozenset()]


# The reported SQL of a native agent handed the group totals that also names, or may name, their
# left-out counts.
SECOND = {
    "plainly": PLACED_LEFT_OUT,
    "by its bare name": "select sum(figures) as figures from group_totals_left_out",
    "as a cte's name": "with group_totals_left_out as (select 1 as figures)"
    " select figures from group_totals_left_out",
    "in a later query": (PLACED_TOTALS, PLACED_LEFT_OUT),
    "behind a table function": "SELECT * FROM APPENDS(TABLE"
    " `p.group_totals_aggregates.group_totals`, NULL, NULL)",
    "as a wildcard table": "SELECT COUNT(*) AS n FROM `p.group_totals_aggregates.group_totals*`",
    "in sql that does not parse": "SELECT FROM FROM (",
    "in a script block": f"BEGIN {PLACED_TOTALS}; END",
    "in dynamic sql": f"EXECUTE IMMEDIATE '{PLACED_TOTALS}'",
    "in a procedure call": "CALL `p.group_totals_aggregates.totals`()",
    "behind a result with no sql reported": (),
    "behind blank sql": "",
    "behind sql that is only a comment": "-- nothing",
}


@pytest.mark.parametrize("kind", sorted(SECOND))
def test_a_native_answer_whose_sql_names_a_second_aggregate_table_is_withheld(
    kind: str, as_persona: AsPersona, audit: Audit
) -> None:
    reported = SECOND[kind]
    native = Native(*((reported,) if isinstance(reported, str) else reported))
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
    later = Native(PLACED_TOTALS)
    natively(later, audit)
    assert later.handed == [frozenset()]


@pytest.mark.parametrize(
    "sql",
    [
        PLACED_TOTALS,
        "with group_totals_left_out as (select 1 as figures)"
        " select figures from group_totals_left_out",
        "SELECT * FROM APPENDS(TABLE `p.group_totals_aggregates.group_totals`, NULL, NULL)",
        "SELECT FROM FROM (",
        f"EXECUTE IMMEDIATE '{PLACED_TOTALS}'",
    ],
    ids=[
        "plainly",
        "a cte of another table's name",
        "a table function",
        "sql that does not parse",
        "dynamic sql",
    ],
)
def test_a_persona_with_one_aggregate_table_is_never_withheld_its_answer(
    sql: str, audit: Audit, aggregates: dict[str, Any]
) -> None:
    one = copy.deepcopy(aggregates)
    totals = one["products"]["group-totals"]
    totals["tables"] = [t for t in totals["tables"] if t["name"] == "group_totals"]
    native = Native(sql)
    for _ in range(2):
        answer = natively(native, audit, aggregates=one)
        assert answer.text == "42" and answer.native is not None
        assert audit.log.records()[-1]["aggregate_tables"] == ["group_totals"]
    assert native.handed == [frozenset({"group_totals"})] * 2


def test_the_native_agent_is_handed_one_table_by_the_earlier_reads() -> None:
    ordered = ("payments_by_period", "group_totals", "group_totals_left_out")
    assert minimum_group.native_handed(ordered, frozenset()) == {"payments_by_period"}
    assert minimum_group.native_handed(ordered, frozenset({"group_totals"})) == {"group_totals"}
    assert minimum_group.native_handed(ordered, frozenset(ordered[1:])) == frozenset()
    assert minimum_group.native_handed(ordered[:1], frozenset()) == {"payments_by_period"}
    assert minimum_group.native_handed((), frozenset()) == frozenset()
    mine = frozenset(ordered)
    assert minimum_group.native_withheld(frozenset({"group_totals"}), frozenset()) is None
    assert minimum_group.native_withheld(mine, mine) is None
    assert minimum_group.native_withheld(frozenset(), frozenset({"group_totals"})) is not None
    # SQL that is not text names every table; no SQL names none, unless a result came back.
    assert minimum_group.native_named(cast(Any, [None]), mine) == mine
    assert minimum_group.native_named((), mine) == frozenset()
    assert minimum_group.native_named((), mine, unreported=True) == mine
    assert minimum_group.native_named(("SELECT 1 AS one",), mine, unreported=True) == mine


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
