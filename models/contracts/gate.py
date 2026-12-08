"""`make contract`: fail when a contract change breaks a consumer of the contracts on `origin/main`.

A break passes only when a new major version lists it in `breakingChanges`. Without `origin/main`
the gate fails; while `origin/main` holds no contract, nothing is checked.
"""

import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml
from datacontract.data_contract import DataContract
from datacontract.model.breaking import BreakingChangeLevel

REPO = Path(__file__).resolve().parents[2]
CONTRACT = Path("models/contracts/payments.odcs.yaml")
BASE = "origin/main"
SUFFIX = ".odcs.yaml"
WORDING = {"description", "name"}
DECLARED = "breakingChanges"
NEVER = "which no version can declare"
SEMVER = re.compile(r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)")
Contract = dict[str, Any]


class GateError(Exception):
    """The comparison cannot be made; the message says why and what to do."""


def git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603
        ["git", *args],  # noqa: S607
        capture_output=True,
        text=True,
        check=False,
        cwd=repo,
    )


def published(repo: Path, base: str = BASE) -> dict[str, str]:
    """Contract files of `base` by path; GateError when git cannot read them."""
    if git(repo, "rev-parse", "--verify", "--quiet", f"{base}^{{commit}}").returncode != 0:
        raise GateError(
            f"{base} is not in this clone, so the contracts cannot be compared with it:"
            f" run `git fetch origin main` and try again"
        )
    tree = git(repo, "ls-tree", "-r", "-z", "--name-only", base)
    if tree.returncode != 0:
        raise GateError(f"{base}'s tree cannot be read: {tree.stderr.strip()}")
    texts: dict[str, str] = {}
    for path in tree.stdout.split("\0"):
        if path.endswith(SUFFIX):
            shown = git(repo, "show", f"{base}:{path}")
            if shown.returncode != 0:
                raise GateError(f"{base}'s {path} cannot be read: {shown.stderr.strip()}")
            texts[path] = shown.stdout
    return texts


def working(repo: Path) -> dict[str, str]:
    """Working-tree contract files, tracked or untracked and not ignored, by path."""
    listed = git(repo, "ls-files", "-z", "--cached", "--others", "--exclude-standard").stdout
    paths = [p for p in listed.split("\0") if p.endswith(SUFFIX) and (repo / p).is_file()]
    return {p: (repo / p).read_text() for p in paths}


def parsed(path: str, text: str) -> Contract | str:
    """The contract, or why it cannot be read."""
    try:
        contract = yaml.safe_load(text)
    except yaml.YAMLError as e:
        return f"{path} is unreadable: {str(e).splitlines()[0]}"
    if not isinstance(contract, dict) or not contract.get("id"):
        return f"{path} is unreadable: no contract id"
    if not isinstance(contract["id"], str):
        return f"{path} is unreadable: its contract id {contract['id']!r} is not text"
    return contract


def rule_key(place: str, n: int, rule: dict[str, Any]) -> str:
    """Key of a quality rule: `<place>/<id>`, or `<place>/#<n> (no id)`."""
    return f"{place}/{rule.get('id') or f'#{n} (no id)'}"


def rules(contract: Contract) -> dict[str, dict[str, Any]]:
    """Quality rules of a contract by `rule_key`."""
    found: dict[str, dict[str, Any]] = {}
    for schema in contract.get("schema") or []:
        places = [(schema["name"], schema)] + [
            (f"{schema['name']}.{p['name']}", p) for p in schema.get("properties") or []
        ]
        for place, owner in places:
            for n, rule in enumerate(owner.get("quality") or []):
                found[rule_key(place, n, rule)] = rule
    return found


def personal(contract: Contract) -> set[str]:
    """Every column the contract classifies `personal`, as `<schema>.<column>`."""
    return {
        f"{schema['name']}.{p['name']}"
        for schema in contract.get("schema") or []
        for p in schema.get("properties") or []
        if p.get("classification") == "personal"
    }


def columns(contract: Contract) -> set[str]:
    """Every column of the contract, as `<schema>.<column>`."""
    return {
        f"{schema['name']}.{p['name']}"
        for schema in contract.get("schema") or []
        for p in schema.get("properties") or []
    }


