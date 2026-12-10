"""Fail when a data product's dataset on BigQuery holds a table its catalogue does not name.

Run after a BigQuery build: `uv run python -m tests.models.bigquery_placement`
(`make warehouse-parity` runs it). Only the build's outcome shows where a model landed."""

import json
import os
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import yaml

from access.row_policies import copies
from ingest.bucket import lab_project
from ingest.load import location
from tests.models.bigquery_parity import bq

ACCESS = Path(__file__).resolve().parents[2] / "access"


def catalogued(catalogue: Mapping[str, Any], columns: Mapping[str, Any]) -> dict[str, set[str]]:
    """Each product's dataset and the tables it may hold: its own, or their governed copies."""
    found = {}
    for product in catalogue["data_products"]:
        found[product["id"].replace("-", "_")] = (
            set() if product["scope"] == "entity" else set(product.get("tables", []))
        )
    for copy in copies(catalogue, columns):
        found[copy.dataset].add(copy.table)
    return found


def unrouted(expected: Mapping[str, set[str]], listed: Mapping[str, set[str]]) -> list[str]:
    return sorted(f"{d}.{t}" for d, tables in listed.items() for t in tables - expected[d])


def main() -> int:
    expected = catalogued(
        yaml.safe_load((ACCESS / "personas.yaml").read_text()),
        yaml.safe_load((ACCESS / "columns.yaml").read_text()),
    )
    project, where = lab_project(os.environ), location(os.environ)
    listed = {
        dataset: {
            str(t["tableReference"]["tableId"])
            for t in json.loads(
                bq(project, where, "--format=json", "ls", "--max_results=1000", dataset) or "[]"
            )
        }
        for dataset in expected
    }
    extra = unrouted(expected, listed)
    for name in extra:
        print(f"{name}: in a product's dataset but not in its catalogue", file=sys.stderr)
    print(f"{len(expected)} product datasets listed, {len(extra)} tables nothing routed there")
    return 1 if extra else 0


if __name__ == "__main__":
    sys.exit(main())
