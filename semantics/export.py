"""Write the metric context, `semantics/context.json`, that the agent and catalog read, and the
metrics as an Apache Ossie model in the OKF bundle (`semantics/bundle.py`).

Metrics come from dbt's parse, as the metric-versions gate reads it, turned into Ossie by Apache's
dbt converter. The bundle's glossary and verified queries are checked against their schemas, and
its pin against the model."""

import json
import sys
import tempfile
from pathlib import Path
from typing import Any

import yaml
from jsonschema import Draft202012Validator
from metricflow_semantics.model.dbt_manifest_parser import (
    parse_manifest_from_dbt_generated_manifest,
)
from ossie import OssieSemanticModel
from ossie_dbt.converter_issues import ConverterIssue
from ossie_dbt.msi_to_ossie import MSIToOssieConverter

from semantics import bundle, versions

REPO = Path(__file__).resolve().parents[1]
CONTEXT = Path("semantics") / "context.json"
OSSIE = bundle.OSSIE
GLOSSARY = Path("semantics") / "glossary.schema.json"
VERIFIED = Path("semantics") / "verified_queries.schema.json"
READERS = {GLOSSARY: bundle.glossary, VERIFIED: bundle.verified}
META = ("version", "owner", "term", "role")
# The model's hash, which the agent checks.
PIN = "semantic_model_version"
OWN = ("label", "type", "type_params", "filter", "time_granularity")
RESOLVED = {"input_measures"}
Block = dict[str, Any]


class ExportError(Exception):
    """Raised when the export cannot be written; the message names each problem."""


def pruned(value: Any) -> Any:
    """The value with every null, empty list and empty mapping removed, at every depth."""
    if isinstance(value, dict):
        kept = {str(k): pruned(v) for k, v in value.items() if k not in RESOLVED}
        return {k: v for k, v in kept.items() if v not in (None, [], {})}
    if isinstance(value, list):
        return [pruned(v) for v in value]
    return value


def checked(repo: Path, schema: Path) -> Block:
    """The bundle's records that `schema` describes, checked against it."""
    try:
        doc = READERS[schema](repo)
    except bundle.BundleError as e:
        raise ExportError(f"{bundle.BUNDLE}: {e}") from e
    errors = sorted(
        f"{'/'.join(map(str, e.absolute_path)) or '<root>'}: {e.message}"
        for e in Draft202012Validator(json.loads((repo / schema).read_text())).iter_errors(doc)
    )
    if errors:
        raise ExportError(f"{bundle.BUNDLE} breaks {schema.name}: {'; '.join(errors)}")
    return doc


def parsed(repo: Path) -> Block:
    """dbt's semantic manifest of the tree."""
    with tempfile.TemporaryDirectory(prefix="metric-context-") as scratch:
        tree = Path(scratch) / "tree"
        tree.mkdir()
        try:
            versions.export_working(repo, tree)
            manifest, _ = versions.parse(tree, Path(scratch), "working")
        except versions.Unreadable as e:
            raise ExportError(f"the metrics cannot be read: {e}") from e
    return manifest


def ossie(manifest: Block) -> tuple[str, list[str]]:
    """The Ossie model and the converter's issues, as `<metric>: <issue>`."""
    # dbt keeps the file system's order, which differs by machine.
    ordered = manifest | {
        k: sorted(manifest.get(k) or [], key=lambda x: x["name"])
        for k in ("semantic_models", "metrics")
    }
    semantic = parse_manifest_from_dbt_generated_manifest(json.dumps(ordered))
    result = MSIToOssieConverter().convert(semantic)
    return written(result.output), issues(result.issues)


def written(model: OssieSemanticModel) -> str:
    """The model as Ossie YAML in PyYAML's own string styles: datacontract, once imported,
    registers its own on `yaml.SafeDumper`, which the Ossie writer extends."""
    registered = yaml.SafeDumper.yaml_representers
    yaml.SafeDumper.yaml_representers = yaml.representer.SafeRepresenter.yaml_representers
    try:
        return model.to_ossie_yaml()
    finally:
        yaml.SafeDumper.yaml_representers = registered


def issues(found: list[ConverterIssue]) -> list[str]:
    return sorted(f"{i.element_name}: {i.issue_type.name}" for i in found)