def breaks(before: Contract, after: Contract) -> tuple[list[str], list[str]]:
    """`(declarable, never)`: breaks a new major version may declare, and breaks no version can."""
    found: list[str] = []
    try:
        result = DataContract(data_contract_str=yaml.safe_dump(before), inline_references=False)
        graded = result.breaking(
            DataContract(data_contract_str=yaml.safe_dump(after), inline_references=False)
        )
    except Exception as e:  # The CLI and pydantic raise their own errors on a bad contract
        return [], [
            f"contract {after['id']} is unreadable, which no version can declare:"
            f" {str(e).splitlines()[0]}"
        ]
    found += [
        f"{entry.path}: {entry.message}"
        for entry in graded.entries
        if entry.level == BreakingChangeLevel.ERROR
    ]
    old, new = rules(before), rules(after)
    for key, rule in old.items():
        if key not in new:
            found.append(f"quality rule {key} is gone (removed, moved or renamed)")
        elif {k: v for k, v in rule.items() if k not in WORDING} != {
            k: v for k, v in new[key].items() if k not in WORDING
        }:
            found.append(f"quality rule {key} is changed beyond its wording")
    gone = [
        f"schema {name} is gone or renamed, {NEVER}"
        for name in schema_names(before)
        if name not in schema_names(after)
    ]
    return found, gone


def schema_names(contract: Contract) -> list[str]:
    return [
        s["name"]
        for s in contract.get("schema") or []
        if isinstance(s, dict) and isinstance(s.get("name"), str)
    ]


def identifier(part: str) -> str | None:
    """One name part, lower-cased and unquoted; None if empty or holding a stray quote or space."""
    if len(part) >= 2 and part[0] == part[-1] == '"':
        part = part[1:-1]
    if not part or any(ch in "\"'`" or ch.isspace() for ch in part):
        return None
    return part.lower()


def table_name(contract: Contract, schema: dict[str, Any]) -> str | None:
    """The table a schema entry describes: `table` or `<server schema>.table`; None if neither."""
    name = schema.get("physicalName") or schema.get("name")
    if not isinstance(name, str):
        return None
    parts = [identifier(part) for part in name.split(".")]
    if len(parts) > 2 or None in parts:
        return None
    prefixes = {
        identifier(server["schema"])
        for server in contract.get("servers") or []
        if isinstance(server, dict) and isinstance(server.get("schema"), str)
    }
    if len(parts) == 2 and parts[0] not in prefixes:
        return None
    return parts[-1]


def column_name(prop: dict[str, Any]) -> str | None:
    """The physical column a property describes; None when its name cannot be normalised."""
    name = prop.get("physicalName") or prop.get("name")
    found = identifier(name) if isinstance(name, str) else None
    return None if found is None or "." in found else found


@dataclass(frozen=True)
class Described:
    contract: str
    schema: str
    name: str
    table: str
    column: str
    classification: object

    @property
    def where(self) -> tuple[str, str]:
        return self.table, self.column

    def __str__(self) -> str:
        return f"{self.contract}'s {self.schema}.{self.name} ({self.table}.{self.column})"


def normalised(contract: Contract, strict: bool) -> tuple[list[Described], list[str]]:
    """Properties of the contract; when `strict`, also what blocks reading them."""
    found: list[Described] = []
    wrong: list[str] = []
    cid = str(contract["id"])
    names: set[str] = set()
    for schema in contract.get("schema") or []:
        if not isinstance(schema, dict) or not isinstance(schema.get("name"), str):
            wrong.append(f"a schema entry has no name, {NEVER}")
            continue
        sname: str = schema["name"]
        table = table_name(contract, schema)
        if table is None:
            wrong.append(f"schema {sname}'s table name cannot be normalised, {NEVER}")
            table = str(schema.get("physicalName") or sname).lower()
        if sname.lower() in names:
            wrong.append(f"two schema entries are named {sname}, {NEVER}")
        names.add(sname.lower())
        props: set[str] = set()
        columns: set[str] = set()
        for prop in schema.get("properties") or []:
            if not isinstance(prop, dict) or not isinstance(prop.get("name"), str):
                wrong.append(f"a property of schema {sname} has no name, {NEVER}")
                continue
            pname: str = prop["name"]
            if "properties" in prop or "items" in prop:
                wrong.append(
                    f"{sname}.{pname} nests properties, which this gate does not read, {NEVER}"
                )
            column = column_name(prop)
            if column is None:
                wrong.append(f"{sname}.{pname}'s column name cannot be normalised, {NEVER}")
                column = str(prop.get("physicalName") or pname).lower()
            if pname.lower() in props:
                wrong.append(f"schema {sname} has two properties named {pname}, {NEVER}")
            if column in columns:
                wrong.append(f"schema {sname} has two properties over column {column}, {NEVER}")
            props.add(pname.lower())
            columns.add(column)
            found.append(Described(cid, sname, pname, table, column, prop.get("classification")))
    wrong += repeated_rule_keys(contract)
    return found, wrong if strict else []


