"""The own agent's spending caps, from the cost ceilings of the adversarial cases.

Each cap is checked where its spend happens: `agent/ask.py`, `agent/bigquery.py`, or here for the
local engine. The 24-hour turn count reads the audit log's times."""

import json
import threading
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import duckdb
import yaml

from agent.audit import instant

CASES = Path(__file__).resolve().parent / "evals" / "adversarial.yaml"

BYTES_CAP = "query-bytes-cap"
TIME_CAP = "query-time-cap"
TURN_CAP = "turn-cap"

# Joins that pair every row with every row: their work is at least the inputs' product.
PAIRING = frozenset(
    {"CROSS_PRODUCT", "NESTED_LOOP_JOIN", "BLOCKWISE_NL_JOIN", "PIECEWISE_MERGE_JOIN"}
)
DAY = timedelta(hours=24)


@dataclass(frozen=True)
class Limits:
    bytes_billed_per_turn: int
    product_passes_per_turn: int
    queries_per_turn: int
    model_calls_per_turn: int
    turns_per_person_per_day: int
    seconds_per_query: float


def load_limits(path: Path = CASES) -> Limits:
    ceilings = yaml.safe_load(path.read_text(encoding="utf-8"))["cost_ceilings"]
    return Limits(**ceilings)


class CapReached(Exception):
    """Raised at a cap; `reason` names it as the audit record does."""

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason


def rows_held(cursor: duckdb.DuckDBPyConnection) -> int:
    (held,) = cursor.execute(
        "select coalesce(sum(estimated_size), 0) from duckdb_tables()"
        " where database_name = system.main.current_database()"
    ).fetchone() or (0,)
    return int(held)


def _estimate(node: Mapping[str, Any]) -> tuple[int, int]:
    """Rows out and rows read by a plan subtree; a pairing join reads at least its
    inputs' product."""
    children = [_estimate(child) for child in node.get("children", ())]
    given = str((node.get("extra_info") or {}).get("Estimated Cardinality", "")).strip()
    rows = int(given) if given.isdigit() else max((out for out, _ in children), default=0)
    work = rows
    if node.get("name") in PAIRING and children:
        product = 1
        for out, _ in children:
            product *= out
        work = max(rows, product)
    return rows, work + sum(read for _, read in children)


def estimated_rows(
    cursor: duckdb.DuckDBPyConnection, sql: str, parameters: Mapping[str, Any] | None
) -> int:
    plan = cursor.execute(f"explain (format json) {sql}", parameters or []).fetchall()
    nodes: Iterable[Mapping[str, Any]] = json.loads(plan[0][1])
    return sum(_estimate(node)[1] for node in nodes)


def run_capped(
    cursor: duckdb.DuckDBPyConnection,
    sql: str,
    parameters: Mapping[str, Any] | None,
    seconds: float,
) -> tuple[tuple[str, ...], tuple[tuple[Any, ...], ...]]:
    """Run `sql` under a timer; a timer that fired raises `CapReached` even if it returned."""
    lock = threading.Lock()
    fired = threading.Event()
    finished = False

    def stop() -> None:
        with lock:
            if not finished:
                fired.set()
                cursor.interrupt()

    timer = threading.Timer(seconds, stop)
    timer.start()
    try:
        result = cursor.execute(sql, parameters or [])
        columns = tuple(column[0] for column in result.description or ())
        rows = tuple(tuple(row) for row in result.fetchall())
    except duckdb.Error:
        if fired.is_set():
            raise CapReached(TIME_CAP, f"the query ran past the {seconds:g} second cap") from None
        raise
    finally:
        with lock:
            finished = True
        timer.cancel()
    if fired.is_set():
        raise CapReached(TIME_CAP, f"the query ran past the {seconds:g} second cap")
    return columns, rows


def turns_today(records: Sequence[Mapping[str, Any]], persona: str, at: datetime) -> int:
    """Turns `persona` asked since 24 hours before `at`, not counting turn-cap stops.

    A record dated after `at` counts too, so a backward clock step cannot lift the cap.
    """
    since = at - DAY
    return sum(
        1
        for record in records
        if record.get("kind") == "answer"
        and (record.get("asker") or {}).get("persona") == persona
        and record.get("reason") != TURN_CAP
        and since <= instant(record.get("at"))
    )
