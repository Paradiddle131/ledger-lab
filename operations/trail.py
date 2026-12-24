"""One conversation from its source files to its booking, as an HTML page.

`python -m operations.trail <audit log> <session> <page>` draws each step the
audit log records. Texts and rows come from its kept values, and read as deleted once those are
purged; which file feeds which table comes from the build."""

import argparse
import json
import os
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import sqlglot
from sqlglot import exp

from agent.audit import FileLog, verify_links
from agent.feeds import files_behind
from operations.recall import became, draft_of, kept_of, since, tables
from tests.models.dbt_build import data_beside, results_beside
from workflow.checker import recalls_query
from workflow.repair_plan import Plan

PAGE = Path(__file__).with_name("trail.html")
ROWS = 20
WHY = {
    "call-cap": "over the number of calls one message may make",
    "failed": "the call failed",
    "no-such-query": "no verified query has that name",
    "no-such-tool": "the agent has no such tool",
    "not-a-call": "the call was malformed",
    "not-one-select": "not one SELECT the desk runs",
    "plan-rule": "the plan broke a rule",
    "policy": "not allowed for this persona",
    "small-group": "it would show too small a group",
    "spending-cap": "over the spending cap",
    "unplanned": "not planned before data was shown",
}
OUTCOMES = {
    "answered": "Answered",
    "asked": "Asked back",
    "abstained": "Declined",
    "refused": "Refused",
    "stopped": "Stopped",
    "failed": "Failed",
}

Card = dict[str, Any]
Record = Mapping[str, Any]


def words(name: str) -> str:
    return name.replace("_", " ").replace("-", " ").capitalize()


def step_line(step: Mapping[str, Any]) -> str:
    told = [f"{words(k)}: {v}" for k, v in step.items() if k not in ("action", "car") and v]
    return " ".join(". ".join([f"{words(step['action'])}, {step['car']}", *told]).split())


def counted(number: int, what: str) -> str:
    return f"{number or 'no'} {what}{'' if number == 1 else 's'}"


def table(columns: Sequence[str], rows: Sequence[Sequence[Any]]) -> dict[str, Any]:
    return {"columns": list(columns), "rows": [list(r) for r in rows[:ROWS]], "of": len(rows)}


def selected(sql: str, engine: str) -> list[str]:
    tree = sqlglot.parse_one(sql, read=engine)
    return [c.alias_or_name for c in tree.selects] if isinstance(tree, exp.Query) else []


CHECKED = selected(recalls_query([{"make": "", "model": "", "model_year": 0}]), "duckdb")


def second_agents(answer: Record, proposed: bool) -> set[str]:
    """The cards the plan's checker read. The record does not name the reader: it lists the cars,
    then the parts, and runs one query that selects `CHECKED`, after all other reads."""
    runs, lists = answer["runs"], answer.get("lists", ())
    if answer["agent"] != "repair-desk":
        return set()
    asked = runs and selected(runs[-1]["query"]["text"], runs[-1]["engine"]) == CHECKED
    found = {f"run-{len(runs) - 1}"} if asked else set()
    if lists and (asked or proposed):
        found |= {f"list-{i}" for i in range(len(lists) - 2, len(lists))}
    return found


class Trail:
    """The cards of one turn by column, and the edges between them. A card's `body`, `rows` and
    `texts` (each with its label) hold kept values: None once deleted, absent where the record never
    had one."""

    def __init__(self) -> None:
        self.columns: dict[str, dict[str, Card]] = {}
        self.edges: list[tuple[str, str]] = []

    def add(
        self, column: str, key: str, name: str, facts: list[tuple[str, str]], **more: Any
    ) -> None:
        self.columns.setdefault(column, {})[key] = {"id": key, "name": name, "facts": facts, **more}

    def drawn(self) -> dict[str, Any]:
        order = ("Source files", "Tables", "Read", "Answer", "Second agent", "Signature", "Booking")
        columns = [
            {"name": name, "cards": list(self.columns[name].values())}
            for name in order
            if name in self.columns
        ]
        return {"columns": columns, "edges": list(dict.fromkeys(self.edges))}


def facts_of(answer: Record) -> list[tuple[str, str]]:
    facts = [("Agent", answer["agent"]), ("At", answer["at"])]
    facts += [("Model", answer["model"]["name"])] if "model" in answer else []
    facts += [("Metric", f"{m['name']}, version {m['version']}") for m in answer["metrics"]]
    return facts + ([("Reason", words(answer["reason"]))] if "reason" in answer else [])


def asked(log: FileLog, answer: Record) -> str:
    return " ".join(kept_of(log, answer["seq"]).get("question", ("", "text deleted"))[1].split())


