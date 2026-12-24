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
MOVED = "its result changed"
BOOKINGS = ("dealer_recall", "workshop")
BOOKS, MAY = "books a changed recall", "may book a changed recall"
SHIFTING = (
    exp.CurrentDate,
    exp.CurrentTime,
    exp.CurrentTimestamp,
    exp.CurrentDatetime,
    exp.Localtime,
    exp.Localtimestamp,
    exp.Rand,
    exp.Uuid,
    exp.TableSample,
)
CLOCKS = {"now", "get_current_time", "get_current_timestamp", "transaction_timestamp"}
PAGE = Path(__file__).with_name("recall.html")

Result = dict[str, Any]
Persona = Callable[[str], duckdb.DuckDBPyConnection]
Moved = list[tuple[Result, Result, set[str]]]


@dataclass(frozen=True)
class Finding:
    """One recorded answer. `was` and `now` are its first changed result; `plans` says where each
    plan made from it stands, and whether that plan books what changed (`BOOKS`, `MAY` or "")."""

    seq: int
    at: str
    persona: str
    question: str | None
    state: str
    why: str
    was: Result | None
    now: Result | None
    plans: list[tuple[str, str]]

    @property
    def on_it(self) -> bool:
        return any(books == BOOKS for _, books in self.plans)


def tables(sql: str, engine: str) -> set[str]:
    tree = sqlglot.parse_one(sql, read=engine)
    return {t.name for t in tree.find_all(exp.Table) if not in_cte_scope(t)}


def chancy(sql: str, engine: str, parameters: Mapping[str, Any], rows: int) -> str | None:
    """Why the same rows may give another result: the clock, a sample, or a LIMIT that may have
    cut ties."""
    tree = sqlglot.parse_one(sql, read=engine)
    if any(tree.find_all(*SHIFTING)) or any(
        call.name.lower() in CLOCKS for call in tree.find_all(exp.Anonymous)
    ):
        return "reads the clock or a random sample"
    own = tree.args.get("limit")
    if any(limit is not own for limit in tree.find_all(exp.Limit)):
        return "cut its rows at a limit"
    if own is None:
        return None
    given = own.expression.name
    most = given if given.isdigit() else parameters.get(given, 1)
    if own.args.get("limit_options") or rows >= int(most):
        return "cut its rows at a limit"
    return None


def rerun(run: Mapping[str, Any], parameters: Mapping[str, Any], act: Persona) -> Result:
    with act(run["as"]).cursor() as cursor:
        held = "select distinct table_schema from information_schema.tables"
        mine = " where table_catalog = system.main.current_database()"
        schemas = sorted(schema for (schema,) in cursor.execute(held + mine).fetchall())
        cursor.execute(f"set search_path = '{','.join(schemas)}'")
        done = cursor.execute(run["query"]["text"], dict(parameters) or None)
        columns = [column[0] for column in done.description or ()]
        return sealed_result(columns, ([cell_text(v) for v in row] for row in done.fetchall()))


def kept_of(log: FileLog, seq: int) -> dict[str, Any]:
    """A record's sealed values, each with its salt; empty once purged."""
    path = log.kept / f"{seq}.json"
    return json.loads(path.read_text()) if path.is_file() else {}


def stands(records: list[dict[str, Any]], plan: Mapping[str, Any]) -> str:
    said = "waits for a signature"
    for decision in records:
        if decision["kind"] != "approval" or decision["proposal"]["seq"] != plan["seq"]:
            continue
        said = decision["decision"]
        if said == "approved":
            said = f"signed by {decision['approver']}, not carried out in full: part may be done"
        for posting in records:
            if posting["kind"] == "posting" and posting["approval"]["seq"] == decision["seq"]:
                done = "undone" if "undone" in posting else "carried out"
                said = f"signed by {decision['approver']} and {done}: {posting['entry'][:12]}"
    return said


def draft_of(log: FileLog, plan: Mapping[str, Any]) -> dict[str, Any]:
    return kept_of(log, plan["seq"]).get("draft", (None, {}))[1]


def since(
    log: FileLog, records: list[dict[str, Any]], plan: Mapping[str, Any]
) -> list[tuple[str, str, str]]:
    """The bookings `plan` made or moved that later plans changed: car, work and what they did, or
    may have done where the plan was signed and its posting is not recorded."""
    seqs = {r["seq"]: r for r in records}
    posted = {r["approval"]["seq"]: "undone" not in r for r in records if r["kind"] == "posting"}
    # In the order signed: a plan reads the booking it changes after the one that made it ran.
    done = {
        r["proposal"]["seq"]: r["seq"] in posted
        for r in records
        if r["kind"] == "approval" and r["decision"] == "approved" and posted.get(r["seq"], True)
    }
    order = list(done)
    if plan["seq"] not in order:
        return []
    later = [(draft_of(log, seqs[s]), done[s]) for s in order[order.index(plan["seq"]) + 1 :]]
    draft = draft_of(log, plan)
    found = []
    for made in draft.get("actions", ()):
        if made["action"] not in (*BOOKINGS, "move_booking"):
            continue
        car, number, fate = made["car"], made.get("booking"), ""
        held = open_on(draft, car)
        if number and number not in held:
            continue
        about = job(held[number] if number else made)
        for then, sure in later:
            for step in then.get("actions", ()):
                if step["car"] != car or "booking" not in step:
                    continue
                its = open_on(then, car).get(step["booking"])
                # The ERP numbers a new booking, so the first change to its work tells which.
                if number is None and its and step["booking"] not in held and job(its) == about:
                    number = step["booking"]
                if number == step["booking"]:
                    did = f"moved to {step['date']}" if "date" in step else "cancelled"
                    may = f"{fate} and may have been {did}" if fate else f"may have been {did}"
                    fate = f"was {did}" if sure else may
            anew = (a for a in then.get("actions", ()) if a["action"] in BOOKINGS)
            if number is None and any(a["car"] == car and job(a) == about for a in anew):
                break  # Its own was done: from here on the same work is another booking.
        if fate:
            found.append((car, about[0], fate))
    return found


