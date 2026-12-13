"""Load eval runs' audit records and verdicts into the `audit_log` dataset by batch load jobs.

`python -m agent.audit_load <run folder>...`, or `--kept <run id>...` to read kept runs back first.
A row is a copy, keyed by its digest, so a reload after a resume adds only new records."""

import argparse
import json
import os
import sys
import tempfile
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any

from agent.audit import canonical, read_log, verify_chain
from agent.evals import keep
from ingest.load import LoadError, Runner, _query, bq, call, lab, run_tool

DATASET = "audit_log"
RECORDS = "records"
SCORES = "scores"
TABLES: dict[str, tuple[tuple[str, str], ...]] = {
    RECORDS: (
        ("run", "STRING"),
        ("log", "STRING"),
        ("seq", "INT64"),
        ("prev", "STRING"),
        ("digest", "STRING"),
        ("kind", "STRING"),
        ("at", "TIMESTAMP"),
        ("persona", "STRING"),
        ("outcome", "STRING"),
        ("reason", "STRING"),
        ("record", "STRING"),
    ),
    SCORES: (
        ("run", "STRING"),
        ("line", "INT64"),
        ("suite", "STRING"),
        ("case_id", "STRING"),
        ("repeat", "INT64"),
        ("outcome", "STRING"),
        ("verdict", "STRING"),
    ),
}
# A resume renames a cut log's folder, so a record is keyed by its digest, never its path.
KEYS = {RECORDS: ("run", "digest"), SCORES: ("run", "line")}

Row = dict[str, Any]


def persona(record: Mapping[str, Any]) -> str | None:
    """Who the record speaks for: the asker, the requester or the approver."""
    found = record.get("asker") or record.get("requester") or {}
    return found.get("persona") or record.get("approver")


def record_rows(folder: Path) -> list[Row]:
    """One row per record of every log under the run's `audit/`; a broken chain is refused."""
    if not (folder / "manifest.json").is_file():
        raise LoadError(f"{folder.name} is not a run folder: it has no manifest.json")
    rows = []
    audit = folder / "audit"
    for log in sorted(audit.rglob("log.jsonl")):
        records = read_log(log.read_bytes())
        verify_chain(records)
        for r in records:
            rows.append(
                {
                    "run": folder.name,
                    "log": log.relative_to(audit).as_posix(),
                    "seq": r["seq"],
                    "prev": r["prev"],
                    "digest": r["digest"],
                    "kind": r["kind"],
                    "at": r["at"],
                    "persona": persona(r),
                    "outcome": r.get("outcome"),
                    "reason": r.get("reason"),
                    "record": canonical(r).decode(),
                }
            )
    return rows


def score_rows(folder: Path) -> list[Row]:
    found = folder / "verdicts.jsonl"
    lines = found.read_text(encoding="utf-8").splitlines() if found.exists() else []
    rows = []
    for number, line in enumerate(lines, 1):
        v = json.loads(line)
        rows.append(
            {
                "run": folder.name,
                "line": number,
                "suite": v.get("suite"),
                "case_id": v.get("case"),
                "repeat": v.get("repeat"),
                "outcome": v.get("outcome"),
                "verdict": json.dumps(v, sort_keys=True),
            }
        )
    return rows


def new_rows(table: str, rows: Iterable[Row], held: set[tuple[Any, ...]]) -> list[Row]:
    fresh, seen = [], set(held)
    for row in rows:
        if (key := tuple(row[k] for k in KEYS[table])) not in seen:
            seen.add(key)
            fresh.append(row)
    return fresh


class BigQuery:
    """The lab's `audit_log` dataset through `bq`: free metadata, a capped query, load jobs."""

    def __init__(self, env: Mapping[str, str], run: Runner = run_tool) -> None:
        self.project, self.where = lab(env)
        self.run = run

    def tables(self) -> set[str]:
        command = bq(self.project, self.where, "--format=json", "ls", f"{self.project}:{DATASET}")
        answer = call(self.run, f"list {DATASET}", command)
        try:
            return {t["tableReference"]["tableId"] for t in json.loads(answer or "[]")}
        except (json.JSONDecodeError, KeyError, TypeError):
            raise LoadError(f"the list of {DATASET} has an unexpected shape") from None

    def held(self, table: str, runs: Sequence[str]) -> set[tuple[Any, ...]]:
        if table not in self.tables():
            return set()
        keys = ", ".join(KEYS[table])
        names = ", ".join(json.dumps(r) for r in runs)
        sql = f"SELECT {keys} FROM `{self.project}.{DATASET}.{table}` WHERE run IN ({names})"  # noqa: S608
        found = _query(self.project, self.where, sql, self.run)
        types = dict(TABLES[table])
        return {
            tuple(int(r[k]) if types[k] == "INT64" else r[k] for k in KEYS[table]) for r in found
        }

    def append(self, table: str, rows: Sequence[Row]) -> None:
        schema = ",".join(f"{name}:{kind}" for name, kind in TABLES[table])
        with tempfile.TemporaryDirectory() as scratch:
            data = Path(scratch) / f"{table}.jsonl"
            data.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
            command = bq(
                self.project,
                self.where,
                "--quiet",
                "load",
                "--source_format=NEWLINE_DELIMITED_JSON",
                "--max_bad_records=0",
                f"{self.project}:{DATASET}.{table}",
                str(data),
                schema,
            )
            call(self.run, f"load {DATASET}.{table}", command)


def load(folders: Sequence[Path], warehouse: Any) -> dict[str, int]:
    """Append the folders' rows the tables lack; the count added per table."""
    runs = sorted({f.name for f in folders})
    built = {
        RECORDS: [r for f in folders for r in record_rows(f)],
        SCORES: [r for f in folders for r in score_rows(f)],
    }
    added = {}
    for table, rows in built.items():
        fresh = new_rows(table, rows, warehouse.held(table, runs))
        if fresh:
            warehouse.append(table, fresh)
        added[table] = len(fresh)
    return added


def main(argv: Sequence[str]) -> int:
    parser = argparse.ArgumentParser(description="load eval runs into the audit_log dataset")
    parser.add_argument("runs", nargs="+", help="run folders, or run ids with --kept")
    parser.add_argument("--kept", action="store_true", help="read the runs back from the bucket")
    args = parser.parse_args(argv)
    try:
        with tempfile.TemporaryDirectory() as scratch:
            folders = (
                [keep.fetch(r, Path(scratch), os.environ) for r in args.runs]
                if args.kept
                else [Path(r) for r in args.runs]
            )
            added = load(folders, BigQuery(os.environ))
    except (LoadError, keep.KeepError, ValueError) as error:
        print(f"audit_load: {error}", file=sys.stderr)
        return 1
    print(", ".join(f"{DATASET}.{t}: {n} rows added" for t, n in added.items()))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
