"""Vendor merges graded by hand (`merges.yaml`), with GLEIF's fuzzy name matcher beside them.

`python -m workflow.merges <warehouse>` asks GLEIF once per merged name and prints the share right
with its 95% interval, GLEIF's verdict per merge and where the two disagree."""

import argparse
import json
import sys
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

import httpx
import yaml

from agent.evals.report import wilson
from workflow.proposals.vendor_merge import matches

LABELS = Path(__file__).with_name("merges.yaml")
FUZZY = "https://api.gleif.org/api/v1/fuzzycompletions"


def gleif_first(name: str) -> str | None:
    """The LEI of GLEIF's first legal-name completion, or None."""
    time.sleep(1)  # one call a second: GLEIF states no limit, so stay gentle
    answer = httpx.get(FUZZY, params={"field": "entity.legalName", "q": name}, timeout=30)
    data = answer.raise_for_status().json()["data"]
    return data[0]["relationships"]["lei-records"]["data"]["id"] if data else None


def verdict(lei: str, names: Sequence[str], first: Callable[[str], str | None]) -> str:
    found = [first(name) for name in names]
    if None in found:
        return "no answer"
    return "right" if all(f == lei for f in found) else "wrong"


def read(path: Path = LABELS) -> dict[str, str]:
    return {row["lei"]: row["label"] for row in yaml.safe_load(path.read_text())}


def compare(
    labels: dict[str, str], names: dict[str, list[str]], first: Callable[[str], str | None]
) -> dict[str, Any]:
    gleif = {lei: verdict(lei, names[lei], first) for lei in labels}
    right = list(labels.values()).count("right")
    low, high = wilson(right, len(labels))
    return {
        "labelled": len(labels),
        "right": right,
        "low": round(low, 4),
        "high": round(high, 4),
        "gleif": {v: list(gleif.values()).count(v) for v in ("right", "wrong", "no answer")},
        "disagree": sorted(k for k, v in labels.items() if (v == "right") != (gleif[k] == "right")),
    }


def names(warehouse: Path) -> dict[str, list[str]]:
    return {m.lei: [n for n, _, _ in m.names] for m in matches(warehouse, "chicago")}


def main(argv: Sequence[str]) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("warehouse", type=Path)
    warehouse = parser.parse_args(argv).warehouse
    print(json.dumps(compare(read(), names(warehouse), gleif_first), indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
