"""Read the OKF bundle, `semantics/okf/`: glossary terms, verified queries and the model's pin.

A term is `terms/<id>.md`, a verified query `computations/<id>.md` (an OKF Attested Computation),
and `model.md` pins the Ossie model by its sha256. Each reader returns the records the export and
the tests check against their schemas."""

import hashlib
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
    """Raised when a concept breaks the bundle's layout; the message names the file."""


def concept(path: Path) -> tuple[Block, str]:
    """A concept's frontmatter and body."""
    text = path.read_text()
    parts = text.split("---\n", 2)
    if len(parts) != 3 or parts[0]:
        raise BundleError(f"{path.name} has no frontmatter")
    head = yaml.safe_load(parts[1])
    if not isinstance(head, dict) or not head.get("type"):
        raise BundleError(f"{path.name} has no type")
    return head, parts[2].strip("\n")


def concepts(repo: Path, folder: str) -> list[tuple[str, Block, str]]:
    return [(p.stem, *concept(p)) for p in sorted((repo / BUNDLE / folder).glob("*.md"))]


def glossary(repo: Path) -> Block:
    terms = []
    for slug, head, body in concepts(repo, "terms"):
        definition, _, rest = body.partition("\n\n")
        term = {"id": slug, "term": head.get("title"), "definition": definition}
        if f"{X}owner" in head:
            term["owner"] = head[f"{X}owner"]
        if rest:
            term["see_also"] = SEE_ALSO.findall(rest)
        terms.append(term)
    return {"terms": terms}


def verified(repo: Path) -> Block:
    queries = []
    for slug, head, body in concepts(repo, "computations"):
        sql = SQL.search(body)
        query = {"id": slug, "question": head.get("title")}
        query |= {k: head.get(f"{X}{k.replace('_', '-')}") for k in ("metric", "version", "owner")}
        query["group_by"] = head.get(f"{X}group-by")
        if f"{X}where" in head:
            query["where"] = head[f"{X}where"]
        query["sql"] = sql.group(1) if sql else None
        queries.append(query)
    return {"verified_queries": queries}


def version(model: str) -> str:
    return "sha256:" + hashlib.sha256(model.encode()).hexdigest()


def stale_pin(repo: Path, model: str) -> str | None:
    """What is wrong when `model.md` pins another model than `model`'s text, else None."""
    pinned = concept(repo / MODEL)[0].get("semantic_model_version")
    return None if pinned == version(model) else f"{MODEL} pins another model ({pinned})"


def pin(repo: Path, model: str) -> None:
    path = repo / MODEL
    path.write_text(PIN.sub(f"semantic_model_version: {version(model)}", path.read_text(), 1))
