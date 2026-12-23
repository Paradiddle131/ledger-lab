"""After a source file is corrected and the models rebuilt: which recorded answers change, and
which signed bookings came from them.

`python -m operations.recall <source> <audit log> [--warehouse <duckdb>] [--page <html>]`
runs each answer's queries again, as the same persona, and compares the results."""

import argparse
import json
import os
import subprocess
import sys
from collections import Counter
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

import duckdb
import sqlglot
from sqlglot import exp

from access.compile import CompileError
from access.identities import UnknownPersonaError
from agent.aggregates import in_cte_scope
from agent.audit import FileLog, cell_text, seal, sealed_result, verify_links
from agent.evals.score import personas_over
from agent.feeds import file_of, files_behind
from tests.models.dbt_build import data_beside, git_out, results_beside

CHANGED, SAME, OPEN = "changed", "not affected", "undecided"
PAGE = Path(__file__).with_name("recall.html")

Result = dict[str, Any]
Persona = Callable[[str], duckdb.DuckDBPyConnection]
Moved = list[tuple[Result, Result]]


@dataclass(frozen=True)
class Finding:
    """One recorded answer. `was` and `now` are its first changed result, `plan` where its plan
    stands, and `on_it` whether that plan books a recall the changed rows name."""

    seq: int
    at: str
    persona: str
    question: str | None
    state: str
    why: str
    was: Result | None
    now: Result | None
    plan: str | None
    on_it: bool


def tables(sql: str, engine: str) -> set[str]:
    tree = sqlglot.parse_one(sql, read=engine)
    return {t.name for t in tree.find_all(exp.Table) if not in_cte_scope(t)}


def cut(sql: str, engine: str, parameters: Mapping[str, Any], rows: int) -> bool:
    """Whether a LIMIT may have cut the result, so that ties can come back as other rows."""
    tree = sqlglot.parse_one(sql, read=engine)
    own = tree.args.get("limit")
    if any(limit is not own for limit in tree.find_all(exp.Limit)):
        return True
    if own is None:
        return False
    given = own.expression.name
    return rows >= int(given if given.isdigit() else parameters.get(given, 1))


def rerun(run: Mapping[str, Any], parameters: Mapping[str, Any], act: Persona) -> Result:
    with act(run["as"]).cursor() as cursor:
        held = "select distinct table_schema from information_schema.tables"
        mine = " where table_catalog = system.main.current_database()"
        schemas = sorted(schema for (schema,) in cursor.execute(held + mine).fetchall())
        cursor.execute(f"set search_path = '{','.join(schemas)}'")
        done = cursor.execute(run["query"]["text"], dict(parameters) or None)
        columns = [column[0] for column in done.description or ()]
        return sealed_result(columns, ([cell_text(v) for v in row] for row in done.fetchall()))


def bookings(
    records: list[dict[str, Any]], answer: Mapping[str, Any]
) -> tuple[list[int], str | None]:
    """The plans its conversation made from that turn on, as a question may be asked back before a
    plan, and where they stand."""
    asker = answer["asker"]
    plans, stand = [], []
    for plan in records:
        if plan["kind"] != "proposal":
            continue
        by = plan["requester"]
        if any(by.get(k) != asker.get(k) for k in ("persona", "session")):
            continue
        if by["turn"] < asker["turn"]:
            continue
        plans.append(plan["seq"])
        stands = "waits for a signature"
        for decision in records:
            if decision["kind"] != "approval" or decision["proposal"]["seq"] != plan["seq"]:
                continue
            stands = decision["decision"]
            for posting in records:
                if posting["kind"] == "posting" and posting["approval"]["seq"] == decision["seq"]:
                    done = "undone" if "undone" in posting else "booked"
                    stands = f"signed by {decision['approver']} and {done}: {posting['entry'][:12]}"
        stand.append(stands)
    return plans, "; ".join(stand) or None


def same_models(then: str, now: str) -> bool:
    try:
        return not git_out("diff", "--name-only", then, now, "--", "models", "access")
    except subprocess.CalledProcessError:
        return False


