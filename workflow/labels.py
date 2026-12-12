"""How often each proposal rule is right on real flags, from a hand-labelled sample.

`python -m workflow.labels` prints the share right per rule with its 95% interval, from
`labels.yaml`. `--draw <warehouse>` prints a new unlabelled sample, flags drawn per rule by
seed. A label says whether its rule was right about that payment."""

import argparse
import json
import random
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import yaml

from agent.evals.report import wilson
from workflow.proposals import duplicates, over_award

LABELS = Path(__file__).with_name("labels.yaml")
RULES = (*duplicates.RULES, "over_award")
# A payment is named by its key's first characters: a whole key reads as a secret to the scan.
PREFIX = 8


def flagged(warehouse: Path) -> dict[str, tuple[str, ...]]:
    found = {f.payment: f.rules for f in duplicates.flags(warehouse)}
    for flag in over_award.flags(warehouse):
        found[flag.payment] = (*found.get(flag.payment, ()), "over_award")
    return found


def draw(warehouse: Path, per_rule: int, seed: int) -> list[dict[str, str]]:
    found = flagged(warehouse)
    rows = []
    for rule in RULES:
        pool = sorted(k for k, rules in found.items() if rule in rules)
        pick = random.Random(f"{seed}:{rule}")  # noqa: S311 a sample, not a secret
        for key in pick.sample(pool, min(per_rule, len(pool))):
            rows.append({"payment": key[:PREFIX], "rule": rule, "label": "", "reason": ""})
    return rows


def read(path: Path = LABELS) -> list[dict[str, str]]:
    return yaml.safe_load(path.read_text())


def report(rows: Sequence[dict[str, str]]) -> list[dict[str, Any]]:
    out = []
    for rule in RULES:
        labels = [r["label"] for r in rows if r["rule"] == rule]
        right = labels.count("right")
        low, high = wilson(right, len(labels))
        row = {"rule": rule, "labelled": len(labels), "right": right}
        out.append(row | {"low": round(low, 4), "high": round(high, 4)})
    return out


def main(argv: Sequence[str]) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--draw", type=Path, metavar="WAREHOUSE", help="draw a new sample")
    parser.add_argument("--per-rule", type=int, default=25)
    parser.add_argument("--seed", type=int, default=0)
    args = parser.parse_args(argv)
    if args.draw:
        print(yaml.safe_dump(draw(args.draw, args.per_rule, args.seed), sort_keys=False), end="")
    else:
        print(json.dumps(report(read()), indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
