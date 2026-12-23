"""Minimum group across a persona's turns (`agent/aggregates.py`): one aggregate table each."""

import copy
from collections.abc import Callable
from dataclasses import replace
from typing import Any, cast

import duckdb
import pytest

from access.bigquery import DryRun, PersonaQueryError
from access.compile import quote
from agent import aggregates as minimum_group
from agent import native as native_mode
from agent.ask import Answer, Audit, ask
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
# Deep SQL makes sqlglot raise `RecursionError`, not a parse error.
DEEP = "select * from " + "(" * 1000 + "select * from group_totals" + ")" * 1000


class Plans:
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
    readers = sorted({g["persona"] for g in access["grants"] if g["access"] == "aggregate"})
    units = {
        t["name"].casefold(): t["units"]["name"]
        for product in aggregates["products"].values()
        for t in (product or {}).get("tables", [])
    }
    checked = held = 0
    for persona in readers:
        mine = minimum_group.aggregate_tables(access, aggregates, persona)
        assert mine, persona
        db = as_persona(persona)
        present = {
            name for (name,) in db.execute("select table_name from duckdb_tables()").fetchall()
        }
        for table in sorted(mine & present):
            counted = db.execute(
                f"select min({quote(units[table])}), count(*) from {quote(table)}"  # noqa: S608
            ).fetchone()
            assert counted is not None
            fewest, rows = counted
            assert rows == 0 or fewest >= minimum, (persona, table, fewest)
            checked += 1
            held += rows > 0
    assert checked >= len(readers) and held > 0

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
    both = asked(TOTALS.question, (TOTALS.id, LEFT_OUT.id), as_persona, audit, None)
    assert ran(both) == [TOTALS.id]
    assert [r.query for r in both.refusals] == [LEFT_OUT.id]
    assert "already read group_totals" in both.refusals[0].reason
    assert both.refusals[0].code == "small-group"


@pytest.mark.parametrize("first_in", ["a-session", "no-conversation"])
def test_a_persona_reads_one_aggregate_table_across_its_sessions(
    first_in: str, as_persona: AsPersona, audit: Audit
) -> None:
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
        ("select * from query_table('group_totals')", "duckdb", None),
        ("select * from `p.group_totals_aggregates.group_totals`", "bigquery", {"group_totals"}),
        (DEEP, "duckdb", None),
    ],
)
def test_the_tables_a_query_names(sql: str, dialect: str, named: set[str] | None) -> None:
    assert minimum_group.tables_named(sql, dialect) == named


@pytest.mark.parametrize("sql", list(UNREADABLE.values())[:2], ids=list(UNREADABLE.keys())[:2])
def test_sql_sqlglot_cannot_read_reads_every_aggregate_table(sql: str) -> None:
    mine = frozenset({"group_totals", "group_totals_left_out"})
    assert minimum_group.tables_named(sql) is None
    assert minimum_group.reads(sql, mine) == mine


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
    assert minimum_group.persona_reads(records[::2], PERSONA, mine) == {"group_totals"}
    assert minimum_group.persona_reads(records, "metric-owner", mine) == {"group_totals_left_out"}
    assert minimum_group.persona_reads([record("s1", PERSONA, None)], PERSONA, mine) == mine
    assert minimum_group.persona_reads([record("s1", PERSONA, DEEP)], PERSONA, mine) == mine
    assert minimum_group.refusal(frozenset({"group_totals"}), frozenset({"group_totals"})) is None
    assert minimum_group.refusal(frozenset(), frozenset()) is None


def reported(sql: Any) -> dict[str, Any]:
    return {"systemMessage": {"data": {"generatedSql": sql}}}


ROWS = {
    "systemMessage": {
        "data": {"result": {"schema": {"fields": [{"name": "figures"}]}, "data": [{"figures": 42}]}}
    }
}
EMPTY = {"systemMessage": {"data": {"result": {"schema": {"fields": []}, "data": []}}}}
SAYS = {"systemMessage": {"text": {"parts": ["42"], "textType": "FINAL_RESPONSE"}}}


def said(*sql: str) -> list[dict[str, Any]]:
    return [*(reported(text) for text in sql), ROWS]


PROJECT = "p"


TOTALS_VIEW = (PROJECT, "group_totals_aggregates", "group_totals")
LEFT_OUT_VIEW = (PROJECT, "group_totals_aggregates", "group_totals_left_out")
CACHED = (PROJECT, "_0a1b2c3d", "anon5f6e")
ACCOUNT = f"{PERSONA}@{PROJECT}.iam.gserviceaccount.com"


