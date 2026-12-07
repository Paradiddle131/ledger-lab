"""The visibility matrix in `access/visibility.yaml`: every cell stated once, agreeing with the
grants and tag readers, keeping the personas' duties and the BigQuery grants."""

from collections import Counter
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

import pytest
import yaml

from access.review import Grant, conflicts
from tests.access.test_columns import tagged_products
from tests.platform.test_access_rules import (
    DATASET_ROLES,
    dataset_id,
    expected_dataset_grants,
    expected_purpose_grants,
    expected_readers,
    table_products,
    tofu_eval,
)

MATRIX = Path(__file__).resolve().parents[2] / "access/visibility.yaml"
# The conflicting pairs of duties, one definition shared with the access review.
CONFLICTS = yaml.safe_load((MATRIX.parent / "review.yaml").read_text())["conflicts"]
# A product cell's place: persona, product and, for an entity-scoped product, the entity.
Key = tuple[str, str, str | None]
Doc = dict[str, Any]
# The cell each access in access/personas.yaml gives, stated here apart from the matrix; a persona
# with no grant on a product, or on an entity of it, is denied there.
CELL = {"read": "clear", "aggregate": "aggregate", "edit": "edit", "draft": "draft", "post": "post"}
ACCESS = {cell: access for access, cell in CELL.items()}
# The cells that take a BigQuery dataset role, as the generated grants give it to their access.
DATASET_ROLE = {CELL[access]: role for access, role in DATASET_ROLES.items()}
KINDS = ("clear", "masked")
# The cells that reach rows, those that only aggregate them, and those that change something.
ROWS = {"clear", "edit"}
WRITES = {"edit", "draft", "post"}
# Each group product of figures summed from an entity-scoped product's rows, stated here: a
# group-totals row sums one entity's figures of a span and basis, so read in clear it can cover
# fewer payees than the minimum group, and a persona that reads payments in aggregate reads it in
# aggregate too, or not at all.
SUMMED_FROM = {"group-totals": "payments"}


def ids(items: list[Doc]) -> list[str]:
    return [item["id"] for item in items]


def where(key: Key) -> str:
    return " ".join(part for part in key if part)


def product_cells(matrix: Doc) -> Iterator[tuple[Key, str]]:
    for persona, row in matrix["personas"].items():
        for product, cells in row["products"].items():
            if isinstance(cells, str):
                yield (persona, product, None), cells
            else:
                for entity, cell in cells.items():
                    yield (persona, product, entity), cell


def row_cells(row: Doc, products: list[str] | None = None) -> set[str]:
    """The cells of one persona's row, on the products named or on all of them."""
    return {
        cell
        for product, cells in row["products"].items()
        if products is None or product in products
        for cell in ([cells] if isinstance(cells, str) else cells.values())
    }


def reader_role(cell: str) -> str | None:
    """The tag role a column cell needs: its own kind, and none for a denied cell, which a persona
    states exactly when it reads no rows of a product carrying a tagged column."""
    return None if cell == "denied" else cell


def gaps(matrix: Doc, access: Doc, columns: Doc) -> list[str]:
    """Every place the matrix states no cell, or one outside the catalogues."""
    found: list[str] = []
    personas, rows = ids(access["personas"]), matrix["personas"]
    scope = {p["id"]: p["scope"] for p in access["data_products"]}
    entities, tags = ids(access["entities"]), ids(columns["tags"])
    found += [f"{p}: no row" for p in personas if p not in rows]
    found += [f"{p}: not a persona" for p in rows if p not in personas]
    for persona in [p for p in personas if p in rows]:
        products, tagged = rows[persona]["products"], rows[persona]["columns"]
        found += [f"{persona} {p}: no cell" for p in scope if p not in products]
        found += [f"{persona} {p}: not a data product" for p in products if p not in scope]
        for product in [p for p in scope if p in products]:
            cells = products[product]
            if scope[product] == "group":
                if not isinstance(cells, str):
                    found.append(f"{persona} {product}: a group product takes one cell")
            elif isinstance(cells, str):
                found.append(f"{persona} {product}: an entity-scoped product takes one per entity")
            else:
                found += [f"{persona} {product} {e}: no cell" for e in entities if e not in cells]
                found += [
                    f"{persona} {product} {e}: not an entity" for e in cells if e not in entities
                ]
        found += [f"{persona} {t}: no cell" for t in tags if t not in tagged]
        found += [f"{persona} {t}: not a tag" for t in tagged if t not in tags]
    return found


