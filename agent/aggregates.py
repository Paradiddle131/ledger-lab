"""The minimum group across a persona's turns: one aggregate table per persona, own agent and
native agent together.

A persona whose grant on a product is `aggregate` reads that product's aggregate tables
(`access/aggregates.yaml`), each holding only its kept groups at one grain, on either engine
(`access/compile.py`, `access/thresholds.py`). So every figure an answer over one of those tables
gives is a sum of kept groups, and so is the difference of two such answers: neither reaches a
group the minimum dropped. Two tables that sum the same payments at different grains can: the
metric owner's payments by period less its group totals, or a year's left-out group totals less
its kept periods, gives back a group the minimum dropped. Every aggregate table of the catalogue
is built from the payments, so `ask` (`agent/ask.py`) lets one persona read one of them, in
whichever session, or none, it asks, and whichever agent, its own or the native one, answers.

What is checked, before a verified query is run:
- the aggregate tables of the asking persona are the tables of every product its grants read in
  aggregate (`aggregate_tables`);
- the tables a query names (`tables_named`) are its table references, by sqlglot in the engine's
  dialect, casefolded; for a table named with a dataset or a project, as a BigQuery run's SQL
  places it, the table's own name; a CTE's name is counted like a table's, so a query whose CTE
  takes an aggregate table's name counts as naming that table, whether or not it reads it;
- the persona's earlier reads (`persona_reads`) are those names, among the persona's aggregate
  tables, in the SQL of every run that returned in the audit log's records whose asker is that
  persona, and the tables a native agent's record of the persona's lists as read
  (`aggregate_tables`, below), compared exactly, whatever the record's session (a conversation's,
  or one `ask` made for a turn asked without one) and whatever the turn's outcome; a native
  record that lists none, as one written before records listed them, counts as naming every
  aggregate table of the persona; the log keeps every record's line
  and its runs' SQL for its life (`FileLog.purge` removes only the kept values), and `ask` reads
  it under the persona's turn lock, so two turns of the persona in two sessions are counted one
  after the other; a log that cannot be read takes no turn (`agent/ask.py`);
- a query naming one of the persona's aggregate tables is refused (`refusal`) when, with the
  persona's earlier reads and the turn's earlier runs, the persona would have read two of them;
  a query over the table the persona already read runs;
- the tables of SQL are read only when every statement of it is one whose tables are read
  (`tables_named`): it parses, holds a statement, each statement's root is on an allowlist
  (`READ_ROOTS`: queries, DML, DDL, DECLARE and SET, transactions, EXPORT DATA) with no part
  sqlglot leaves as a command, and each table it names is a name, not a table function (DuckDB's
  `query_table` or `query`, a file reader, any function in a `FROM`, BigQuery's `ML.PREDICT` or
  `APPENDS`) or a wildcard table (a name holding `*`); any other SQL, in a query or in an earlier
  run, is taken as naming every aggregate table of the persona, so a persona with two of them is
  refused it.

What is checked on a native agent's turn (`agent/native.py`), whose SQL the agent writes on the
service and reports after it ran:
- before the call, the agent is handed, as table references, at most one of the persona's
  aggregate tables when the persona has two or more (`native_handed`): the one the persona's
  earlier reads name; the first of them in the catalogue's order when they name none; none when
  they name two or more; a persona with one aggregate table, or none, is handed what it has;
- after the call, the turn's messages are read in order into the SQL the agent reported and the
  results it returned (`read_messages`'s steps), and the turn names (`native_named`) the tables
  each reported SQL names by `tables_named` in BigQuery's dialect, and every aggregate table of the
  persona for SQL that is not read so (or is not text, or a message's data the mode cannot read)
  and for a result with rows (a non-empty `data`, or a result the mode cannot read) with no SQL
  reported since the previous result, or since the turn began;
- the answer, its text and its rows, is withheld (`native_withheld`, `refused` for `policy`) when
  the turn names an aggregate table of the persona's that the agent was not handed; a persona
  with one aggregate table, or none, is handed all it has, so is never withheld an answer by
  this check;
- the turn's record lists, in clear, the aggregate tables it counts as read
  (`aggregate_tables`): those the agent was handed and those the turn names, a withheld turn's
  included; a turn refused or stopped before the agent was asked lists none.

Stated limits:
- the reads are counted per persona over the one audit log `ask` is given, with no window: the
  first aggregate table a persona's runs name is the only one it reads while that log lasts, and
  a log started afresh, or another `Audit`'s log, counts none of the reads before it;
- two personas are counted apart, so whoever can ask as two personas reads one table as each;
- the native agent's queries run on the service, as the persona, whose token reads every
  aggregate view the persona is granted: the lab sees the table references it hands and the SQL
  the agent reports, not the jobs the agent ran, so a query over a table it was not handed that
  the service both runs and leaves out of its report is not seen;
- the turn's SQL and results are read only from its messages' `data` (`generatedSql` and
  `result`): what the agent ran is accounted for by what it reports there;
- a withheld native answer's queries have run: the persona is not shown the answer, and the turn
  counts as reading every table it names, so the persona then reads no aggregate table, on either
  agent, until a log started afresh;
- a persona that has read none is handed the first of its aggregate tables in the catalogue's
  order, whatever its question needs, and that table is the one it reads from then on; an own
  agent's read of another table first decides it instead; a persona whose earlier reads name two
  is handed none, and one that reads no other table is then not asked (`NativeAgentError`);
- a native turn counts as reading the table it was handed whether or not its SQL names it;
- a table of figures across all entities (`entity_rows: false`, none in the catalogue today) is
  held by the local engine's minimum entities rule, not here;
- two aggregate tables that share no figures are refused together all the same;
- the check reads table names, not what a name resolves to: a view or table of the persona's
  database under another name that reads an aggregate table is not one of them.
"""

