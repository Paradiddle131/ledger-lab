"""The committed Ossie model, back through Apache's converter and through its lowering (`ost`).

A closed gap fails here: it is the trigger for Ossie alone."""

import json
import re
import subprocess
import sys
from collections import Counter
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
import sqlglot
import yaml
from ossie import OssieSemanticModel
from ossie_dbt.ossie_to_msi import OssieToMSIConverter
from ossie_ost.expander import Catalog, expand
from ossie_ost.lowering import lower
from sqlglot import exp

from semantics import export
from tests.models.dbt_build import Build
from tests.semantics.metric_cli import manifest, mf_query
from tests.semantics.test_metrics import invented_contracts
from tests.semantics.test_verified_queries import BY_ID, CONTRACT_QUERIES, QUERIES, run_sql

GAPS = {
    "constant_currency_spend": "dropped: AGG_TIME_DIMENSION_LOSS, UNSUPPORTED_METRIC_EXPRESSION",
    "duplicate_payment_rate": "different numbers: duplicate-payment-rate-by-month",
}
FIELD_EXPRESSIONS = "view expander does not support field expressions yet"
# Ossie has no time grain: grouped by day.
LOWERING_GAPS = {
    "duplicate-payment-rate-by-month": "different rows",
    "spend-against-award-by-approval-year": "different rows",
    "spend-against-award-by-approval-year over invented contracts": "different rows",
}
DAY = re.compile(r"\{\{ TimeDimension\('(\w+)', 'day'\) \}\} (>=|<) '([\d-]+)'")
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


def lowering_model() -> OssieSemanticModel:
    """Field expressions moved into each source query: ost's expander takes none yet."""
    model = yaml.safe_load((export.REPO / export.OSSIE).read_text())
    for dataset in model["datasets"]:
        columns = [f"{f['expression']['sql']} AS {f['name']}" for f in dataset["fields"]]
        dataset["source"] = f"SELECT {', '.join(columns)} FROM {dataset['source']}"  # noqa: S608 - the committed model's own SQL
        for field in dataset["fields"]:
            field["expression"] = {"sql": field["name"]}
    return OssieSemanticModel.model_validate(model, by_alias=True)


def wide_table_query(
    model: OssieSemanticModel, query: Block, times: dict[str, str]
) -> dict[str, Any]:
    """The query in Ossie's wide-table form; `metric_time` is its dataset's time field."""
    dataset = {d.primary_key[0]: d.name for d in model.datasets if d.primary_key}
    (metric,) = (m for m in model.metrics or [] if m.name == query["metric"])
    (home,) = {c.table for c in sqlglot.parse_one(metric.expression.sql or "").find_all(exp.Column)}

    def field(name: str) -> str:
        entity, column = name.split("__", 1)
        return f"{home}.{times[home]}" if entity == "metric_time" else f"{dataset[entity]}.{column}"

    wide: dict[str, Any] = {"metrics": [query["metric"]]}
    if query["group_by"]:
        wide["dimensions"] = [field(g) for g in query["group_by"]]
    if where := query.get("where"):
        bounds = DAY.findall(where)
        assert bounds and len(bounds) == where.count("TimeDimension"), where
        wide["filters"] = [" AND ".join(f"{field(n)} {op} DATE '{d}'" for n, op, d in bounds)]
    return wide


def cells(rows: list[tuple[Any, ...]]) -> Counter[tuple[Any, ...]]:
    return Counter(
        tuple(
            round(float(c), 9) if isinstance(c, int | float) or hasattr(c, "as_tuple") else c
            for c in row
        )
        for row in rows
    )


def answered(model: OssieSemanticModel, build: Build, query: Block, times: dict[str, str]) -> str:
    """`same`, `different rows` or ost's error."""
    try:
        lowering = lower(model, json.dumps(wide_table_query(model, query, times)))
        sql = expand(lowering.sql, Catalog({model.name: lowering.model}), generated=True)
    except ValueError as error:
        return str(error).split(":")[0]
    same = cells(run_sql(build, sql)[1]) == cells(run_sql(build, query["sql"])[1])
    return "same" if same else "different rows"


def test_each_verified_query_gives_the_same_rows_through_ossies_lowering_but_the_recorded_gaps(
    build: Build, tmp_path: Path
) -> None:
    times = {
        m["name"]: m["defaults"]["agg_time_dimension"] for m in manifest(build)["semantic_models"]
    }
    committed = OssieSemanticModel.from_ossie_yaml((export.REPO / export.OSSIE).read_text())
    raw = {q["id"]: answered(committed, build, q, times) for q in QUERIES}
    assert raw == dict.fromkeys(raw, FIELD_EXPRESSIONS)
    model, invented = lowering_model(), invented_contracts(build, tmp_path)
    found = {q["id"]: answered(model, build, q, times) for q in QUERIES}
    found |= {
        f"{qid} over invented contracts": answered(model, invented, BY_ID[qid], times)
        for qid in CONTRACT_QUERIES
    }
    assert {k: v for k, v in found.items() if v != "same"} == LOWERING_GAPS


def test_the_model_is_written_alike_after_another_library_restyles_yaml(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def literal(dumper: yaml.SafeDumper, value: str) -> yaml.ScalarNode:
        return dumper.represent_scalar("tag:yaml.org,2002:str", value, style="|")

    model = OssieSemanticModel.from_ossie_yaml((export.REPO / export.OSSIE).read_text())
    plain = export.written(model)
    restyled = yaml.SafeDumper.yaml_representers | {str: literal}
    monkeypatch.setattr(yaml.SafeDumper, "yaml_representers", restyled)
    assert export.written(model) == plain == (export.REPO / export.OSSIE).read_text()


def test_ossies_query_has_no_time_grain_yet() -> None:
    """The trigger for the time queries: red the day ost takes a grain."""
    query = {"metrics": ["duplicate_payment_rate"]}
    query["dimensions"] = [{"field": "payments.payment_date", "grain": "month"}]
    with pytest.raises(ValueError, match="E_INVALID_QUERY.*grain"):
        lower(lowering_model(), json.dumps(query))
