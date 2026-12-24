"""Every figure a verified query answers traces, column by column, to a pinned source.

sqlglot follows each verified query's output columns through the compiled models
to the seeds it reads. A sample seed stands in for its source, pinned by its SHA-256 in
`ingest/sources.yaml` or posted from pinned sources (`posted_from`); git pins other seeds and a
model's own labels.
"""

import json
import re
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

import duckdb
import pytest
import sqlglot
import yaml
from sqlglot import exp
from sqlglot.lineage import lineage

from ingest.chicago import options
from ingest.erp import extract
from semantics import bundle
from tests.models.dbt_build import Build, git_out

REPO = Path(__file__).resolve().parents[2]
SAMPLE = re.compile(r"landed_or_sample\('([^']+)',\s*'([^']+)',\s*'([^']+)'\)")
LANDED = re.compile(r"/([a-z0-9{}-]+)'\)")

Leaves = set[tuple[str, str]]
WRITTEN = "written in a model"


def sources_yaml() -> dict[str, Any]:
    return yaml.safe_load((REPO / "ingest" / "sources.yaml").read_text())["sources"]


def tracer(build: Build) -> Callable[[str], dict[str, Leaves]]:
    """Each verified query's output columns as their (seed, column) leaves."""
    manifest = json.loads((build.database.parent / "target" / "manifest.json").read_text())
    nodes = [n for n in manifest["nodes"].values() if n["resource_type"] == "model"]
    compiled = {n["alias"]: n["compiled_code"] for n in nodes}
    with duckdb.connect(str(build.database), read_only=True) as db:
        found = db.execute("select table_name, column_name, data_type from duckdb_columns()")
        schema: dict[str, dict[str, str]] = {}
        for table, column, kind in found.fetchall():
            schema.setdefault(table, {})[column] = kind
    memo: dict[tuple[str, str], Leaves] = {}

    def leaves(sql: str, column: str) -> Leaves:
        node = lineage(column, sql, schema=schema, dialect="duckdb")
        ends = [n for n in node.walk() if not n.downstream]
        return {
            (n.expression.name, n.name.split(".")[-1])
            for n in ends
            if isinstance(n.expression, exp.Table)
        } | {
            (WRITTEN, n.expression.sql())
            for n in ends
            if isinstance(n.expression, exp.Alias)
            and isinstance(n.expression.this, exp.Literal)
            and n.expression.this.is_string
        }

    def follow(table: str, column: str) -> Leaves:
        if table not in compiled:
            return {(table, column)}
        if (table, column) not in memo:
            memo[(table, column)] = set()
            memo[(table, column)] = {
                leaf for t, c in leaves(compiled[table], column) for leaf in follow(t, c)
            }
        return memo[(table, column)]

    def trace(sql: str) -> dict[str, Leaves]:
        tree = sqlglot.parse_one(sql, read="duckdb")
        assert isinstance(tree, exp.Query), sql
        selects = tree.selects
        return {
            s.alias_or_name: {
                leaf for t, c in leaves(sql, s.alias_or_name) for leaf in follow(t, c)
            }
            for s in selects
        }

    return trace


def stand_ins(build: Build) -> dict[str, str]:
    """Each sample seed by the landed file it stands in for."""
    manifest = json.loads((build.database.parent / "target" / "manifest.json").read_text())
    files = {}
    for s in manifest["sources"].values():
        where = s["config"].get("external_location") or s["meta"]["external_location"]
        (file,) = LANDED.findall(where)
        files[(s["source_name"], s["name"])] = file.replace("{name}", s["name"])
    return {
        seed: files[(source, table)]
        for n in manifest["nodes"].values()
        for source, table, seed in SAMPLE.findall(n.get("raw_code", ""))
    }


def posted_from() -> dict[str, list[str]]:
    """The landed tables made from other sources' rows (`posted_from` in their meta)."""
    found = yaml.safe_load(
        (
            REPO / "models" / "models" / "intermediate" / "vendors" / "_vendors__sources.yml"
        ).read_text()
    )
    return {
        t["name"]: t["config"]["meta"]["posted_from"]
        for s in found["sources"]
        for t in s["tables"]
        if "posted_from" in t.get("config", {}).get("meta", {})
    }


def pinned(source: str, sources: Mapping[str, Any], posted: Mapping[str, list[str]]) -> bool:
    """A source, or every member of its set, has a SHA-256; a posted one's origins do."""
    if source == options.NAME and not re.fullmatch("[0-9a-f]{64}", options.SHA256):
        return False
    if source in posted:
        return all(pinned(s, sources, posted) for s in posted[source])
    members = [v for k, v in sources.items() if k == source or k.startswith(f"{source}-")]
    return bool(members) and all(v.get("sha256") for v in members)


def unpinned(
    build: Build, sources: Mapping[str, Any], posted: Mapping[str, list[str]]
) -> list[str]:
    """Each (query, column) whose leaves hold a seed nothing pins."""
    trace, seeds = tracer(build), stand_ins(build)
    tracked = set(git_out("ls-files", "models/seeds").split())
    committed = {Path(p).stem for p in tracked if p.endswith(".csv")}
    out = []
    for query in bundle.verified(REPO)["verified_queries"]:
        for column, found in trace(query["sql"]).items():
            for seed, _ in found:
                ok = (
                    pinned(seeds[seed], sources, posted)
                    if seed in seeds
                    else seed in committed or seed == WRITTEN
                )
                if not ok:
                    out.append(f"{query['id']}.{column} reads {seeds.get(seed, seed)}")
    return out


def test_every_verified_query_column_traces_to_pinned_sources(build: Build) -> None:
    trace = tracer(build)
    pairs = [
        (q["id"], c, found)
        for q in bundle.verified(REPO)["verified_queries"]
        for c, found in trace(q["sql"]).items()
    ]
    assert len(pairs) == 33
    assert [f"{q}.{c}" for q, c, found in pairs if not found] == []
    assert unpinned(build, sources_yaml(), posted_from()) == []
    assert posted_from() == {
        extract.NAME: list(extract.POSTED_FROM),
        options.NAME: [options.SOURCE],
    }


@pytest.mark.parametrize("change", ["no-checksum", "no-declared-hop"])
def test_a_verified_query_reading_an_unpinned_source_fails(build: Build, change: str) -> None:
    sources, posted = sources_yaml(), posted_from()
    if change == "no-checksum":
        sources["chicago-payments"] = {**sources["chicago-payments"], "sha256": None}
    else:
        posted = {}
    found = unpinned(build, sources, posted)
    reads = "chicago-payments" if change == "no-checksum" else "erp-journal-lines"
    assert any(line.endswith(f"reads {reads}") for line in found)