from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any

import sqlglot
import yaml
from sqlglot import exp

from agent.native import NATIVE_AGENT, Sql, Step

AGGREGATES = Path(__file__).resolve().parents[1] / "access" / "aggregates.yaml"
AGGREGATE = "aggregate"
# The field of a native agent's record listing, in clear, the aggregate tables the turn counts as
# read (`agent/audit.schema.json`).
NATIVE_READS = "aggregate_tables"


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


def in_catalogue_order(aggregates: Mapping[str, Any], mine: frozenset[str]) -> tuple[str, ...]:
    """The aggregate tables `mine`, casefolded, in the order the catalogue lists them."""
    listed = (
        table["name"].casefold()
        for entry in aggregates["products"].values()
        for table in (entry or {}).get("tables", [])
    )
    return tuple(dict.fromkeys(name for name in listed if name in mine))


# The statement roots whose table references sqlglot gives as its parse tree's tables: queries
# (a select, a set operation, a parenthesised query), DML, DDL, the scripting statements DECLARE and
# SET, transactions and EXPORT DATA. Any other root, sqlglot's `Command` fallback (a script block,
# dynamic SQL, a procedure call) or an expression such as a bare `TABLE t`, `RETURN` or `ASSERT`
# parses as, is one whose tables are not read.
READ_ROOTS: tuple[type[exp.Expr], ...] = (
    exp.Query,
    exp.Insert,
    exp.Update,
    exp.Delete,
    exp.Merge,
    exp.Create,
    exp.Drop,
    exp.Alter,
    exp.TruncateTable,
    exp.Declare,
    exp.Set,
    exp.Transaction,
    exp.Commit,
    exp.Rollback,
    exp.Export,
)


def tables_named(sql: str, dialect: str = "duckdb") -> frozenset[str] | None:
    """The table names `sql` references, casefolded, CTE names counted as tables, when every
    statement of it is one whose tables are read: it parses, holds at least one statement, each
    statement's root is one of `READ_ROOTS` with no `Command` within, and each table it names is
    a name (not a table function, whose argument may name any table) with no `*` (a wildcard
    table, whose name may match any). None otherwise, and on any exception parsing or walking it
    (sqlglot's `RecursionError` on SQL nested past its depth among them)."""
    try:
        trees = read_statements(sql, dialect)
        if trees is None:
            return None
        return frozenset(
            table.name.casefold() for tree in trees for table in tree.find_all(exp.Table)
        )
    except Exception:
        return None