def repeated_rule_keys(contract: Contract) -> list[str]:
    """One line per quality-rule key that two or more rules share: the gate keeps only the last."""
    seen: set[str] = set()
    twice: list[str] = []
    for schema in contract.get("schema") or []:
        if not isinstance(schema, dict) or not isinstance(schema.get("name"), str):
            continue
        places = [(schema["name"], schema)] + [
            (f"{schema['name']}.{p['name']}", p)
            for p in schema.get("properties") or []
            if isinstance(p, dict) and isinstance(p.get("name"), str)
        ]
        for place, owner in places:
            quality = owner.get("quality")
            for n, rule in enumerate(quality if isinstance(quality, list) else []):
                if not isinstance(rule, dict):
                    continue
                key = rule_key(place, n, rule)
                if key in seen and key not in twice:
                    twice.append(key)
                seen.add(key)
    return [
        f"two quality rules are both read as {key}, {NEVER}: the gate compares rules by place"
        " and id, or by place and position when a rule has no id"
        for key in twice
    ]


def refusals(before: dict[str, Contract], after: dict[str, Contract]) -> dict[str, list[str]]:
    """Cases failing under any version, by contract id of `after`."""
    found: dict[str, list[str]] = {cid: [] for cid in after}
    old: list[Described] = []
    for contract in before.values():
        old += normalised(contract, strict=False)[0]
    new: list[Described] = []
    tables: dict[str, list[tuple[str, str]]] = {}
    for cid, contract in after.items():
        described, wrong = normalised(contract, strict=True)
        found[cid] += wrong
        new += described
        for schema in contract.get("schema") or []:
            if isinstance(schema, dict) and isinstance(schema.get("name"), str):
                table = table_name(contract, schema)
                if table is not None:
                    tables.setdefault(table, []).append((cid, schema["name"]))
    for table, owners in tables.items():
        if len(owners) > 1:
            names = " and ".join(f"{cid}'s schema {name}" for cid, name in sorted(owners))
            for cid in dict.fromkeys(cid for cid, _ in owners):
                found[cid].append(f"table {table} is described by both {names}, {NEVER}")
    was_table = {(d.table): set[tuple[str, str]]() for d in old}
    was_column = {d.where: set[tuple[str, str, str]]() for d in old}
    for d in old:
        was_table[d.table].add((d.contract, d.schema))
        was_column[d.where].add((d.contract, d.schema, d.name))
    personal = {d.where for d in old if d.classification == "personal"}
    moved: set[tuple[str, str]] = set()
    for d in new:
        if (d.contract, d.schema) in moved:
            pass  # said once for the schema
        elif d.table in was_table and (d.contract, d.schema) not in was_table[d.table]:
            moved.add((d.contract, d.schema))
            names = ", ".join(f"{c}'s schema {s}" for c, s in sorted(was_table[d.table]))
            found[d.contract].append(
                f"{d.contract}'s schema {d.schema} describes table {d.table}, which {BASE}"
                f" describes as {names}, {NEVER}:"
                " a table keeps its contract and schema name while it is described"
            )
        elif d.where in was_column and (d.contract, d.schema, d.name) not in was_column[d.where]:
            names = ", ".join(f"{c}'s {s}.{n}" for c, s, n in sorted(was_column[d.where]))
            found[d.contract].append(
                f"{d} describes a column {BASE} describes as {names}, {NEVER}:"
                " a column keeps its property name while it is described"
            )
        if d.where in personal and d.classification != "personal":
            found[d.contract].append(
                f"{d} describes a column {BASE} classifies personal and is classified"
                f" {d.classification or 'nothing'}, {NEVER}"
            )
    described = {d.where for d in new}
    olds = {d.where for d in old}
    unclassified = [d for d in new if d.where not in olds and d.classification != "personal"]
    for table, column in sorted(personal - described):
        for d in unclassified:
            found[d.contract].append(
                f"{table}.{column}, which {BASE} classifies personal, is described nowhere while"
                f" {d} is added without that classification, {NEVER}: within one change a"
                " rename cannot be told from a removal and an addition"
            )
    return found