class Conversation:
    """The turns `session` left in `log`; `behind` names the landed files behind each table in the
    build with id `build`."""

    def __init__(
        self, log: FileLog, session: str, behind: Mapping[str, frozenset[str]], build: str
    ) -> None:
        self.log, self.behind, self.build = log, behind, build
        self.records = log.records()
        verify_links(self.records)
        self.answers = [
            r for r in self.records if r["kind"] == "answer" and r["asker"]["session"] == session
        ]
        if not self.answers:
            first = {r["asker"]["session"]: r for r in reversed(self.records) if "asker" in r}
            held = [f"{s}  {r['at'][:16]}  {asked(log, r)}" for s, r in reversed(first.items())]
            raise ValueError("\n".join([f"the log holds no conversation {session}, only:", *held]))

    def turns(self) -> list[dict[str, Any]]:
        return [self.turn(answer) for answer in self.answers]

    def turn(self, answer: Record) -> dict[str, Any]:
        kept = {path: value for path, (_, value) in kept_of(self.log, answer["seq"]).items()}
        said, plan = kept.get("answer"), None
        if answer["agent"] == "repair-desk" and answer["outcome"] == "answered" and said:
            plan = json.loads(said)
            said = Plan.model_construct(**plan).reply()
        trail = Trail()
        proposal = next(
            (
                r
                for r in self.records
                if r["kind"] == "proposal" and r["requester"] == answer["asker"]
            ),
            None,
        )
        checked = second_agents(answer, proposal is not None)
        self.read(trail, answer, kept, checked)
        if checked or proposal:
            self.planned(trail, answer, plan, any(c.startswith("run-") for c in checked))
            self.signed(trail, proposal)
        else:
            look = "bad" if answer["outcome"] in ("refused", "stopped", "failed") else ""
            trail.add("Answer", "answer", OUTCOMES[answer["outcome"]], facts_of(answer), look=look)
        return {
            "at": answer["at"],
            "persona": answer["asker"].get("persona", "no one"),
            "question": kept.get("question"),
            "answer": said,
            "silent": answer["outcome"] == "failed",
            "moved": "Tables" in trail.columns and answer["data"]["build"]["id"] != self.build,
            "trail": trail.drawn(),
        }

    def read(
        self, trail: Trail, answer: Record, kept: Mapping[str, Any], checked: set[str]
    ) -> None:
        sources = {s["name"]: s for s in answer["data"]["sources"]}
        build = answer["data"]["build"]

        def feeds(card: str) -> None:
            trail.edges.append((card, "check" if card in checked else "answer"))

        for i, run in enumerate(answer["runs"]):
            result = kept.get(f"runs/{i}/result")
            values = kept.get(f"runs/{i}/query/parameters")
            text = values and ", ".join(f"{k}: {v}" for k, v in values.items())
            trail.add(
                "Read",
                f"run-{i}",
                f"Query {i + 1}",
                [("Ran as", run["as"]), ("At", run["at"]), ("Job", run["job"])],
                sql=run["query"]["text"],
                body=result and counted(len(result["rows"]), "row"),
                rows=result and table(result["columns"], result["rows"]),
                **{"texts": [("Values", text)]} if "parameters" in run["query"] else {},
            )
            feeds(f"run-{i}")
            for name in sorted({t.lower() for t in tables(run["query"]["text"], run["engine"])}):
                facts = [("Build", build["id"]), ("Built", build["at"]), ("Code", build["commit"])]
                trail.add("Tables", f"table-{name}", name, facts)
                trail.edges.append((f"table-{name}", f"run-{i}"))
                for file in sorted(self.behind.get(name, frozenset()) & set(sources)):
                    landed = sources[file]
                    facts = [("Landed", landed["landed_at"]), ("SHA-256", landed["sha256"])]
                    trail.add("Source files", f"file-{file}", file, facts)
                    trail.edges.append((f"file-{file}", f"table-{name}"))
        if "generated" in answer:
            given = kept.get("generated")
            trail.add(
                "Read",
                "generated",
                "Google's own agent",
                [
                    ("Tables", "named only in its SQL, which is deleted with the texts"),
                    ("Aggregates", ", ".join(answer.get("aggregate_tables", ())) or "none"),
                ],
                body=given and counted(len(given["rows"]), "row"),
                rows=given and table(given["columns"], given["rows"]),
                texts=[("SQL", given and "\n".join(given["sql"]))],
            )
            feeds("generated")
        for i, read in enumerate(answer.get("lists", ())):
            rows = kept.get(f"lists/{i}/rows")
            columns = list(rows[0]) if rows else []
            trail.add(
                "Read",
                f"list-{i}",
                f"{words(read['name'])} in Odoo",
                [("Read", read["at"])],
                body=None if rows is None else counted(len(rows), "row"),
                rows=None
                if rows is None
                else table(columns, [[r.get(c) for c in columns] for r in rows]),
            )
            feeds(f"list-{i}")
        for i, call in enumerate(answer.get("refused", ())):
            named = [(key.capitalize(), call[key]) for key in ("tool", "query") if key in call]
            why = WHY[call["reason"]]
            trail.add(
                "Read", f"refused-{i}", "Refused call", [*named, ("Why", why)], body=why, look="bad"
            )
            feeds(f"refused-{i}")

    def planned(
        self, trail: Trail, answer: Record, plan: Mapping[str, Any] | None, ran: bool
    ) -> None:
        steps = plan and [words(a["action"]) + f", {a['car']}" for a in plan["actions"]]
        trail.add(
            "Answer",
            "answer",
            "Plan",
            facts_of(answer),
            body=steps and "; ".join(steps),
            texts=[
                ("Steps", plan and "\n".join(map(step_line, plan["actions"]))),
                ("Its own words, which the person was not shown", plan and plan["answer"]),
            ],
        )
        trail.edges.append(("answer", "check"))
        if not ran:
            why = [("Why", "its query of the open recalls did not run")]
            trail.add("Second agent", "check", "Gave out", why, look="bad")
            return
        raised, warned = ((plan or {}).get(key) for key in ("objections", "warnings"))

        def listed(found: list[str] | None) -> str:
            return "Not checked" if found is None else "\n".join(found) or "None"

        gave_out = plan is not None and None in (raised, warned)
        trail.add(
            "Second agent",
            "check",
            "Check",
            [],
            body=plan and ("Gave out" if gave_out else counted(len(raised or ()), "objection")),
            texts=[
                ("Objections", plan and listed(raised)),
                ("Warnings found by code", plan and listed(warned)),
            ],
        )

    def signed(self, trail: Trail, proposal: Record | None) -> None:
        def after(kind: str, field: str, seq: int) -> Record | None:
            return next(
                (r for r in self.records if r["kind"] == kind and r[field]["seq"] == seq), None
            )

        trail.edges.append(("check", "signature"))
        if not proposal:
            trail.add("Signature", "signature", "Never put up for signature", [], look="bad")
            return
        decision = after("approval", "proposal", proposal["seq"])
        if not decision:
            trail.add("Signature", "signature", "Waits for a signature", [])
            return
        facts = [("By", decision["approver"]), ("At", decision["at"])]
        approved = decision["decision"] == "approved"
        name = "Signed" if approved else words(decision["decision"])
        trail.add("Signature", "signature", name, facts, look="ok" if approved else "bad")
        posting = after("posting", "approval", decision["seq"])
        if not approved:
            return
        trail.edges.append(("signature", "booking"))
        found = since(self.log, self.records, proposal)
        kept = draft_of(self.log, proposal)
        facts, name, look = [], "Not carried out in full", "bad"
        body = "Part of it may be done"
        if posting:
            facts = [("Entry", posting["entry"]), ("At", posting["at"])]
            name, look = ("Undone", "bad") if "undone" in posting else ("Carried out", "")
            sure = any(fate.startswith("was") for *_, fate in found)
            body = "Changed since" if sure else "May have changed since" if found else ""
            look = look or ("ok" if kept and not found else "")
        trail.add(
            "Booking",
            "booking",
            name,
            facts,
            texts=[("Since then", "\n".join(map(became, found)) if kept else None)],
            look=look,
            **{"body": body} if body else {},
        )


