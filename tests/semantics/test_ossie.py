"""Metrics and verified queries through the committed Ossie model and through dbt's own manifest.

A closed gap fails here: it is the trigger for Ossie alone."""

import json
import subprocess
import sys
from collections import Counter
from dataclasses import replace
from typing import Any

import pytest
import yaml
from ossie import OssieSemanticModel
from ossie_dbt.ossie_to_msi import OssieToMSIConverter

from semantics import export
from tests.models.dbt_build import Build
from tests.semantics.metric_cli import manifest, mf_query
from tests.semantics.test_verified_queries import QUERIES

GAPS = {
    "constant_currency_spend": "dropped: AGG_TIME_DIMENSION_LOSS, UNSUPPORTED_METRIC_EXPRESSION",
    "duplicate_payment_rate": "different numbers: duplicate-payment-rate-by-month",
}
Block = dict[str, Any]


@pytest.fixture(scope="module")
def round_trip(build: Build, tmp_path_factory: pytest.TempPathFactory) -> tuple[Build, list[str]]:
    work = tmp_path_factory.mktemp("ossie")
    (work / "target").mkdir()
    model = yaml.safe_load((export.REPO / export.OSSIE).read_text())
    result = OssieToMSIConverter().convert(OssieSemanticModel.model_validate(model, by_alias=True))
    text = result.output.json(by_alias=True, exclude_none=True, indent=2)
    (work / "target" / "semantic_manifest.json").write_text(text)
    return replace(build, cwd=work), export.issues(result.issues)


def test_the_committed_ossie_model_is_current() -> None:
    command = [sys.executable, "-m", "semantics.export", "--check"]
    done = subprocess.run(command, cwd=export.REPO, capture_output=True, text=True, check=False)
    assert done.returncode == 0, done.stdout + done.stderr


def meta(metric: Block) -> list[Any]:
    found = (metric.get("config") or {}).get("meta") or {}
    return [found.get(k) for k in export.META]


def numbers(build: Build, metric: str, query: Block) -> Counter[str]:
    rows = mf_query(build, [metric], query.get("group_by") or None, query.get("where"))
    return Counter(json.dumps(row, sort_keys=True) for row in rows)


def status(metric: Block, original: Build, trip: Build, warned: list[str]) -> str:
    name = metric["name"]
    after = {m["name"]: m for m in manifest(trip)["metrics"]}
    if name not in after:
        return f"dropped: {', '.join(warned) or 'no warning'}"
    if meta(metric) != meta(after[name]):
        return "meta lost"
    queries = [q for q in QUERIES if q["metric"] == name] or [{"id": "total"}]
    differ = [q["id"] for q in queries if numbers(original, name, q) != numbers(trip, name, q)]
    return f"different numbers: {', '.join(differ)}" if differ else "same"


def test_each_metric_gives_the_same_numbers_through_ossie_but_the_recorded_gaps(
    build: Build, round_trip: tuple[Build, list[str]]
) -> None:
    trip, back = round_trip
    lines = export.ossie(manifest(build))[1] + back
    found = {}
    for metric in manifest(build)["metrics"]:
        warned = sorted(
            line.split(": ")[1] for line in lines if line.startswith(f"{metric['name']}:")
        )
        said = status(metric, build, trip, warned)
        if said != "same":
            found[metric["name"]] = said
    assert found == GAPS
