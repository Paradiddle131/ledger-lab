"""The agent's actions, as an Apache Ossie actions document and its binding profiles.

`problems(actions, model, *bindings)` lists every break of the draft's definition-level checks
(core-spec/actions.md, Appendix A) that a semantic-model host can have, by its check id; `bound`
reads the committed documents, refuses them on any problem, and names the actions a profile binds.
"""

import re
from collections import Counter
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import sqlglot
import yaml
from sqlglot import exp

from semantics import bundle

REPO = Path(__file__).resolve().parents[1]
ACTIONS = bundle.BUNDLE / "ledger_lab.actions.yaml"
BINDINGS = bundle.BUNDLE / "ledger_lab.binding.{}.yaml"
NAME = re.compile(r"^[A-Za-z][A-Za-z0-9_]*$")
DURATION = re.compile(r"^P(?!$)(\d+Y)?(\d+M)?(\d+W)?(\d+D)?(T(?=\d)(\d+H)?(\d+M)?(\d+S)?)?$")
DATATYPES = {"String", "Integer", "Decimal", "Float", "Boolean", "Date", "Time", "DateTime"}
DATATYPES |= {"DateTimeTz", "Opaque"}
ONTOLOGY_KEYS = {"concept", "concepts", "relationships", "ontology_ref"}
PROTOCOLS = {"mcp": ("server", "tool"), "http": ("endpoint", "method")}
PROTOCOLS |= {"grpc": ("service", "method"), "sql": ("statements",)}
SECRET = re.compile(r"password|secret|token|credential|api_key", re.I)
STATEMENT = re.compile(r"^\s*(INSERT|UPDATE|DELETE|MERGE|CALL)\b", re.I)
Doc = Mapping[str, Any]


def keys(node: Any) -> set[str]:
    """Every key anywhere under `node`."""
    if isinstance(node, Mapping):
        return set(node) | {k for v in node.values() for k in keys(v)}
    if isinstance(node, list):
        return {k for v in node for k in keys(v)}
    return set()


def problems(actions: Doc, model: Doc, *bindings: Doc) -> list[str]:
    fields = {d["name"]: {f["name"] for f in d.get("fields") or []} for d in model["datasets"]}
    found: list[str] = []

    def check(ok: object, check_id: str, what: str) -> None:
        if not ok:
            found.append(f"{check_id}: {what}")

    hosts = [k for k in ("semantic_model_ref", "ontology_ref") if k in actions]
    check(hosts == ["semantic_model_ref"], "A1", f"hosts {hosts}, not one semantic model")
    host = actions.get("semantic_model_ref") or {}
    check(host.get("name") == model["name"], "A1", f"host {host.get('name')} is not the model")
    check(not keys(actions) & ONTOLOGY_KEYS, "A4", "ontology keys on a semantic model host")

    named = [c["name"] for c in actions.get("constraints") or []]
    check(len(named) == len(set(named)), "H1", "a constraint name repeats")
    for rule in actions.get("constraints") or []:
        check(rule.get("description"), "H1", f"{rule['name']} has no description")
        for dataset in rule.get("datasets") or []:
            check(dataset in fields, "H2", f"{rule['name']}: no dataset {dataset}")
        if "expression" in rule:
            sql = rule["expression"].get("sql") if isinstance(rule["expression"], Mapping) else None
            check(sql, "H5", f"{rule['name']}: the expression is not an Expression Object")
            for column in sqlglot.parse_one(sql or "TRUE").find_all(exp.Column):
                check(
                    column.name in fields.get(column.table, ()),
                    "H3",
                    f"{rule['name']}: {column.sql()}",
                )
        if "external_ref" in rule:
            check((rule["external_ref"] or {}).get("uri"), "H4", f"{rule['name']}: no uri")

    names = [a["name"] for a in actions["actions"]]
    check(len(names) == len(set(names)), "B1", "an action name repeats")
    for action in actions["actions"]:
        name = action["name"]
        check(NAME.fullmatch(name), "B1", f"{name} is not an identifier")
        check("target" not in action, "B3", f"{name} declares a target")
        for rule in action.get("preconditions") or []:
            check(rule in named, "B2", f"{name}: no constraint {rule}")
        found += parameter_problems(name, action.get("parameters") or [], fields)
        affected = Counter((a["dataset"], a.get("operation")) for a in action.get("affects") or [])
        check(max(affected.values(), default=1) == 1, "D4", f"{name}: an affects entry repeats")
        for entry in action.get("affects") or []:
            dataset = entry["dataset"]
            check(dataset in fields, "D1", f"{name}: no dataset {dataset}")
            for field in entry.get("fields") or []:
                check(field in fields.get(dataset, ()), "D2", f"{name}: no field {dataset}.{field}")
            if entry.get("operation") == "delete":
                check("fields" not in entry, "D3", f"{name}: a delete names fields")
        undo = action.get("reversibility")
        if undo:
            kind, other = undo.get("kind"), undo.get("compensating_action")
            check(kind in ("compensating", "irreversible"), "E1", f"{name}: kind {kind}")
            check(kind != "compensating" or other in names, "E2", f"{name}: no action {other}")
            check(kind != "irreversible" or other is None, "E3", f"{name}: undoes an irreversible")
            window = undo.get("window")
            check(window is None or DURATION.match(window), "E4", f"{name}: window {window}")

    parameters = {
        a["name"]: [p.get("name") or p["field"].split(".")[1] for p in a.get("parameters") or []]
        for a in actions["actions"]
    }
    for binding in bindings:
        found += binding_problems(binding, actions["name"], parameters)
    return found


