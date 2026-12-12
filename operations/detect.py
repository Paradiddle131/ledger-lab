"""Detection rules (`operations/detections.yaml`) run on DuckDB over an audit log.

`detect(log, after)` returns each rule's hits, by title. A rule's `query` reads the view `audit`,
one row per record with the `FIELDS` below, and `$after`, the last position already read: the
window goes by the chain's order, because an approval's time is the signer's to claim."""

from pathlib import Path
from typing import Any

import duckdb
import yaml

RULES = Path(__file__).with_name("detections.yaml")
# Records lack the fields of other kinds; naming them reads each as null.
FIELDS = {"seq": "BIGINT", "kind": "VARCHAR", "agent": "VARCHAR"}
FIELDS |= {"approver": "VARCHAR", "decision": "VARCHAR"}


def rules() -> list[dict[str, Any]]:
    return yaml.safe_load(RULES.read_text(encoding="utf-8"))


def titles() -> list[str]:
    return [rule["title"] for rule in rules()]


def detect(log: Path, after: int = -1) -> dict[str, list[dict[str, Any]]]:
    if not log.is_file() or not log.stat().st_size:
        return {rule["title"]: [] for rule in rules()}
    found = {}
    with duckdb.connect() as db:
        db.read_json(str(log), format="newline_delimited", columns=FIELDS).create_view("audit")
        for rule in rules():
            result = db.execute(rule["query"], {"after": after})
            names = [c[0] for c in result.description or []]
            found[rule["title"]] = [dict(zip(names, row, strict=True)) for row in result.fetchall()]
    return found
