"""The release unit: the agent's prompts, model, tools with their policy, and metric definitions,
shipped as one manifest of digests (`operations/release.yaml`).

Digests cover what ships, not bytes: prompts with the glossary they send, queries and the Cedar
schema as words, the policy as JSON, metrics without prose. `python -m operations.release` prints
the tree's."""

import hashlib
import json
from pathlib import Path
from typing import Any

import cedarpy
import yaml

from agent import hosted
from agent.model import SCRIPTED
from agent.policy.tools import POLICIES, SCHEMA

REPO = Path(__file__).resolve().parent.parent
MANIFEST = REPO / "operations" / "release.yaml"
PROSE = frozenset({"description", "label"})


def digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def without_prose(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: without_prose(v) for k, v in value.items() if k not in PROSE}
    if isinstance(value, list):
        return [without_prose(v) for v in value]
    return value


def words(text: str) -> list[str]:
    """Text as its words, without `//` comments: layout and comments are not what ships."""
    return [w for line in text.splitlines() for w in line.split("//", 1)[0].split()]


def components(repo: Path = REPO) -> dict[str, str]:
    semantics = repo / "semantics"
    queries = yaml.safe_load((semantics / "verified_queries.yaml").read_text())
    for query in queries["verified_queries"]:
        query["sql"] = words(query["sql"])
    policy = (repo / POLICIES.relative_to(REPO)).read_text()
    metricflow = [
        without_prose(yaml.safe_load(path.read_text()))
        for path in sorted((semantics / "metricflow").glob("*.yml"))
    ]
    glossary = yaml.safe_load((semantics / "glossary.yaml").read_text())
    prompts = {"system": hosted.SYSTEM, "plan": hosted.PLAN, "step": hosted.STEP}
    return {
        "prompts": digest(prompts | {"glossary": glossary}),
        "tools": digest(
            {
                "queries": queries,
                "policy": json.loads(cedarpy.policies_to_json_str(policy)),
                "schema": words((repo / SCHEMA.relative_to(REPO)).read_text()),
            }
        ),
        "metrics": digest(metricflow),
    }


def mismatches(manifest: dict[str, Any], repo: Path = REPO) -> list[str]:
    """The parts where the tree is not the release the manifest names."""
    found = components(repo)
    wrong = [name for name, value in found.items() if manifest["components"].get(name) != value]
    model = manifest["model"]
    if model != SCRIPTED and not hosted.is_free(model):
        wrong.append("model")
    return wrong


def main() -> None:
    manifest = yaml.safe_load(MANIFEST.read_text())
    print(yaml.safe_dump({**manifest, "components": components()}, sort_keys=False), end="")


if __name__ == "__main__":
    main()