def main(argv: list[str] | None = None) -> int:
    default = os.environ.get("LEDGER_LAB_DUCKDB_PATH", "models/target/ledger_lab.duckdb")
    parser = argparse.ArgumentParser(prog="python -m operations.trail")
    parser.add_argument("log", type=Path, help="the audit log; its kept values sit beside it")
    parser.add_argument("session", help="the conversation's session; any other word lists them")
    parser.add_argument("page", type=Path, help="the HTML page to write")
    parser.add_argument(
        "--warehouse",
        type=Path,
        default=Path(default),
        help="the build that names each table's files",
    )
    given = parser.parse_args(argv)
    if not given.log.is_file():
        raise SystemExit(f"no audit log at {given.log}")
    manifest = json.loads(
        (results_beside(given.warehouse) / "target" / "manifest.json").read_text()
    )
    build = data_beside(given.warehouse)["build"]["id"]
    log = FileLog(given.log, given.log.with_name("kept"))
    try:
        found = Conversation(log, given.session, files_behind(manifest), build)
    except ValueError as why:
        raise SystemExit(str(why)) from None
    data = {"turns": found.turns()}
    page = PAGE.read_text(encoding="utf-8")
    page = page.replace("__DATA__", json.dumps(data).replace("<", "\\u003c"))
    given.page.write_text(page, encoding="utf-8")
    print(f"{len(found.answers)} turns, drawn on {given.page}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
