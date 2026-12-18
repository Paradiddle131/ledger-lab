"""The Ossie model of our metrics (`semantics/ossie/`), asked through MetricFlow beside dbt's own.

Every metric and verified query runs on the sample build twice: from dbt's own semantic manifest,
and from the committed Ossie model turned back into one by Apache's dbt converter. `GAPS` lists what
that loses today; a gap that closes fails here too, since it is the trigger for Ossie alone."""

import json
import subprocess
import sys
from collections import Counter
from dataclasses import replace
from typing import Any

import pytest

from semantics import export
from tests.models.dbt_build import Build
from tests.semantics.metric_cli import manifest, mf_query
from tests.semantics.test_verified_queries import QUERIES

KEPT_META = ("version", "owner", "term", "role")
# What the way back loses, by metric and by verified query.
GAPS = {"constant_currency_spend": "dropped"}
QUERY_GAPS = {
    "duplicate-payment-rate-by-month": "the metric's Chicago filter comes back as a CASE inside the"
    " sum, so each month with no Chicago payment returns an extra empty row",
} | {
    q["id"]: "its metric is dropped: a derived metric over two time dimensions has no single"
    " aggregation time dimension to carry across"
    for q in QUERIES
    if q["metric"] == "constant_currency_spend"
}
Block = dict[str, Any]


@pytest.fixture(scope="module")
def round_trip(build: Build, tmp_path_factory: pytest.TempPathFactory) -> Build:
    work = tmp_path_factory.mktemp("ossie")
    (work / "target").mkdir()
    source, target = export.REPO / export.OSSIE, work / "target" / "semantic_manifest.json"
    command = [str(export.CONVERTER), "ossie-to-msi", "-i", str(source), "-o", str(target)]
    done = subprocess.run(command, capture_output=True, text=True, check=False)  # noqa: S603
    assert done.returncode == 0, done.stdout + done.stderr
    return replace(build, cwd=work)


def test_the_committed_ossie_model_is_current() -> None:
    command = [sys.executable, "-m", "semantics.export", "--check"]
    done = subprocess.run(command, cwd=export.REPO, capture_output=True, text=True, check=False)
    assert done.returncode == 0, done.stdout + done.stderr


def meta(metric: Block) -> dict[str, Any]:
    found = (metric.get("config") or {}).get("meta") or {}
    return {k: found.get(k) for k in KEPT_META}


def numbers(build: Build, metric: str, query: Block | None = None) -> Counter[str]:
    group_by = (query or {}).get("group_by") or None
    rows = mf_query(build, [metric], group_by, (query or {}).get("where"))
    return Counter(json.dumps(row, sort_keys=True) for row in rows)


def gaps(original: Build, trip: Build) -> dict[str, str]:
    """Each metric whose Ossie copy is not the same, with what differs."""
    before = {m["name"]: m for m in manifest(original)["metrics"]}
    after = {m["name"]: m for m in manifest(trip)["metrics"]}
    found: dict[str, str] = {}
    for name, metric in before.items():
        if name not in after:
            found[name] = "dropped"
        elif meta(metric) != meta(after[name]):
            found[name] = "meta lost"
        elif numbers(original, name) != numbers(trip, name):
            found[name] = "different numbers"
    return found


def test_the_round_trip_loses_only_the_recorded_gaps(build: Build, round_trip: Build) -> None:
    found = gaps(build, round_trip)
    assert found == GAPS


@pytest.mark.parametrize(
    "query",
    [
        pytest.param(q, marks=pytest.mark.xfail(reason=QUERY_GAPS[q["id"]]))
        if q["id"] in QUERY_GAPS
        else q
        for q in QUERIES
    ],
    ids=[q["id"] for q in QUERIES],
)
def test_each_verified_query_gives_the_same_numbers_through_ossie(
    build: Build, round_trip: Build, query: Block
) -> None:
    assert numbers(round_trip, query["metric"], query) == numbers(build, query["metric"], query)