def open_on(draft: Mapping[str, Any], car: str) -> dict[int, dict[str, Any]]:
    """The car's open bookings by number, as `draft` read them; an older draft read none."""
    booked = draft.get("read", {}).get(car, {}).get("booked", ())
    return {b["booking"]: b for b in booked}


def became(change: tuple[str, str, str]) -> str:
    car, work, fate = change
    return f"{car}'s booking for {work!r} {fate}"


def job(booking: Mapping[str, Any]) -> tuple[str, str | None]:
    """The work and part that tell a car's bookings apart, of a plan's step or of the ERP's list."""
    recalled = booking.get("recall_id")
    work = booking.get("work") or (f"Recall {recalled}" if recalled else "no description")
    return work, booking.get("part")


def plans_from(records: list[dict[str, Any]], answer: Mapping[str, Any]) -> list[dict[str, Any]]:
    """The plans its conversation made from that turn on: a question may be asked back first."""
    asker = answer["asker"]
    return [
        r
        for r in records
        if r["kind"] == "proposal"
        and all(r["requester"].get(k) == asker.get(k) for k in ("persona", "session"))
        and r["requester"]["turn"] >= asker["turn"]
    ]


def named(moved: Moved) -> set[str]:
    """What the changed results are about: the cells of their changed rows, and the values a query
    asked for that its rows do not show."""
    about: set[str] = set()
    for was, now, asked in moved:
        for one, other in ((was, now), (now, was)):
            about |= {cell for row in one["rows"] if row not in other["rows"] for cell in row}
        about |= asked - {cell for row in (*was["rows"], *now["rows"]) for cell in row}
    return about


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
        self.gone: dict[str, str] = {}
        self.records = log.records()
        verify_links(self.records)

    def findings(self) -> list[Finding]:
        return [self.finding(r) for r in self.records if r["kind"] == "answer"]

    def finding(self, answer: Mapping[str, Any]) -> Finding:
        kept = kept_of(self.log, answer["seq"])
        state, why, moved = self.judged(answer, kept)
        about = named(moved)
        plans, asked = [], []
        for plan in plans_from(self.records, answer):
            draft = draft_of(self.log, plan)
            changed = since(self.log, self.records, plan)
            booked = {a["recall_id"] for a in draft.get("actions", ()) if a.get("recall_id")}
            # An unsettled query, or a deleted draft, may hide what the plan books.
            hidden = state != SAME and (why != MOVED or not draft) and (booked or not draft)
            books = BOOKS if booked & about else MAY if hidden else ""
            stand = [stands(self.records, plan), *map(became, changed)]
            plans.append(("; since then ".join(stand), books))
            # A plan holds the whole request; one turn may only say "the blue one".
            asked += [draft["request"]] if "request" in draft else []
        said = kept.get("question", (None, None))[1]
        if asked and said and said != asked[0]:
            asked[0] = f"{asked[0]} Then: {said}"
        was, now, _ = moved[0] if moved else (None, None, None)
        return Finding(
            answer["seq"],
            answer["at"],
            answer["asker"].get("persona", "no one"),
            asked[0] if asked else said,
            state,
            why,
            was,
            now,
            plans,
        )

    def judged(self, answer: Mapping[str, Any], kept: Mapping[str, Any]) -> tuple[str, str, Moved]:
        then = {s["name"]: s["sha256"] for s in answer["data"]["sources"]}
        mine = {self.source, *self.posted}
        if all(then.get(file) == self.sha.get(file) for file in mine):
            return SAME, "given on this same file", []
        if "generated" in answer:
            return OPEN, "Google's own agent ran it; its queries are not run again", []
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
            if gone := self.shut(run["as"]):
                unsure = f"its persona cannot be opened ({gone})"
                continue
            try:
                now = rerun(run, parameters, self.act)
            except duckdb.Error as error:
                unsure = f"a query no longer runs ({type(error).__name__})"
                continue
            if seal(salt, now) == run["result"]:
                continue
            asked = {str(value) for value in parameters.values()}
            chance = chancy(run["query"]["text"], run["engine"], parameters, len(was["rows"]))
            if chance:
                unsure = f"a query {chance}, so its result may have moved by chance"
            else:
                moved.append((was, now, asked))
        if not moved:
            return (OPEN, unsure, []) if unsure else (SAME, "run again, same results", [])
        read = {file for _, run in reading for file in self.files(run)}
        others = sorted(f for f in read - mine if then.get(f) != self.sha.get(f))
        if not same_models(answer["data"]["build"]["commit"], self.commit):
            others.append("the models")
        if others:
            return OPEN, f"{MOVED}, but {' and '.join(others)} changed too and may be why", moved
        return CHANGED, f"{MOVED}; also, {unsure}" if unsure else MOVED, moved

    def shut(self, persona: str) -> str:
        """Why the persona's database does not open, asked once; empty when it does."""
        if persona not in self.gone:
            self.gone[persona] = ""
            try:
                self.act(persona)
            except (UnknownPersonaError, CompileError, duckdb.Error) as error:
                self.gone[persona] = type(error).__name__
        return self.gone[persona]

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
        for stand, books in f.plans:
            lines.append(f"  plan: {stand}" + (f" ({books})" if books else ""))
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
    if not given.log.is_file():
        raise SystemExit(f"no audit log at {given.log}")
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
