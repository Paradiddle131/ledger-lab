"""Load eval runs' audit records and verdicts into the `audit_log` dataset by batch load jobs.

`python -m agent.audit_load <run folder>...`, or `--kept <run id>...` for kept runs.
A row is keyed by its digest, so a reload after a resume adds only new records.
The agent can rewrite the copy: `--check [<run id>...]` rebuilds each run's newest anchor."""

import argparse
import json
import os
import re
import sys
import tempfile
from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any

from agent import anchor
from agent.audit import GENESIS, ChainBroken, canonical, load_record, read_log, verify_chain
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
RUN_ID = re.compile(r"^[0-9]{8}T[0-9]{6}Z-[0-9a-f]{6}$")
# The auditor's question: declined turns between two times, given as TIMESTAMP text.
DECLINES = (
    "SELECT persona, outcome, reason, COUNT(*) AS turns FROM `{project}.audit_log.records`"
    " WHERE kind = 'answer' AND outcome IN ('abstained', 'refused')"
    " AND `at` >= TIMESTAMP(@since) AND `at` < TIMESTAMP(@until)"
    " GROUP BY persona, outcome, reason ORDER BY turns DESC, persona, outcome, reason"
)
# The columns a row repeats from its record; `at` as microseconds, as the check reads it back.
REPEATED = ("seq", "prev", "digest", "kind", "at", "persona", "outcome", "reason")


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
        path = log.relative_to(audit).as_posix()
        rows += [{"run": folder.name, "log": path, **record_row(r)} for r in records]
    return rows


def record_row(r: Mapping[str, Any]) -> Row:
    return {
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


def micros(at: str) -> int:
    moment = datetime.fromisoformat(at.replace("Z", "+00:00"))
    return int(moment.timestamp()) * 1_000_000 + moment.microsecond


def started(run: str) -> int:
    """A run id's start time, in microseconds."""
    return micros(datetime.strptime(run[:16], "%Y%m%dT%H%M%SZ").isoformat() + "Z")


def tampered(rows: Sequence[Row], heads: anchor.Heads, newest: bool = True) -> list[str]:
    """Where one run's rows, as `BigQuery.copy` reads them, no longer rebuild these anchored heads;
    against the newest anchor, every row must also lie on a chain."""
    by_digest = {r["digest"]: r for r in rows}
    found: list[str] = []
    chained: set[str] = set()
    for log, head in sorted(heads.items()):
        chain, digest = [], head["digest"]
        while digest != GENESIS and digest in by_digest and len(chain) <= head["seq"]:
            chain.append(by_digest[digest])
            digest = chain[-1]["prev"]
        chain.reverse()
        chained.update(r["digest"] for r in chain)
        if len(chain) != head["seq"] + 1:
            found.append(f"{log}: {len(chain)} of its {head['seq'] + 1} anchored records")
            continue
        try:
            records = [load_record(r["record"]) for r in chain]
            verify_chain(records)
        except (ChainBroken, ValueError):
            found.append(f"{log}: the rows do not rebuild a valid chain")
            continue
        for row, record in zip(chain, records, strict=True):
            want = {**record_row(record), "at": micros(record["at"])}
            if any(row[k] != want[k] for k in REPEATED):
                found.append(f"{log}: record {record['seq']}: a column differs from its record")
    if newest and (extra := len(rows) - len(chained)):
        found.append(f"{extra} rows on no anchored chain")
    return found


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

    def runs(self) -> list[str]:
        sql = f"SELECT DISTINCT run FROM `{self.project}.{DATASET}.{RECORDS}` ORDER BY run"  # noqa: S608
        return [r["run"] for r in _query(self.project, self.where, sql, self.run)]

    def copy(self, run: str) -> list[Row]:
        """The run's record rows, `at` as microseconds."""
        if not RUN_ID.fullmatch(run):
            raise LoadError("not a run id")
        columns = ", ".join(
            "UNIX_MICROS(`at`) AS `at`" if c == "at" else c for c in (*REPEATED, "record")
        )
        sql = f"SELECT {columns} FROM `{self.project}.{DATASET}.{RECORDS}` WHERE run = '{run}'"  # noqa: S608
        found = _query(self.project, self.where, sql, self.run)
        return [{**r, "seq": int(r["seq"]), "at": int(r["at"])} for r in found]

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


def anchor_and_copy(folder: Path, env: Mapping[str, str]) -> tuple[str, dict[str, int]] | None:
    """Anchor a run's heads, then copy it here, so `--check` holds for every anchored run;
    None outside the lab. Raises `anchor.AnchorError` or `LoadError`."""
    if (head := anchor.anchor(folder, env)) is None:
        return None
    return head, load([folder], BigQuery(env))


def check(runs: Sequence[str], warehouse: Any, env: Mapping[str, str]) -> int:
    """Check each run against every anchor; 1 if any fails or nothing is checked. Unnamed, the
    runs are the table's and the bucket's; a run all of whose rows predate the first anchored run
    cannot be checked, and is named."""
    anchored = [r for r in anchor.runs(env) if RUN_ID.fullmatch(r)]
    named = list(runs) or sorted(set(warehouse.runs()) | set(anchored))
    first = started(anchored[0]) if anchored else 0
    failed = checked = 0
    for run in named:
        try:
            found = list(anchor.anchors(run, env).values())
        except anchor.AnchorError as error:
            rows = [] if runs or run in anchored else warehouse.copy(run)
            before = bool(rows) and all(r["at"] < first for r in rows)
            print(f"{run}: {'before anchoring began' if before else error}")
            failed += not before
            continue
        rows = warehouse.copy(run)
        problems = [p for heads in found[:-1] for p in tampered(rows, heads, newest=False)]
        if problems := problems + tampered(rows, found[-1]):
            failed += 1
            print(f"{run}: " + "; ".join(dict.fromkeys(problems)), file=sys.stderr)
        else:
            checked += 1
            print(f"{run}: rebuilds its {len(found)} anchors")
    return 1 if failed or not checked else 0


def main(argv: Sequence[str]) -> int:
    parser = argparse.ArgumentParser(description="load eval runs into the audit_log dataset")
    parser.add_argument("runs", nargs="*", help="run folders, or run ids with --kept or --check")
    parser.add_argument("--kept", action="store_true", help="read the runs back from the bucket")
    parser.add_argument("--check", action="store_true", help="check the copy against the anchors")
    args = parser.parse_args(argv)
    if args.check:
        try:
            return check(args.runs, BigQuery(os.environ), os.environ)
        except (LoadError, anchor.AnchorError) as error:
            print(f"audit_load: {error}", file=sys.stderr)
            return 1
    if not args.runs:
        parser.error("name the runs to load")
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
