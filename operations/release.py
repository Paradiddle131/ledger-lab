"""The release unit: the agent's prompts, its model, its tools with their policy, and the metric
definitions, shipped together as one manifest of digests (`operations/release.yaml`).

A digest is over what each part means, not its bytes: prompt strings, parsed queries, the Cedar
policy as JSON, metrics without their prose. `python -m operations.release` prints the tree's."""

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


def components(repo: Path = REPO) -> dict[str, str]:
    queries = yaml.safe_load((repo / "semantics" / "verified_queries.yaml").read_text())
    policy = (repo / POLICIES.relative_to(REPO)).read_text()
    metrics = {
        m["name"]: without_prose(m)
        for path in sorted((repo / "semantics" / "metricflow").glob("*.yml"))
        for m in yaml.safe_load(path.read_text()).get("metrics", [])
    }
    return {
        "prompts": digest({"system": hosted.SYSTEM, "plan": hosted.PLAN, "step": hosted.STEP}),
        "tools": digest(
            {
                "queries": queries,
                "policy": json.loads(cedarpy.policies_to_json_str(policy)),
                "schema": (repo / SCHEMA.relative_to(REPO)).read_text().split(),
            }
        ),
        "metrics": digest(metrics),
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