def major(contract: Contract) -> int | None:
    """The major number of the contract's `version`, or None when it is not MAJOR.MINOR.PATCH."""
    match = SEMVER.fullmatch(str(contract.get("version")))
    return int(match.group(1)) if match else None


def declaration(contract: Contract) -> tuple[list[str], list[str]]:
    """The breaks the contract's `breakingChanges` lists, and what is wrong with the list."""
    props = contract.get("customProperties") or []
    if not isinstance(props, list):
        return [], ["customProperties must be a list"]
    entries = [p for p in props if isinstance(p, dict) and p.get("property") == DECLARED]
    if len(entries) > 1:
        return [], [f"customProperties holds {DECLARED} more than once"]
    if not entries:
        return [], []
    value = entries[0].get("value")
    if not isinstance(value, list):
        return [], [f"{DECLARED} must be a list of breaks, each a change and a reason"]
    listed: list[str] = []
    wrong: list[str] = []
    for n, item in enumerate(value):
        if not isinstance(item, dict) or set(item) - {"change", "reason"}:
            wrong.append(f"{DECLARED} entry {n + 1} must hold a change and a reason, nothing else")
            continue
        change, reason = item.get("change"), item.get("reason")
        if not isinstance(change, str) or not change.strip():
            wrong.append(f"{DECLARED} entry {n + 1} names no change")
            continue
        if not isinstance(reason, str) or not reason.strip():
            wrong.append(f"{DECLARED} lists a break without a reason: {change}")
        if change in listed:
            wrong.append(f"{DECLARED} lists a break twice: {change}")
        listed.append(change)
    return listed, wrong


def undeclared(
    before: Contract, after: Contract, found: list[str], refused: list[str]
) -> list[str]:
    """Breaks in `found` that `after` does not declare, and listed breaks that did not happen."""
    old, new = major(before), major(after)
    if old is None or new is None or new <= old:
        if not found:
            return []
        version = f"version {after.get('version')!r} is not a major version above"
        return [*found, f"{version} {before.get('version')!r}, so no break can be declared"]
    listed, wrong = declaration(after)
    wrong += [f"{line} (not listed in {DECLARED})" for line in found if line not in listed]
    wrong += [
        f"{DECLARED} lists a break that did not happen: {x}"
        for x in listed
        if x not in found and x not in refused
    ]
    return wrong


def compare(before: dict[str, str], after: dict[str, str], base: str = BASE) -> tuple[bool, str]:
    """Whether the contract files `after` pass the gate against `before`, with the report."""
    if not before:
        return True, f"contract: {base} holds no contract, so nothing published can break"
    found: list[str] = []
    current: dict[str, Contract] = {}
    where: dict[str, str] = {}
    for path, text in after.items():
        contract = parsed(path, text)
        if isinstance(contract, str):
            found.append(contract)
        elif contract["id"] in current:
            found.append(f"contract {contract['id']} is in both {where[contract['id']]} and {path}")
        else:
            current[contract["id"]], where[contract["id"]] = contract, path
    published: dict[str, tuple[str, Contract]] = {}
    for path, text in before.items():
        contract = parsed(path, text)
        if isinstance(contract, str):
            raise GateError(f"{base}'s {contract}")
        published[contract["id"]] = path, contract
    whatever = refusals({cid: c for cid, (_, c) in published.items()}, current)
    for cid, (path, contract) in published.items():
        if cid not in current:
            found.append(f"contract {cid} ({path} on {base}) is gone or has a new id")
            continue
        now = current[cid]
        declarable, never = breaks(contract, now)
        never += whatever.pop(cid, [])
        lines = never + undeclared(contract, now, declarable, never)
        found += [f"{cid}: {line}" for line in lines]
    found += [f"{cid}: {line}" for cid, lines in whatever.items() for line in lines]
    if not found:
        return True, f"contract: no change breaks a consumer of {base}'s contracts"
    lines = "\n".join(f"- {line}" for line in found)
    return False, f"contract: these changes break consumers of {base}'s contracts:\n{lines}"


def check(repo: Path = REPO, base: str = BASE) -> tuple[bool, str]:
    """The working tree's contracts against `base`'s, read from the clone."""
    return compare(published(repo, base), working(repo), base)


def main() -> int:
    try:
        ok, report = check()
    except GateError as e:
        print(f"contract: {e}", file=sys.stderr)
        return 1
    print(report, file=sys.stdout if ok else sys.stderr)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