def contradictions(matrix: Doc, access: Doc, columns: Doc) -> list[str]:
    """Every cell the grants or the tag readers do not give, and every grant with no cell.

    A column cell is what the persona observes: denied exactly when it reads no rows of a product
    with a tagged column in the column list, and then the persona holds no reader role on the tag.
    """
    granted: dict[Key, str] = {
        (g["persona"], g["product"], g.get("entity")): CELL[g["access"]] for g in access["grants"]
    }
    cells = dict(product_cells(matrix))
    found = [
        f"{where(key)}: the matrix says {cells.get(key, 'nothing')}, "
        f"the grants give {granted.get(key, 'denied')}"
        for key in sorted(cells.keys() | granted.keys(), key=where)
        if cells.get(key) != granted.get(key, "denied")
    ]
    for tag in columns["tags"]:
        for persona, row in matrix["personas"].items():
            cell = row["columns"].get(tag["id"])
            if cell is None:
                continue
            place = f"{persona} {tag['id']}: the matrix says {cell}, but it reads"
            reaches = bool(row_cells(row, sorted(tagged_products(columns))) & ROWS)
            role = next((kind for kind in KINDS if persona in tag[kind]), None)
            if reaches and cell == "denied":
                found.append(f"{place} a tagged product")
            elif not reaches and cell != "denied":
                found.append(f"{place} no tagged product")
            elif role != reader_role(cell):
                found.append(
                    f"{persona} {tag['id']}: the matrix needs "
                    f"{reader_role(cell) or 'no'} role, the readers give {role or 'none'}"
                )
    return found


def duty_breaches(
    matrix: Doc, access: Doc, summed_from: Mapping[str, str] = SUMMED_FROM
) -> list[str]:
    """Every cell that breaks a persona's duty in access/personas.yaml, whatever the grants say."""
    agents = {p["id"] for p in access["personas"] if p["kind"] == "agent"}
    cells = list(product_cells(matrix))
    found: list[str] = []
    for key, cell in cells:
        persona, product, _ = key
        if persona == "auditor" and cell in WRITES:
            found.append(f"{where(key)}: the auditor changes nothing, the matrix says {cell}")
        others = product not in {"audit-log", "metric-definitions"}
        if persona == "agent-operator" and others and cell != "denied":
            found.append(f"{where(key)}: the agent operator reads only the audit log and metrics")
        if persona in agents and cell not in {"denied", "draft"}:
            found.append(f"{where(key)}: an agent holds no data role, the matrix says {cell}")
    for entity in ids(access["entities"]):
        posters = sorted(
            p for (p, product, e), c in cells if (product, e, c) == ("ledger", entity, "post")
        )
        if len(posters) > 1:
            found.append(f"ledger {entity}: one poster, the matrix has {', '.join(posters)}")
    paid = [
        e
        for (p, product, e), c in cells
        if (p, product) == ("payables-clerk", "payments") and c in ROWS
    ]
    if len(paid) != 1:
        found.append(f"payables-clerk payments: one entity's rows, the matrix gives {len(paid)}")
    for persona, row in matrix["personas"].items():
        # The conflicting pairs of duties in access/review.yaml, which the access review checks on
        # the grants, held here on the cells: a persona's cells hold a pair's two sides.
        held = [
            Grant(product, e, ACCESS[c])
            for (p, product, e), c in cells
            if p == persona and c != "denied"
        ]
        for conflict in conflicts(held, CONFLICTS):
            on = ", ".join(e or "the group" for e in conflict.entities)
            found.append(f"{persona}: holds both sides of {conflict.rule} on {on}")
        if persona in agents:
            found += [
                f"{persona} {t}: an agent reads no tag in clear"
                for t, c in row["columns"].items()
                if c == "clear"
            ]
        for product in row["products"]:
            if {"aggregate"} <= row_cells(row, [product]) and row_cells(row, [product]) & ROWS:
                found.append(f"{persona} {product}: an aggregate cell beside a path to its rows")
        for product, source in summed_from.items():
            if "aggregate" in row_cells(row, [source]) and row_cells(row, [product]) & ROWS:
                found.append(
                    f"{persona} {product}: rows summed from {source}, which it reads in aggregate"
                )
    return found


# A product read through purposes: by persona, the datasets of its purposes that read the product.
Routes = Mapping[str, Mapping[str, set[str]]]


def purpose_routes(purposes: Doc, tables: Mapping[str, str]) -> dict[str, dict[str, set[str]]]:
    """Each product a purpose reads a table of, by persona, the datasets of its purposes there."""
    routes: dict[str, dict[str, set[str]]] = {}
    for purpose in purposes["purposes"]:
        for table in purpose["tables"]:
            for persona in purpose["personas"]:
                by = routes.setdefault(tables[table], {})
                by.setdefault(persona, set()).add(dataset_id(purpose["id"]))
    return routes


