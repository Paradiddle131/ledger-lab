"""Detection rules (`operations/detections.yaml`) run on DuckDB over an audit log.

`detect(log, since)` returns each rule's hits, by title. A rule's `query` reads the view
`audit`, one row per record with the `FIELDS` below, and `$since`, the window's start."""

from pathlib import Path
from typing import Any

import duckdb
import yaml

RULES = Path(__file__).with_name("detections.yaml")
# Records lack the fields of other kinds; naming them reads each as null.
FIELDS = {"seq": "BIGINT", "at": "VARCHAR", "kind": "VARCHAR", "agent": "VARCHAR"}
FIELDS |= {"approver": "VARCHAR", "decision": "VARCHAR"}


def rules() -> list[dict[str, Any]]:
    return yaml.safe_load(RULES.read_text(encoding="utf-8"))


def detect(log: Path, since: str) -> dict[str, list[dict[str, Any]]]:
    if not log.is_file() or not log.stat().st_size:
        return {rule["title"]: [] for rule in rules()}
    found = {}
    with duckdb.connect() as db:
        db.read_json(str(log), format="newline_delimited", columns=FIELDS).create_view("audit")
        for rule in rules():
            result = db.execute(rule["query"], {"since": since})
            names = [c[0] for c in result.description or []]
            found[rule["title"]] = [dict(zip(names, row, strict=True)) for row in result.fetchall()]
    return found