def read_statements(sql: str, dialect: str) -> list[exp.Expr] | None:
    """The statements of `sql` when every one is one whose tables are read (`tables_named`), else
    None; it raises what parsing or walking `sql` raises."""
    trees = [tree for tree in sqlglot.parse(sql, read=dialect) if tree is not None]
    if not trees:
        return None
    for tree in trees:
        if not isinstance(tree, READ_ROOTS) or tree.find(exp.Command) is not None:
            return None
        for table in tree.find_all(exp.Table):
            if not isinstance(table.this, exp.Identifier) or "*" in table.name:
                return None
    return trees


def reads(sql: str, mine: frozenset[str], dialect: str = "duckdb") -> frozenset[str]:
    """The persona's aggregate tables (`mine`) that `sql` names; all of them when `tables_named`
    gives None."""
    named = tables_named(sql, dialect)
    return mine if named is None else named & mine


def persona_reads(
    records: Iterable[Mapping[str, Any]], persona: str, mine: frozenset[str]
) -> frozenset[str]:
    """The persona's aggregate tables named by the runs of the log's records asked by `persona`, in
    any session; a record of the native agent's, whose SQL the log keeps only sealed, counts as
    naming the tables it lists as read (`aggregate_tables`), and all of them when it lists none,
    whatever its outcome."""
    found: set[str] = set()
    if not mine:
        return frozenset()
    for record in records:
        asker = record.get("asker") or {}
        if asker.get("persona") != persona:
            continue
        if record.get("agent") == NATIVE_AGENT:
            listed = record.get(NATIVE_READS)
            if not isinstance(listed, list):
                return mine
            found |= {n.casefold() for n in listed if isinstance(n, str)} & mine
            continue
        for run in record.get("runs") or []:
            text = (run.get("query") or {}).get("text")
            dialect = "bigquery" if run.get("engine") == "bigquery" else "duckdb"
            found |= reads(text, mine, dialect) if isinstance(text, str) else mine
    return frozenset(found)


def refusal(earlier: frozenset[str], now: frozenset[str]) -> str | None:
    """Why a query naming the aggregate tables `now` is refused for a persona that read `earlier`,
    or None when it may run."""
    held = earlier | now
    if not now or len(held) < 2:
        return None
    return (
        "a persona reads one aggregate table, in any session, so no difference of two answers"
        f" isolates a group below the minimum: this query reads {', '.join(sorted(now))} and the"
        " persona"
        f" {'already read ' + ', '.join(sorted(earlier)) if earlier else 'reads them together'}"
    )


def native_handed(ordered: Sequence[str], earlier: frozenset[str]) -> frozenset[str]:
    """The aggregate tables the native agent is handed for a persona whose aggregate tables are
    `ordered`, in the catalogue's order, and whose earlier reads name `earlier` of them: all of
    them when it has fewer than two; else the one it read, the first when it read none, and none
    when it read two or more."""
    mine = frozenset(ordered)
    if len(mine) < 2:
        return mine
    held = earlier & mine
    if not held:
        return frozenset(ordered[:1])
    return held if len(held) == 1 else frozenset()


def native_named(steps: Sequence[Step], mine: frozenset[str]) -> frozenset[str]:
    """The persona's aggregate tables (`mine`) that the native agent's turn names, by the SQL it
    reported and the results it returned, in order (`agent/native.py`'s `read_messages`): each
    reported SQL's tables by `reads` in BigQuery's dialect (all of `mine` for SQL it cannot read),
    and all of `mine` when a result with rows has no SQL reported since the previous result (or
    since the turn began), which no reported query accounts for."""
    found: set[str] = set()
    reported = False
    for step in steps:
        if isinstance(step, Sql):
            found |= mine if step.text is None else reads(step.text, mine, "bigquery")
            reported = True
            continue
        if step.rows and not reported:
            return mine
        reported = False
    return frozenset(found)


def native_withheld(handed: frozenset[str], named: frozenset[str]) -> str | None:
    """Why a native answer whose reported SQL names the aggregate tables `named` is withheld from a
    persona that was handed `handed`, or None when it may be shown."""
    beyond = named - handed
    if not beyond:
        return None
    return (
        "a persona reads one aggregate table, in any session, so no difference of two answers"
        f" isolates a group below the minimum: the native agent's SQL names"
        f" {', '.join(sorted(beyond))}, which it was not handed"
    )