def build(metrics: list[Block], glossary: Block, verified: Block) -> Block:
    """The context built from the parsed metrics, glossary and verified queries; ExportError on
    inconsistency."""
    terms = {t["id"]: t for t in glossary["terms"]}
    problems: list[str] = []
    entries: dict[str, Block] = {}
    for metric in metrics:
        name = metric["name"]
        meta = (metric.get("config") or {}).get("meta") or {}
        entry = {k: metric.get(k) for k in OWN}
        description = metric.get("description")
        entry["description"] = description.strip() if isinstance(description, str) else None
        entry |= {k: meta.get(k) for k in META}
        if meta.get("term") not in terms:
            problems.append(f"metric {name}'s term {meta.get('term')} is not in the glossary")
        entry["verified_queries"] = []
        entries[name] = entry
    for query in sorted(verified["verified_queries"], key=lambda q: q["id"]):
        qid, name = query["id"], query["metric"]
        entry = entries.get(name)
        if entry is None:
            problems.append(f"verified query {qid}'s metric {name} is not defined")
            continue
        for key in ("version", "owner"):
            if query[key] != entry[key]:
                problems.append(
                    f"verified query {qid} has {key} {query[key]}, but {name} has {entry[key]}"
                )
        said = ("id", "question", "group_by", "where", "sql")
        entry["verified_queries"].append({k: query.get(k) for k in said})
    if problems:
        raise ExportError("; ".join(problems))
    glossary_out = {
        tid: {k: v for k, v in term.items() if k != "id"} for tid, term in terms.items()
    }
    return pruned({"metrics": entries, "glossary": glossary_out})


def context(repo: Path = REPO) -> Block:
    """The tree's metric context, as built from the parse."""
    glossary = checked(repo, GLOSSARY)
    verified = checked(repo, VERIFIED)
    manifest = parsed(repo)
    found = build(manifest.get("metrics") or [], glossary, verified)
    return found | {PIN: bundle.version(ossie(manifest)[0])}


def render(found: Block) -> str:
    """The context as the file holds it."""
    return json.dumps(found, indent=2, sort_keys=True, ensure_ascii=False) + "\n"


def differences(committed: str | None, fresh: Block) -> list[str]:
    """How the committed file differs from the fresh context, by section and name."""
    if committed is None:
        return [f"{CONTEXT} is missing"]
    if committed == render(fresh):
        return []
    try:
        old = json.loads(committed)
    except json.JSONDecodeError:
        return [f"{CONTEXT} is not JSON"]
    if not isinstance(old, dict):
        return [f"{CONTEXT} is not a JSON object"]
    found: list[str] = []
    for section in sorted(old.keys() | fresh.keys()):
        was, now = old.get(section), fresh.get(section)
        if not isinstance(was, dict) or not isinstance(now, dict):
            if was != now:
                found.append(f"{section}: differs")
            continue
        for name in sorted(was.keys() | now.keys()):
            if name not in was:
                found.append(f"{section}.{name}: in a fresh export, not in the committed file")
            elif name not in now:
                found.append(f"{section}.{name}: in the committed file, not in a fresh export")
            elif was[name] != now[name]:
                found.append(f"{section}.{name}: differs from a fresh export")
    return found or [f"{CONTEXT}'s text differs from what the export writes, its entries agree"]


def main(argv: list[str], repo: Path = REPO) -> int:
    if argv not in ([], ["--check"]):
        print("usage: python -m semantics.export [--check]", file=sys.stderr)
        return 2
    try:
        manifest = parsed(repo)
        fresh = build(
            manifest.get("metrics") or [], checked(repo, GLOSSARY), checked(repo, VERIFIED)
        )
        model, lost = ossie(manifest)
        fresh[PIN] = bundle.version(model)
    except ExportError as e:
        print(f"metric context: {e}", file=sys.stderr)
        return 1
    target, ossie_file = repo / CONTEXT, repo / OSSIE
    if argv == ["--check"]:
        committed = target.read_text() if target.is_file() else None
        found = differences(committed, fresh)
        if not ossie_file.is_file() or yaml.safe_load(ossie_file.read_text()) != yaml.safe_load(
            model
        ):
            found.append(f"{OSSIE} differs from what the converter writes")
        committed_model = ossie_file.read_text() if ossie_file.is_file() else ""
        found += [stale] if (stale := bundle.stale_pin(repo, committed_model)) else []
        if found:
            lines = "\n".join(f"- {line}" for line in found)
            print(
                f"metric context: stale against the definitions:\n{lines}\n"
                "Run `uv run python -m semantics.export` and commit the result.",
                file=sys.stderr,
            )
            return 1
        print(f"metric context: {CONTEXT} is current ({len(fresh['metrics'])} metrics)")
        return 0
    target.write_text(render(fresh))
    ossie_file.write_text(model)
    bundle.pin(repo, model)
    print(f"metric context: wrote {CONTEXT} and {OSSIE} ({len(fresh['metrics'])} metrics)")
    for line in lost:
        print(f"Ossie converter: {line}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
