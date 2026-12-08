"""BigQuery's purposes: each purpose of `access/purposes.yaml` as a dataset of authorised views.

A dataset's authorization covers every view in it, so each run drops stale views and stops on any
other entry. `python -m access.purpose_views plan|apply` runs the DDL under the owner's login.
"""

import json
import re
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from access.identities import UnknownPersonaError, identity
from access.row_policies import RowPolicyError, bq, copies, path, query, run_tool

ACCESS = Path(__file__).parent
PERSONAS = ACCESS / "personas.yaml"
COLUMNS = ACCESS / "columns.yaml"
PURPOSES = ACCESS / "purposes.yaml"
AGGREGATES = ACCESS / "aggregates.yaml"
LAYERS = ("landed", "intermediate")
# Statements are built as text, so names are checked first.
COLUMN = re.compile(r"^[a-z][a-z0-9_]*$")
NAME = re.compile(r"^[a-z][a-z0-9_]*$")
# BigQuery refuses a listing above 1000.
LISTED = 1000
VIEW_KIND = "VIEW"
ROUTINE_KIND = "ROUTINE"

Run = Callable[[Sequence[str]], str]


class PurposeError(ValueError):
    """The catalogues ask for a purpose view this module cannot write."""


@dataclass(frozen=True)
class View:
    purpose: str
    dataset: str
    name: str
    product: str
    table: str
    source_dataset: str
    source: str
    columns: tuple[str, ...]
    audience: str

    def select(self, project: str) -> str:
        for column in self.columns:
            if not COLUMN.fullmatch(column):
                raise PurposeError(f"{column!r} is not a column name")
        return (
            f"select {', '.join(self.columns)}"  # noqa: S608
            f" from {path(project, self.source_dataset, self.source)}"
        )

    def sql(self, project: str) -> str:
        return f"create or replace view {path(project, self.dataset, self.name)} as " + (
            self.select(project)
        )


@dataclass(frozen=True)
class Found:
    dataset: str
    name: str
    kind: str


def list_command(project: str, where: str, dataset: str, *kind: str) -> list[str]:
    return bq(
        project,
        where,
        "--format=json",
        "ls",
        *kind,
        f"--max_results={LISTED}",
        f"{project}:{dataset}",
    )


def _listed(answer: str, dataset: str, reference: str, key: str, kind: str | None) -> list[Found]:
    try:
        entries: Any = json.loads(answer) if answer.strip() else []
        found = [
            Found(
                dataset,
                str(entry[reference][key]),
                kind or str(entry["type"]),
            )
            for entry in entries
        ]
    except (json.JSONDecodeError, KeyError, TypeError) as error:
        raise PurposeError(
            f"the listing of {dataset} has an unexpected shape ({type(error).__name__})"
        ) from None
    if len(found) >= LISTED:
        raise PurposeError(f"the listing of {dataset} may leave entries out: nothing is written")
    return found


def contents(project: str, where: str, dataset: str, run: Run) -> list[Found]:
    tables = run(list_command(project, where, dataset))
    routines = run(list_command(project, where, dataset, "--routines"))
    return [
        *_listed(tables, dataset, "tableReference", "tableId", None),
        *_listed(routines, dataset, "routineReference", "routineId", ROUTINE_KIND),
    ]


@dataclass(frozen=True)
class Drift:
    stale: tuple[Found, ...]
    refused: tuple[Found, ...]
    missing: tuple[View, ...]

    def refusal(self) -> str:
        """One line naming each refused entry; a name it cannot write is only counted."""
        named = [
            f"{e.dataset}.{e.name} ({e.kind.lower()})"
            for e in self.refused
            if NAME.fullmatch(e.name)
        ]
        odd = len(self.refused) - len(named)
        parts = named + ([f"{odd} more whose names it cannot write"] if odd else [])
        return (
            "the purpose datasets hold what this module does not generate and will not drop: "
            + "; ".join(parts)
            + ": the owner removes each by hand"
        )


def drift(generated: Sequence[View], found: Sequence[Found]) -> Drift:
    """Stale views are views no longer generated; anything else not generated is refused."""
    wanted = {(v.dataset, v.name) for v in generated}
    stale: list[Found] = []
    refused: list[Found] = []
    for entry in found:
        if not NAME.fullmatch(entry.name) or entry.kind != VIEW_KIND:
            refused.append(entry)
        elif (entry.dataset, entry.name) not in wanted:
            stale.append(entry)
    present = {(e.dataset, e.name) for e in found if e.kind == VIEW_KIND}
    missing = tuple(v for v in generated if (v.dataset, v.name) not in present)
    return Drift(tuple(stale), tuple(refused), missing)


def drop_sql(project: str, entry: Found) -> str:
    return f"drop view if exists {path(project, entry.dataset, entry.name)}"


def definition(project: str, where: str, dataset: str, name: str, run: Run) -> str:
    answer = run(bq(project, where, "--format=json", "show", f"{project}:{dataset}.{name}"))
    try:
        return str(json.loads(answer)["view"]["query"])
    except (json.JSONDecodeError, KeyError, TypeError) as error:
        raise PurposeError(
            f"{dataset}.{name} has no view definition ({type(error).__name__})"
        ) from None


def same_query(stored: str, generated: str) -> bool:
    """Compares two queries without spacing, case or a trailing semicolon."""

    def normal(text: str) -> str:
        return re.sub(r"\s+", " ", text).strip().rstrip(";").strip().lower()

    return normal(stored) == normal(generated)


