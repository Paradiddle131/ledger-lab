"""Ossie wide-table queries over the committed model, lowered by Apache's `ost`."""

import json
from functools import cache
from pathlib import Path
from typing import Any

import duckdb
import sqlglot
import yaml
from ossie import OssieSemanticModel
from ossie_ost.expander import Catalog, expand
from ossie_ost.lowering import lower
from sqlglot import exp

from semantics import bundle

REPO = Path(__file__).resolve().parents[1]


@cache
def model() -> OssieSemanticModel:
    """Field expressions moved into each source query: ost's expander takes none yet."""
    document = yaml.safe_load((REPO / bundle.OSSIE).read_text())
    for dataset in document["datasets"]:
        columns = [f"{f['expression']['sql']} AS {f['name']}" for f in dataset["fields"]]
        dataset["source"] = f"SELECT {', '.join(columns)} FROM {dataset['source']}"  # noqa: S608 - the committed model's own SQL
        for field in dataset["fields"]:
            field["expression"] = {"sql": field["name"]}
    return OssieSemanticModel.model_validate(document, by_alias=True)


def sql(query: dict[str, Any]) -> str:
    lowering = lower(model(), json.dumps(query))
    return expand(lowering.sql, Catalog({model().name: lowering.model}), generated=True)


def rows(warehouse: Path, query: dict[str, Any]) -> list[tuple[Any, ...]]:
    with duckdb.connect(str(warehouse), read_only=True) as db:
        return db.execute(sql(query)).fetchall()


def reads(metric: str) -> set[str]:
    (found,) = (m for m in model().metrics or [] if m.name == metric)
    tree = sqlglot.parse_one(found.expression.sql or "")
    return {c.table for c in tree.find_all(exp.Column)}
