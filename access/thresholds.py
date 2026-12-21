"""BigQuery's aggregate views: `access/aggregates.yaml` tables as views of groups at minimum size.

Each groups its source at the table's grain, with the minimum in a HAVING.
`python -m access.thresholds plan|apply` runs the DDL under the owner's login.
"""

import re
import subprocess
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from access.compile import AGGREGATE, _entities, one_count
from access.row_policies import ENTITY, RowPolicyError, path, query, run_tool

ACCESS = Path(__file__).parent
PERSONAS = ACCESS / "personas.yaml"
AGGREGATES = ACCESS / "aggregates.yaml"
MARTS = "intermediate"
ENTITY_ID = re.compile(r"^[a-z][a-z0-9-]*$")
COLUMN = re.compile(r"^[a-z][a-z0-9_]*$")


class ThresholdError(ValueError):
    """The catalogues ask for a view this module cannot write as one view for every reader."""


@dataclass(frozen=True)
class View:
    dataset: str
    name: str
    source_dataset: str
    source: str
    entities: frozenset[str] | None
    group_by: tuple[str, ...]
    sums: tuple[str, ...]
    units: str
    count: str
    units_of: str
    minimum: int
    one_count_over: str | None = None

    def sql(self, project: str) -> str:
        for column in (*self.group_by, *self.sums, self.units, self.units_of):
            if not COLUMN.fullmatch(column):
                raise ThresholdError(f"{column!r} is not a column name")
        for entity in self.entities or ():
            if not ENTITY_ID.fullmatch(entity):
                raise ThresholdError(f"{entity!r} is not an entity id")
        view = path(project, self.dataset, self.name)
        source = path(project, self.source_dataset, self.source)
        where = ""
        if self.entities is not None:
            listed = ", ".join(f"'{e}'" for e in sorted(self.entities)) or "null"
            where = f" where {ENTITY} in ({listed})"
        # HAVING reads a bare name as the select alias, so the source's column is qualified.
        units = "count(distinct {})" if self.count == "count_distinct" else "max({})"
        keys = ", ".join(self.group_by)
        sums = "".join(f", sum({c}) as {c}" for c in self.sums)
        grouped = (
            f"select {keys}{sums}, {units.format(self.units_of)} as {self.units}"  # noqa: S608
            f" from {source} as source{where} group by {keys}"
            f" having {units.format(f'source.{self.units_of}')} >= {self.minimum}"
        )
        if self.one_count_over is not None:
            grouped = one_count(grouped, self.group_by, self.sums, self.units, self.one_count_over)
        return f"create or replace view {view} as {grouped}"


def load(file: Path) -> dict[str, Any]:
    return yaml.safe_load(file.read_text())


def dataset_of(product: str) -> str:
    return product.replace("-", "_")


def aggregates_dataset(product: str) -> str:
    return f"{dataset_of(product)}_aggregates"


def readers(catalogue: Mapping[str, Any], product: str) -> list[str]:
    return list(
        dict.fromkeys(
            g["persona"]
            for g in catalogue["grants"]
            if g["product"] == product and g["access"] == AGGREGATE
        )
    )


def views(catalogue: Mapping[str, Any], aggregates: Mapping[str, Any]) -> list[View]:
    products = {p["id"]: p for p in catalogue["data_products"]}
    found: list[View] = []
    for product, entry in aggregates["products"].items():
        if product not in products:
            raise ThresholdError(f"{product}: aggregate tables for no data product")
        who = readers(catalogue, product)
        if not who:
            continue
        if entry["entity_rows"] is not True:
            raise ThresholdError(f"{product}: figures across all entities are not written here")
        sets = {_entities(catalogue, persona, product) for persona in who}
        if len(sets) != 1:
            raise ThresholdError(f"{product}: its aggregate readers read different entities")
        (entities,) = sets
        scoped = products[product]["scope"] == "entity" and bool(products[product].get("tables"))
        for table in entry["tables"]:
            units = table["units"]
            count = "count_distinct" if "count_distinct" in units else "max"
            if set(units) != {"name", count}:
                raise ThresholdError(f"{table['name']}: units count no column it knows: {units}")
            found.append(
                View(
                    dataset=aggregates_dataset(product),
                    name=table["name"],
                    source_dataset=MARTS if scoped else dataset_of(product),
                    source=table["from"],
                    entities=entities,
                    group_by=(*table["group_by"], *table["entity_group_by"]),
                    sums=(*table["sum"], *table.get("entity_sum", [])),
                    units=units["name"],
                    count=count,
                    units_of=units[count],
                    minimum=aggregates["minimum_group"],
                    one_count_over=table.get("one_count_over"),
                )
            )
    return found


def plan(catalogue: Mapping[str, Any], aggregates: Mapping[str, Any], project: str) -> list[str]:
    return [v.sql(project) for v in views(catalogue, aggregates)]


def main(argv: Sequence[str], env: Mapping[str, str]) -> int:
    from ingest.load import LoadError, lab

    command = argv[0] if argv else ""
    if command not in ("plan", "apply"):
        print("usage: python -m access.thresholds plan|apply", file=sys.stderr)
        return 2
    try:
        project, where = lab(env)
        statements = plan(load(PERSONAS), load(AGGREGATES), project)
        if command == "plan":
            print("\n".join(statements))
            return 0
        for statement in statements:
            run_tool(query(project, where, statement))
    except (ThresholdError, RowPolicyError, LoadError) as error:
        print(f"thresholds: {error}", file=sys.stderr)
        return 1
    except subprocess.CalledProcessError as error:
        # bq's message names the project and the accounts: only its exit status is reported.
        print(f"thresholds: bq failed with exit status {error.returncode}", file=sys.stderr)
        return 1
    print(f"thresholds: {len(statements)} views written")
    return 0


if __name__ == "__main__":
    import os

    sys.exit(main(sys.argv[1:], os.environ))