def reports(*tables: tuple[str, str, str]) -> Callable[[str], DryRun]:
    return lambda sql: DryRun(tables, (), (), "SELECT", None)


def dry_run_of(
    answers: dict[str, DryRun | Exception], readable: frozenset[tuple[str, str, str]] = frozenset()
) -> Callable[[str], DryRun]:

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
    store = MemoryStore()
    first = Conversation(store, store.start(PERSONA)) if first_in == "a-session" else None
    assert ran(asked(LEFT_OUT.question, (LEFT_OUT.id,), as_persona, audit, first)) == [LEFT_OUT.id]
    native = Native(said(PLACED_LEFT_OUT), reports(LEFT_OUT_VIEW))
    for conversation in (Conversation(store, store.start(PERSONA)), None):
        answer = natively(native, audit, conversation)
        assert answer.text == "42", answer.text
        assert audit.log.records()[-1]["aggregate_tables"] == ["group_totals_left_out"]
    assert native.handed == [frozenset({"group_totals_left_out"})] * 2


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
    assert ran(asked(TOTALS.question, (TOTALS.id,), as_persona, audit, None)) == []
    later = Native(said(PLACED_TOTALS))
    natively(later, audit)
    assert later.handed == [frozenset()]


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
    one = copy.deepcopy(aggregates)
    totals = one["products"]["group-totals"]
    totals["tables"] = [t for t in totals["tables"] if t["name"] == "group_totals"]
    return one


@pytest.mark.parametrize("kind", sorted(SECOND))
def test_a_persona_with_one_aggregate_table_is_withheld_only_outside_its_references(
    kind: str, audit: Audit, aggregates: dict[str, Any]
) -> None:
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


# sqlglot reads a comma- or CROSS-joined path named like its alias as a column; BigQuery, a table.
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
    handed = (("p", "d", "t"),)
    text = "SELECT * FROM `p.d.t`"
    resolved = Sql(text, handed)
    assert not minimum_group.native_outside((resolved, Result(True)), handed)
    assert minimum_group.native_outside((Sql(text), Result(True)), handed)
    assert minimum_group.native_outside((Sql(text),), handed)
    for other in (("p", "d", "u"), ("q", "d", "t"), ("p", "e", "t"), ("p", "D", "t")):
        assert minimum_group.native_outside((Sql(text, (*handed, other)),), handed)
    assert minimum_group.native_outside((Sql("SELECT * FROM `p.d.u`", handed),), handed)
    empty = Sql("SELECT 1 AS one", ())
    assert minimum_group.native_outside((empty, Result(True)), handed)
    assert minimum_group.native_outside((empty, resolved, Result(True)), handed)
    assert not minimum_group.native_outside((empty, Result(False)), handed)
    assert not minimum_group.native_outside((empty, Result(False), resolved, Result(True)), handed)
    assert minimum_group.native_outside(cast(Any, [object()]), handed)
    assert minimum_group.native_outside(cast(Any, None), handed)


def test_a_cte_is_in_scope_only_for_a_single_name_of_its_exact_case() -> None:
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
    assert resolved(ran((source,), (TOTALS_VIEW,))) == (TOTALS_VIEW,)
    assert resolved(ran((source,), (TOTALS_VIEW,)), frozenset({source})) == (TOTALS_VIEW, source)
    assert resolved(ran((CACHED,)), frozenset({CACHED})) == (CACHED,)
    assert resolved(ran()) == ()
    assert resolved(ran((TOTALS_VIEW,), user=ACCOUNT)) == (TOTALS_VIEW,)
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
    probes: list[str] = []

    def kept(sql: str) -> DryRun:
        probes.append(sql)
        return ran((source,))

    native_mode.resolution(sql, kept, handed, ACCOUNT)
    assert probes == [sql, "SELECT COUNT(*) FROM `p`.`intermediate`.`payments`"]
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


HIDDEN = {
    "cte-same-name": "with group_totals as (select amount_at_constant_rates from group_totals)"
    " select count(*) as total from group_totals",
    "query-table": "select count(*) as total from query_table('group_totals')",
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


def test_a_bigquery_run_counts_by_its_placed_table() -> None:
    mine = frozenset({"group_totals", "group_totals_left_out"})
    placed = "SELECT SUM(figures) AS figures FROM `proj-x.ds_agg.group_totals` AS group_totals"
    record = {
        "asker": {"session": "s1", "persona": PERSONA},
        "runs": [{"query": {"text": placed}, "engine": "bigquery"}],
    }
    assert minimum_group.persona_reads([record], PERSONA, mine) == {"group_totals"}