class Recall:
    """The answers of `log` against the build that `data` and `manifest` describe, its queries run
    on `act`'s connections."""

    def __init__(
        self,
        log: FileLog,
        source: str,
        data: Mapping[str, Any],
        manifest: Mapping[str, Any],
        act: Persona,
    ) -> None:
        self.log, self.source, self.act = log, source, act
        self.sha = {s["name"]: s["sha256"] for s in data["sources"]}
        self.commit, self.behind = data["build"]["commit"], files_behind(manifest)
        if source not in set().union(*self.behind.values()):
            raise ValueError(f"no table of this build is built from a landed file {source}")
        # Files posted from this one change with it.
        self.posted = {
            file_of(s)
            for s in manifest["sources"].values()
            if source in s["config"].get("meta", {}).get("posted_from", ())
        }
        self.records = log.records()
        verify_links(self.records)

    def kept(self, seq: int) -> dict[str, Any]:
        path = self.log.kept / f"{seq}.json"
        return json.loads(path.read_text()) if path.is_file() else {}

    def findings(self) -> list[Finding]:
        return [self.finding(r) for r in self.records if r["kind"] == "answer"]

    def finding(self, answer: Mapping[str, Any]) -> Finding:
        kept = self.kept(answer["seq"])
        state, why, moved = self.judged(answer, kept)
        plans, stands = bookings(self.records, answer)
        drafts = [self.kept(seq).get("draft", (None, {}))[1] for seq in plans]
        actions = [action for draft in drafts for action in draft.get("actions", ())]
        booked = {action["recall_id"] for action in actions if "recall_id" in action}
        # A plan holds the whole request; one turn may only say "the blue one".
        asked = [draft["request"] for draft in drafts if "request" in draft]
        changed = [
            row
            for pair in moved
            for one, other in (pair, pair[::-1])
            for row in one["rows"]
            if row not in other["rows"]
        ]
        was, now = moved[0] if moved else (None, None)
        return Finding(
            answer["seq"],
            answer["at"],
            answer["asker"].get("persona", "no one"),
            asked[0] if asked else kept.get("question", (None, None))[1],
            state,
            why,
            was,
            now,
            stands,
            any(booked & set(row) for row in changed),
        )

    def judged(self, answer: Mapping[str, Any], kept: Mapping[str, Any]) -> tuple[str, str, Moved]:
        then = {s["name"]: s["sha256"] for s in answer["data"]["sources"]}
        if then.get(self.source) == self.sha[self.source]:
            return SAME, "given on this same file", []
        mine = {self.source, *self.posted}
        reading = [(i, r) for i, r in enumerate(answer["runs"]) if mine & self.files(r)]
        if not reading:
            return SAME, "read no table built from the file", []
        if any(run["engine"] != "duckdb" for _, run in reading):
            return OPEN, "ran on BigQuery; only local answers are run again", []
        if any(f"runs/{i}/result" not in kept for i, _ in reading):
            return OPEN, "its results are no longer kept", []
        moved: Moved = []
        unsure = None
        for i, run in reading:
            (salt, was), (_, parameters) = (
                kept[f"runs/{i}/result"],
                kept.get(f"runs/{i}/query/parameters", (None, {})),
            )
            try:
                now = rerun(run, parameters, self.act)
            except (duckdb.Error, UnknownPersonaError, CompileError) as error:
                unsure = f"a query no longer runs ({type(error).__name__})"
                continue
            if seal(salt, now) == run["result"]:
                continue
            if cut(run["query"]["text"], run["engine"], parameters, len(was["rows"])):
                unsure = "a query cut its rows at a limit, so chance may have changed them"
            else:
                moved.append((was, now))
        if not moved:
            return (OPEN, unsure, []) if unsure else (SAME, "run again, same results", [])
        read = {file for _, run in reading for file in self.files(run)}
        others = sorted(f for f in read - mine if then.get(f) != self.sha.get(f))
        if not same_models(answer["data"]["build"]["commit"], self.commit):
            others.append("the models")
        if others:
            return OPEN, f"its result changed, but so did {' and '.join(others)}", moved
        return CHANGED, "its result changed", moved

    def files(self, run: Mapping[str, Any]) -> set[str]:
        """The files behind a query; a table the build does not name counts as reading them all."""
        found = tables(run["query"]["text"], run["engine"])
        return {file for table in found for file in self.behind.get(table, self.sha)}


def told(source: str, findings: list[Finding]) -> str:
    """The changed and undecided answers in full, the rest counted by reason."""
    states = Counter(f.state for f in findings)
    lines = [
        f"{source}: of {len(findings)} recorded answers {states[CHANGED]} changed,"
        f" {states[OPEN]} undecided, {states[SAME]} not affected"
    ]
    for f in sorted(findings, key=lambda f: (f.state != CHANGED, not f.on_it, f.seq)):
        if f.state == SAME:
            continue
        lines.append(f"\n{f.state}: {f.question or 'question deleted'}")
        lines.append(f"  record {f.seq}, {f.persona}, {f.at}: {f.why}")
        if f.plan:
            lines.append(f"  plan: {f.plan}" + (" (books a changed recall)" if f.on_it else ""))
    for why, count in Counter(f.why for f in findings if f.state == SAME).most_common():
        lines.append(f"\nnot affected, {why}: {count}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    default = os.environ.get("LEDGER_LAB_DUCKDB_PATH", "models/target/ledger_lab.duckdb")
    parser = argparse.ArgumentParser(prog="python -m operations.recall")
    parser.add_argument("source", help="the corrected file, as ingest/sources.yaml names it")
    parser.add_argument("log", type=Path, help="the audit log; its kept values sit beside it")
    parser.add_argument("--warehouse", type=Path, default=Path(default), help="the new build")
    parser.add_argument("--page", type=Path, help="also write the findings as an HTML page")
    given = parser.parse_args(argv)
    data = data_beside(given.warehouse)
    manifest = json.loads(
        (results_beside(given.warehouse) / "target" / "manifest.json").read_text()
    )
    log = FileLog(given.log, given.log.with_name("kept"))
    with personas_over(given.warehouse) as act:
        try:
            found = Recall(log, given.source, data, manifest, act).findings()
        except ValueError as why:
            raise SystemExit(str(why)) from None
    print(told(given.source, found))
    if given.page:
        rows = json.dumps({"source": given.source, "findings": [asdict(f) for f in found]})
        page = PAGE.read_text(encoding="utf-8").replace("__DATA__", rows.replace("<", "\\u003c"))
        given.page.write_text(page, encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
