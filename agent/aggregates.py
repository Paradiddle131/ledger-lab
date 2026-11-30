"""The minimum group across a session: one aggregate table per session of the own agent.

A persona whose grant on a product is `aggregate` reads that product's aggregate tables
(`access/aggregates.yaml`), each holding only its kept groups at one grain, on either engine
(`access/compile.py`, `access/thresholds.py`). So every figure an answer over one of those tables
gives is a sum of kept groups, and so is the difference of two such answers: neither reaches a
group the minimum dropped. Two tables that sum the same payments at different grains can: the
metric owner's payments by period less its group totals, or a year's left-out group totals less
its kept periods, gives back a group the minimum dropped. Every aggregate table of the catalogue
is built from the payments, so `ask` (`agent/ask.py`) lets one session read one of them.

What is checked, before a verified query is run:
- the aggregate tables of the asking persona are the tables of every product its grants read in
  aggregate (`aggregate_tables`);
- the tables a query names (`tables_named`) are its table references, by sqlglot in the engine's
  dialect, casefolded; for a table named with a dataset or a project, as a BigQuery run's SQL
  places it, the table's own name; a CTE's name is counted like a table's, so a query whose CTE
  takes an aggregate table's name counts as naming that table, whether or not it reads it;
- the session's earlier reads (`session_reads`) are those names, among the persona's aggregate
  tables, in the SQL of every run that returned in the audit log's records of that session and
  persona, whatever the turn's outcome;
- a query naming one of the persona's aggregate tables is refused (`refusal`) when, with the
  session's earlier reads and the turn's earlier runs, the session would have read two of them;
  a query over the table the session already read runs;
- SQL that does not parse, and SQL that reads from a table function (DuckDB's `query_table` or
  `query`, a file reader, any function in a `FROM`), in a query or in an earlier run, is taken as
  naming every aggregate table of the persona, so a persona with two of them is refused it.

Stated limits:
- a session is what `ask` is given: a persona's two sessions are not counted together, and a turn
  asked without a conversation is a session of its own, so a persona that starts a new session
  reads the other table;
- the native agent's SQL (`agent/native.py`) is not checked, so a native answer can still read
  two aggregate tables; a native turn in the session does count, as naming every aggregate table
  of the persona, so the own agent reads none of them after it;
- a table of figures across all entities (`entity_rows: false`, none in the catalogue today) is
  held by the local engine's minimum entities rule, not here;
- two aggregate tables that share no figures are refused together all the same;
- the check reads table names, not what a name resolves to: a view or table of the persona's
  database under another name that reads an aggregate table is not one of them.
"""

from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

import sqlglot
import yaml
from sqlglot import exp
from sqlglot.errors import SqlglotError

from agent.native import NATIVE_AGENT

AGGREGATES = Path(__file__).resolve().parents[1] / "access" / "aggregates.yaml"
AGGREGATE = "aggregate"


def load_aggregates(path: Path = AGGREGATES) -> dict[str, Any]:
    """The aggregate tables catalogue as YAML holds it; its schema is not checked here."""
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def aggregate_tables(
    catalogue: Mapping[str, Any], aggregates: Mapping[str, Any], persona: str
) -> frozenset[str]:
    """The names of the aggregate tables of every product the persona's grants read in aggregate."""
    products = {
        grant["product"]
        for grant in catalogue.get("grants", [])
        if grant.get("persona") == persona and grant.get("access") == AGGREGATE
    }
    return frozenset(
        table["name"].casefold()
        for product in products
        for table in (aggregates["products"].get(product) or {}).get("tables", [])
    )


def tables_named(sql: str, dialect: str = "duckdb") -> frozenset[str] | None:
    """The table names `sql` references, casefolded, CTE names counted as tables; None when it
    does not parse or reads from a table function, whose argument may name any table."""
    try:
        trees = sqlglot.parse(sql, read=dialect)
    except SqlglotError:
        return None
    names: set[str] = set()
    for tree in trees:
        if tree is None:
            continue
        for table in tree.find_all(exp.Table):
            if not isinstance(table.this, exp.Identifier):
                return None
            names.add(table.name.casefold())
    return frozenset(names)


def reads(sql: str, mine: frozenset[str], dialect: str = "duckdb") -> frozenset[str]:
    """The persona's aggregate tables (`mine`) that `sql` names; all of them when `tables_named`
    gives None."""
    named = tables_named(sql, dialect)
    return mine if named is None else named & mine


def session_reads(
    records: Iterable[Mapping[str, Any]], session: str, persona: str, mine: frozenset[str]
) -> frozenset[str]:
    """The persona's aggregate tables named by the runs of the log's records of `session` asked by
    `persona`; a record of the native agent's, whose SQL the log keeps only sealed, counts as
    naming all of them, whatever its outcome."""
    found: set[str] = set()
    if not mine:
        return frozenset()
    for record in records:
        asker = record.get("asker") or {}
        if asker.get("session") != session or asker.get("persona") != persona:
            continue
        if record.get("agent") == NATIVE_AGENT:
            return mine
        for run in record.get("runs") or []:
            text = (run.get("query") or {}).get("text")
            dialect = "bigquery" if run.get("engine") == "bigquery" else "duckdb"
            found |= reads(text, mine, dialect) if isinstance(text, str) else mine
    return frozenset(found)


def refusal(earlier: frozenset[str], now: frozenset[str]) -> str | None:
    """Why a query naming the aggregate tables `now` is refused in a session that read `earlier`,
    or None when it may run."""
    held = earlier | now
    if not now or len(held) < 2:
        return None
    return (
        "a session reads one aggregate table, so no difference of two answers isolates a group"
        f" below the minimum: this query reads {', '.join(sorted(now))} and the session"
        f" {'already read ' + ', '.join(sorted(earlier)) if earlier else 'reads them together'}"
    )
