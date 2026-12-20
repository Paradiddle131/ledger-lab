"""Read the OKF bundle, `semantics/okf/`, into the glossary and verified-query records."""

import hashlib
import json
import re
from pathlib import Path
from typing import Any

import yaml

BUNDLE = Path("semantics") / "okf"
MODEL = BUNDLE / "model.md"
OSSIE = BUNDLE / "ledger_lab.ossie.yaml"
Block = dict[str, Any]
SEE_ALSO = re.compile(r"\]\(/terms/([a-z0-9-]+)\.md\)")
SQL = re.compile(r"^# Computation\n\n```sql\n(.*?)```$", re.MULTILINE | re.DOTALL)
X = "x-ledger-lab-"
PIN = re.compile(r"^semantic_model_version: .*$", re.MULTILINE)


class BundleError(Exception):
    """A concept breaks the bundle's layout; the message names the file."""


def front(path: Path) -> tuple[Block, str]:
    """A concept's frontmatter and body, its body's blank edge lines stripped."""
    parts = path.read_text().split("---\n", 2)
    if len(parts) != 3 or parts[0]:
        raise BundleError(f"{path.name} has no frontmatter")
    head = yaml.safe_load(parts[1])
    return (head if isinstance(head, dict) else {}), parts[2].strip("\n")


def concept(path: Path) -> tuple[Block, str]:
    head, body = front(path)
    if not head.get("type"):
        raise BundleError(f"{path.name} has no type")
    return head, body


def concepts(repo: Path, folder: str) -> list[tuple[str, Block, str]]:
    return [(p.stem, *concept(p)) for p in sorted((repo / BUNDLE / folder).glob("*.md"))]


def labels(head: Block) -> Block:
    """The entry labels kcmd pushes from `extra.resource.labels`."""
    return ((head.get("extra") or {}).get("resource") or {}).get("labels") or {}


def glossary(repo: Path) -> Block:
    terms = []
    for slug, head, body in concepts(repo, "terms"):
        term = {"id": slug, "term": head.get("title"), "definition": head.get("description")}
        if "owner" in labels(head):
            term["owner"] = labels(head)["owner"]
        if body:
            term["see_also"] = SEE_ALSO.findall(body)
        terms.append(term)
    return {"terms": terms}


def verified(repo: Path) -> Block:
    queries = []
    for slug, head, body in concepts(repo, "computations"):
        sql = SQL.search(body)
        query = {"id": slug, "question": head.get("title")}
        query |= {k: labels(head).get(k) for k in ("metric", "owner")}
        # A label holds text only.
        version = str(labels(head).get("version"))
        query["version"] = int(version) if version.isdigit() else None
        query["group_by"] = head.get(f"{X}group-by")
        if f"{X}where" in head:
            query["where"] = head[f"{X}where"]
        query["sql"] = sql.group(1) if sql else None
        queries.append(query)
    return {"verified_queries": queries}


def version(model: str) -> str:
    return "sha256:" + hashlib.sha256(model.encode()).hexdigest()


def pinned(repo: Path) -> list[Path]:
    """The concepts that pin the model: the model's own and each metric's."""
    return [repo / MODEL, *sorted((repo / BUNDLE / "metrics").glob("*.md"))]


def stale_pin(repo: Path, model: str) -> str | None:
    for path in pinned(repo):
        head, name = concept(path)[0], path.relative_to(repo)
        if head.get("semantic_model") != f"/{OSSIE.name}":
            return f"{name} names another model ({head.get('semantic_model')})"
        if head.get("semantic_model_version") != version(model):
            return f"{name} pins another model ({head.get('semantic_model_version')})"
    return None


def pin(repo: Path, model: str) -> None:
    for path in pinned(repo):
        path.write_text(PIN.sub(f"semantic_model_version: {version(model)}", path.read_text(), 1))


def context(path: Path, model: Path) -> Block:
    """The metric context at `path`, refused unless it was written with the model at `model`."""
    found = json.loads(path.read_text(encoding="utf-8"))
    if found.get("semantic_model_version") != version(model.read_text()):
        raise BundleError(f"{path.name} is stale against {OSSIE}: run `python -m semantics.export`")
    return found
