"""Every verified query the tool policy lets a persona run, on tables its database holds, runs
there: no query reads a column the persona's purposes (`access/purposes.yaml`) leave out of a table
they give it.

The policy (`agent/policy/tools.cedar`) decides which persona may run a metric's query, not which
metric; a query on a table the persona's database lacks is refused by the warehouse, so only the
queries whose every table the database holds are run here. Each persona of the catalogue is asked of
the policy for each query's metric; the queries run on the persona's local engine database, built
from the committed samples.
"""

from collections.abc import Callable

import duckdb
import pytest
import sqlglot
from conftest import load_access
from sqlglot import exp

from agent.ask import load_context, run_metric_query
from agent.model import Citation, VerifiedQuery
from agent.policy.tools import Entity, authorize

PERSONAS = sorted(persona["id"] for persona in load_access()["personas"])


def tables_read(query: VerifiedQuery) -> set[str]:
    """The tables a verified query reads, its own CTEs left out."""
    tree = sqlglot.parse_one(query.sql, read="duckdb")
    ctes = {cte.alias_or_name.casefold() for cte in tree.find_all(exp.CTE)}
    return {table.name.casefold() for table in tree.find_all(exp.Table)} - ctes


def tables_held(connection: duckdb.DuckDBPyConnection) -> set[str]:
    rows = connection.execute(
        "select table_name from information_schema.tables where table_catalog = current_database()"
    ).fetchall()
    return {name.casefold() for (name,) in rows}


def allowed(persona: str, query: VerifiedQuery) -> bool:
    decision = authorize(
        Entity("Persona", persona),
        "run_metric_query",
        Entity("Metric", query.metric),
        {"session": "session-1"},
    )
    return decision.allowed


@pytest.mark.parametrize("who", PERSONAS)
def test_every_allowed_query_on_tables_the_persona_holds_runs_on_its_database(
    who: str, as_persona: Callable[[str], duckdb.DuckDBPyConnection]
) -> None:
    queries = [query for query in load_context().values() if allowed(who, query)]
    if not queries:
        pytest.skip(f"the policy allows {who} no metric")
    connection = as_persona(who)
    held = tables_held(connection)
    runnable = [query for query in queries if tables_read(query) <= held]
    assert runnable, f"{who} holds the tables of none of the queries the policy allows it"
    failing = {
        query.id: str(result)
        for query in runnable
        if not isinstance(result := run_metric_query(connection, query), Citation)
    }
    assert not failing, failing