def bigquery_contradictions(
    matrix: Doc,
    dataset_grants: set[tuple[str, str, str]],
    readers: Mapping[str, set[tuple[str, str]]],
    routes: Routes | None = None,
) -> list[str]:
    """Where the BigQuery grants differ from what the matrix needs.

    A product cell of clear or edit on any entity needs its dataset role (the row rule within the
    dataset is the table's row access policies), every other cell no role; on a product read
    through purposes (`routes`) a clear cell needs data viewer on each of the persona's purposes'
    datasets that read it instead, an edit cell there has no grant that writes, and a clear cell
    no purpose of the persona reads is reported; a column cell needs the reader role
    `reader_role` names, and a denied one none.
    """
    routes = routes or {}
    needed: set[tuple[str, str, str]] = set()
    unserved: list[str] = []
    for (persona, product, entity), cell in product_cells(matrix):
        if cell not in DATASET_ROLE:
            continue
        if product not in routes:
            needed.add((persona, dataset_id(product), DATASET_ROLE[cell]))
        elif cell != "clear":
            unserved.append(f"{where((persona, product, entity))}: {cell} through purposes")
        elif persona not in routes[product]:
            unserved.append(f"{where((persona, product, entity))}: clear, and no purpose reads it")
        else:
            needed |= {(persona, d, DATASET_ROLE["clear"]) for d in routes[product][persona]}
    found = sorted(set(unserved))
    found += [
        f"{' '.join(g)}: the matrix needs it, BigQuery lacks it"
        for g in sorted(needed - dataset_grants)
    ]
    found += [
        f"{' '.join(g)}: BigQuery grants it, no matrix cell needs it"
        for g in sorted(dataset_grants - needed)
    ]
    for kind in KINDS:
        roles = {
            (tag, persona)
            for persona, row in matrix["personas"].items()
            for tag, cell in row["columns"].items()
            if reader_role(cell) == kind
        }
        found += [
            f"{t} {p} {kind}: the matrix needs it, BigQuery lacks it"
            for t, p in sorted(roles - readers[kind])
        ]
        found += [
            f"{t} {p} {kind}: BigQuery grants it, no matrix cell needs it"
            for t, p in sorted(readers[kind] - roles)
        ]
    return found


def repeated_keys(text: str) -> list[str]:
    """Keys written twice in one mapping, which a YAML load would silently collapse into one."""
    repeated: list[str] = []
    nodes: list[yaml.Node] = [yaml.compose(text)]
    while nodes:
        node = nodes.pop()
        if isinstance(node, yaml.MappingNode):
            counts = Counter(key.value for key, _ in node.value)
            repeated += [key for key, n in counts.items() if n > 1]
            nodes += [value for _, value in node.value]
        elif isinstance(node, yaml.SequenceNode):
            nodes += node.value
    return sorted(repeated)


def test_no_key_is_written_twice() -> None:
    assert repeated_keys(MATRIX.read_text()) == []


def test_the_matrix_states_every_cell_exactly_once(
    visibility: Doc, access: Doc, columns: Doc
) -> None:
    assert gaps(visibility, access, columns) == []


def test_the_matrix_agrees_with_the_grants_and_the_tag_readers(
    visibility: Doc, access: Doc, columns: Doc
) -> None:
    assert contradictions(visibility, access, columns) == []


def test_the_matrix_keeps_the_personas_duties(visibility: Doc, access: Doc) -> None:
    assert duty_breaches(visibility, access) == []


def test_the_matrix_agrees_with_the_bigquery_grants_as_the_access_rules_tests_derive_them(
    visibility: Doc, purposes: Doc
) -> None:
    # `tests/platform/test_access_rules.py` derives these from the catalogues and pins the HCL's
    # generating expressions to the same rule; the tofu twin below reads what OpenTofu evaluates.
    readers = {kind: expected_readers(kind) for kind in KINDS}
    grants = expected_dataset_grants() | {
        (p, d, DATASET_ROLES["read"]) for p, d in expected_purpose_grants()
    }
    routes = purpose_routes(purposes, table_products())
    assert bigquery_contradictions(visibility, grants, readers, routes) == []


@pytest.mark.tofu
def test_the_matrix_agrees_with_the_bigquery_grants_tofu_evaluates(
    visibility: Doc, purposes: Doc
) -> None:
    grants = {
        (g["persona"], g["dataset"], g["role"]) for g in tofu_eval("values(local.dataset_grants)")
    }
    grants |= {
        (g["persona"], g["dataset"], DATASET_ROLES["read"])
        for g in tofu_eval("values(local.purpose_grants)")
    }
    readers = {
        kind: {(r["tag"], r["persona"]) for r in tofu_eval(f"values(local.{kind}_readers)")}
        for kind in KINDS
    }
    routes = purpose_routes(purposes, table_products())
    assert bigquery_contradictions(visibility, grants, readers, routes) == []