def parameter_problems(
    action: str, parameters: Sequence[Doc], fields: Mapping[str, set[str]]
) -> list[str]:
    found = []
    seen: Counter[str] = Counter()
    by_type: dict[str, list[str]] = {}
    for parameter in parameters:
        projected = parameter.get("field")
        name = parameter.get("name") or (projected or ".").split(".")[1]
        seen[name] += 1
        if projected:
            dataset, _, column = projected.partition(".")
            if column not in fields.get(dataset, ()):
                found.append(f"C1: {action}.{name}: no field {projected}")
            if "datatype" in parameter:
                found.append(f"C3: {action}.{name}: restates the datatype of {projected}")
        elif parameter.get("datatype") in fields:
            found.append(f"C2: {action}.{name}: the datatype is a dataset")
        elif parameter.get("datatype") not in DATATYPES:
            found.append(f"C2: {action}.{name}: no datatype {parameter.get('datatype')}")
        if parameter.get("required") is True and "default" in parameter:
            found.append(f"C5: {action}.{name}: required with a default")
        by_type.setdefault(projected or parameter.get("datatype") or "", []).append(
            parameter.get("description") or ""
        )
    found += [f"C4: {action}.{n}: the name repeats" for n, c in seen.items() if c > 1]
    found += [
        f"C4: {action}: parameters of type {t} share a description"
        for t, said in by_type.items()
        if len(said) != len(set(said))
    ]
    return found


def binding_problems(binding: Doc, actions: str, parameters: Mapping[str, list[str]]) -> list[str]:
    found = []
    if (binding.get("actions_ref") or {}).get("name") != actions:
        found.append(f"A3: {binding['name']} binds another actions document")
    named = Counter(entry["name"] for entry in binding["actions"])
    for entry in binding["actions"]:
        name, target = entry["name"], entry.get("target") or {}
        where = f"{binding['name']}.{name}"
        if name not in parameters or named[name] > 1:
            found.append(f"A3: {where}: not declared once")
        if set(entry) - {"name", "target"}:
            found.append(f"A2: {where}: sets {sorted(set(entry) - {'name', 'target'})}")
        protocols = [p for p in PROTOCOLS if p in target]
        vendors = [x for x in target.get("nonportable_extensions") or [] if x.get("vendor_name")]
        if len(protocols) > 1 or not (protocols or vendors):
            found.append(f"G1: {where}: {protocols or 'no callable'}")
        for protocol in protocols:
            call = target[protocol]
            statements = [s for s in call.get("statements") or [] if str(s).strip()]
            if not all(call.get(k) for k in PROTOCOLS[protocol]) or (
                protocol == "sql" and not statements
            ):
                found.append(f"G2: {where}: {protocol} lacks {PROTOCOLS[protocol]}")
            wire = call.get("parameter_map") or {}
            if set(wire) - set(parameters.get(name, ())) or not all(wire.values()):
                found.append(f"G3: {where}: parameter_map names no parameter or no wire name")
            renamed = [wire.get(p, p) for p in parameters.get(name, ())]
            if len(renamed) != len(set(renamed)):
                found.append(f"G3: {where}: two parameters share a wire name")
            for statement in call.get("statements") or [] if protocol == "sql" else []:
                bad = not STATEMENT.match(statement) or ";" in statement.rstrip().rstrip(";")
                unknown = set(re.findall(r"@(\w+)", statement)) - set(parameters.get(name, ()))
                if bad or unknown:
                    found.append(f"G5: {where}: {statement}")
        if any(SECRET.search(k) for k in keys(target)):
            found.append(f"G6: {where}: a key names a secret")
        for call in (target[p] for p in protocols):
            scopes = (call.get("security") or {}).get("scopes", [])
            if not isinstance(scopes, list) or not all(isinstance(s, str) for s in scopes):
                found.append(f"G8: {where}: scopes are not a list of strings")
    return found


def load(path: Path) -> dict[str, Any]:
    return yaml.safe_load(path.read_text())


def bound(profile: str, repo: Path = REPO) -> dict[str, str]:
    """Each action the profile binds and its vendor callable; refused on any problem."""
    actions, binding = load(repo / ACTIONS), load(repo / str(BINDINGS).format(profile))
    if found := problems(actions, load(repo / bundle.OSSIE), binding):
        raise ValueError("the actions documents break Ossie's checks: " + "; ".join(found))
    return {
        entry["name"]: x["data"]["callable"]
        for entry in binding["actions"]
        for x in entry["target"].get("nonportable_extensions") or []
        if x.get("vendor_name") == "LEDGER_LAB"
    }