def survey(generated: Sequence[View], project: str, where: str, run: Run) -> Drift:
    found = [
        entry
        for dataset in sorted({v.dataset for v in generated})
        for entry in contents(project, where, dataset, run)
    ]
    return drift(generated, found)


def load(file: Path) -> dict[str, Any]:
    return yaml.safe_load(file.read_text())


def dataset_of(name: str) -> str:
    return name.replace("-", "_")


def declared_datasets(catalogue: Mapping[str, Any], aggregates: Mapping[str, Any]) -> set[str]:
    products = {dataset_of(p["id"]) for p in catalogue["data_products"]}
    return {*LAYERS, *products, *(f"{dataset_of(p)}_aggregates" for p in aggregates["products"])}


def purpose_datasets(
    purposes: Mapping[str, Any], catalogue: Mapping[str, Any], aggregates: Mapping[str, Any]
) -> dict[str, str]:
    found: dict[str, str] = {}
    taken = declared_datasets(catalogue, aggregates)
    for purpose in purposes["purposes"]:
        dataset = dataset_of(purpose["id"])
        if dataset in found.values():
            raise PurposeError(f"purpose {purpose['id']}: another purpose's dataset, {dataset}")
        if dataset in taken:
            raise PurposeError(f"purpose {purpose['id']}: {dataset} is another declared dataset")
        found[purpose["id"]] = dataset
    return found


def views(
    catalogue: Mapping[str, Any],
    columns: Mapping[str, Any],
    purposes: Mapping[str, Any],
    aggregates: Mapping[str, Any],
) -> list[View]:
    datasets = purpose_datasets(purposes, catalogue, aggregates)
    products = {
        table: product
        for product in catalogue["data_products"]
        for table in product.get("tables", [])
    }
    governed = copies(catalogue, columns)
    found: list[View] = []
    for purpose in purposes["purposes"]:
        dataset = datasets[purpose["id"]]
        for table, listed in purpose["tables"].items():
            if table not in products:
                raise PurposeError(f"purpose {purpose['id']}: {table} is no product's table")
            product = products[table]
            for persona in purpose["personas"]:
                try:
                    reads = identity(catalogue, persona).reads
                except UnknownPersonaError:
                    raise PurposeError(f"purpose {purpose['id']}: no persona {persona}") from None
                if product["id"] not in reads:
                    raise PurposeError(
                        f"purpose {purpose['id']}: {persona} holds no row grant on {product['id']}"
                    )
            if product["scope"] == "entity":
                sources = [
                    (c.dataset, c.table, c.audience)
                    for c in governed
                    if c.product == product["id"] and c.table in (table, f"{table}_masked")
                ]
            else:
                sources = [(dataset_of(product["id"]), table, "all")]
            for source_dataset, source, audience in sources:
                found.append(
                    View(
                        purpose=purpose["id"],
                        dataset=dataset,
                        name=source,
                        product=product["id"],
                        table=table,
                        source_dataset=source_dataset,
                        source=source,
                        columns=tuple(listed),
                        audience=audience,
                    )
                )
    names = [(v.dataset, v.name) for v in found]
    if len(set(names)) != len(names):
        twice = sorted({f"{d}.{n}" for d, n in names if names.count((d, n)) > 1})
        raise PurposeError(f"two views of one name: {', '.join(twice)}")
    return found


def plan(
    catalogue: Mapping[str, Any],
    columns: Mapping[str, Any],
    purposes: Mapping[str, Any],
    aggregates: Mapping[str, Any],
    project: str,
) -> list[str]:
    return [v.sql(project) for v in views(catalogue, columns, purposes, aggregates)]


def run_plan(
    generated: Sequence[View], project: str, where: str, run: Run, write: bool
) -> tuple[list[str], list[str]]:
    """Drops go first, so a removed view stops reading its source even if the run is refused."""
    found = survey(generated, project, where, run)
    drops = [drop_sql(project, e) for e in found.stale]
    for statement in drops if write else []:
        run(query(project, where, statement))
    if found.refused:
        raise PurposeError(found.refusal())
    creates = [v.sql(project) for v in generated]
    for statement in creates if write else []:
        run(query(project, where, statement))
    return drops, creates


def main(argv: Sequence[str], env: Mapping[str, str]) -> int:
    from ingest.load import LoadError, lab

    command = argv[0] if argv else ""
    if command not in ("plan", "apply"):
        print("usage: python -m access.purpose_views plan|apply", file=sys.stderr)
        return 2
    try:
        project, where = lab(env)
        generated = views(load(PERSONAS), load(COLUMNS), load(PURPOSES), load(AGGREGATES))
        drops, creates = run_plan(generated, project, where, run_tool, write=command == "apply")
        if command == "plan":
            print("\n".join([*drops, *creates]))
            return 0
    except (PurposeError, RowPolicyError, LoadError) as error:
        print(f"purpose-views: {error}", file=sys.stderr)
        return 1
    except subprocess.CalledProcessError as error:
        # bq's message names the project and the accounts: only its exit status is reported.
        print(f"purpose-views: bq failed with exit status {error.returncode}", file=sys.stderr)
        return 1
    print(f"purpose-views: {len(creates)} views written, {len(drops)} not generated dropped")
    return 0


if __name__ == "__main__":
    import os

    sys.exit(main(sys.argv[1:], os.environ))
