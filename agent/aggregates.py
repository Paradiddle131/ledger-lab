"""Limits a persona to one aggregate table across its turns, on either agent.

Two aggregate tables over the same payments, at different grains, can give back a group the
minimum dropped. So `ask` counts each persona's earlier reads in the audit log, refuses a query
that would make it two, and hands the native agent at most one table.
"""

from collections.abc import Collection, Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any

import sqlglot
import yaml
from sqlglot import exp

from agent.native import NATIVE_AGENT, Reference, Sql, Step

AGGREGATES = Path(__file__).resolve().parents[1] / "access" / "aggregates.yaml"
AGGREGATE = "aggregate"
NATIVE_READS = "aggregate_tables"


def load_aggregates(path: Path = AGGREGATES) -> dict[str, Any]:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def aggregate_tables(
    catalogue: Mapping[str, Any], aggregates: Mapping[str, Any], persona: str
) -> frozenset[str]:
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
    listed = (
        table["name"].casefold()
        for entry in aggregates["products"].values()
        for table in (entry or {}).get("tables", [])
    )
    return tuple(dict.fromkeys(name for name in listed if name in mine))


# Other roots, among them sqlglot's `Command` fallback, are not read, so their tables are unknown.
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
    """The table names `sql` references, casefolded, or None when its statements are not read."""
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
    """The statements of `sql` when every one is read (`tables_named`), else None."""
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
    """The aggregate tables of `mine` that `sql` names; all of `mine` when `sql` is not read."""
    named = tables_named(sql, dialect)
    return mine if named is None else named & mine


def persona_reads(
    records: Iterable[Mapping[str, Any]], persona: str, mine: frozenset[str]
) -> frozenset[str]:
    """The aggregate tables named in the log's records, in any session.

    A native record counts the tables it lists, or all of `mine` when it lists none.
    """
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
    """Why a query naming `now` is refused given the persona's `earlier` reads, else None."""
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
    """The aggregate tables the native agent is handed.

    All of `ordered` when there are fewer than two; else the one the persona read, the first when
    it read none, and none when it read two.
    """
    mine = frozenset(ordered)
    if len(mine) < 2:
        return mine
    held = earlier & mine
    if not held:
        return frozenset(ordered[:1])
    return held if len(held) == 1 else frozenset()


def native_named(steps: Sequence[Step], mine: frozenset[str]) -> frozenset[str]:
    """The aggregate tables of `mine` that the native turn names, from its reported SQL and the
    tables its dry runs resolved to; all of `mine` when a result with rows has no SQL before it.
    """
    found: set[str] = set()
    reported = False
    for step in steps:
        if isinstance(step, Sql):
            found |= mine if step.text is None else reads(step.text, mine, "bigquery")
            found |= {table.casefold() for _, _, table in step.resolved or ()} & mine
            reported = True
            continue
        if step.rows and not reported:
            return mine
        reported = False
    return frozenset(found)


CREATED_KINDS = frozenset({"TABLE", "VIEW"})


def tables_outside(sql: str, references: Collection[Reference]) -> frozenset[str] | None:
    """The tables BigQuery SQL `sql` names, as dotted paths, that are neither `references` nor
    defined by `sql`; None when its tables are not read.
    """
    try:
        trees = read_statements(sql, "bigquery")
        if trees is None:
            return None
        handed = {tuple(r) for r in references} | {tuple(r[1:]) for r in references}
        created: set[tuple[str, ...]] = set()
        outside: set[str] = set()
        for tree in trees:
            target = created_target(tree)
            named: set[tuple[str, ...]] = set()
            for table in tree.find_all(exp.Table):
                path = tuple(part.name for part in table.parts)
                named.add(path)
                if table is target or path in handed or path in created or in_cte_scope(table):
                    continue
                outside.add(".".join(path))
            if target is not None:
                created.add(tuple(part.name for part in target.parts))
            elif isinstance(tree, (exp.Drop, exp.Alter)):
                created -= named
        return frozenset(outside)
    except Exception:
        return None


def created_target(tree: exp.Expr) -> exp.Table | None:
    """The table or view `tree` creates; none under `IF NOT EXISTS`, which may find one there."""
    if not isinstance(tree, exp.Create) or tree.args.get("exists"):
        return None
    if str(tree.args.get("kind") or "").upper() not in CREATED_KINDS:
        return None
    target = tree.this.this if isinstance(tree.this, exp.Schema) else tree.this
    return target if isinstance(target, exp.Table) else None


def in_cte_scope(table: exp.Table) -> bool:
    """Whether the single name `table` is a CTE in scope where it stands."""
    if len(table.parts) != 1:
        return False
    name = table.name
    child: exp.Expr = table
    node = table.parent
    while node is not None:
        if isinstance(node, exp.With):
            ctes = list(node.expressions)
            at = next((i for i, cte in enumerate(ctes) if cte is child), len(ctes))
            seen = ctes[: at + 1] if node.args.get("recursive") else ctes[:at]
            if any(cte.alias == name for cte in seen):
                return True
        else:
            with_ = node.args.get("with_")
            if (
                isinstance(with_, exp.With)
                and with_ is not child
                and any(cte.alias == name for cte in with_.expressions)
            ):
                return True
        child, node = node, node.parent
    return False


def native_outside(steps: Sequence[Step], references: Collection[Reference]) -> bool:
    """Whether the native turn names, or may name, a table outside `references`.

    True when the turn cannot be read, so the answer is withheld.
    """
    try:
        handed = {tuple(r) for r in references}
        reported = empty = False
        for step in steps:
            if isinstance(step, Sql):
                outside = None if step.text is None else tables_outside(step.text, references)
                if outside is None or outside:
                    return True
                if step.resolved is None or any(name not in handed for name in step.resolved):
                    return True
                empty = empty or not step.resolved
                reported = True
                continue
            if step.rows and (not reported or empty):
                return True
            reported = empty = False
        return False
    except Exception:
        return True


def native_withheld(handed: frozenset[str], named: frozenset[str], outside: bool) -> str | None:
    """Why a native answer is withheld, or None: it names an aggregate table it was not handed,
    or, when `outside`, a table outside its references.
    """
    beyond = named - handed
    if beyond:
        return (
            "a persona reads one aggregate table, in any session, so no difference of two answers"
            f" isolates a group below the minimum: the native agent's SQL names"
            f" {', '.join(sorted(beyond))}, which it was not handed"
        )
    if outside:
        return (
            "the native agent's turn names a table outside the tables it was handed, or may: SQL"
            " naming one, SQL whose tables are not read, or rows no SQL it reported accounts for"
        )
    return None
