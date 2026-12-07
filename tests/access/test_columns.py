"""The policy tags on sensitive columns agree with the persona catalogue (who reads each in clear or
masked) and with the data contracts' personal columns."""

from typing import Any

import yaml

from access.identities import READS
from models.contracts import gate

Doc = dict[str, Any]
NULLIFY = "nullify"


def tagged_products(columns: Doc) -> set[str]:
    """The data products that carry a tagged column; one that only awaits tags carries none."""
    return {p for p, entry in columns["products"].items() if "columns" in entry}


def contracts() -> dict[str, Doc]:
    """Every data contract of the working tree, by contract id."""
    found: dict[str, Doc] = {}
    for path, text in gate.working(gate.REPO).items():
        contract = gate.parsed(path, text)
        assert not isinstance(contract, str), contract
        found[contract["id"]] = contract
    return found


def required(contract: Doc) -> set[str]:
    return {
        f"{schema['name']}.{p['name']}"
        for schema in contract.get("schema") or []
        for p in schema.get("properties") or []
        if p.get("required")
    }


def column_list_breaks(columns: Doc, access: Doc, by_id: dict[str, Doc]) -> list[str]:
    """Every place the column list and the contracts disagree, each as one line."""
    found: list[str] = []
    products = {p["id"] for p in access["data_products"]}
    masking = {t["id"]: t["masking"] for t in columns["tags"]}
    entries = columns["products"]
    marked: dict[str, list[str]] = {t: [] for t in masking}
    awaited: set[str] = set()
    for product, entry in entries.items():
        if product not in products:
            found.append(f"{product}: not a data product")
        for col, tag in entry.get("columns", {}).items():
            if tag not in masking:
                found.append(f"{product} {col}: {tag} is not a tag")
            else:
                marked[tag].append(f"{product} {col}")
        for tag in entry.get("awaiting", []):
            if tag not in masking:
                found.append(f"{product}: awaits {tag}, which is not a tag")
            awaited.add(tag)
        if "columns" in entry and product not in by_id:
            found.append(f"{product}: tags columns but has no contract")
        if "awaiting" in entry and product in by_id:
            found.append(f"{product}: awaits tags but has a contract, so its columns are tagged")
    for product, contract in sorted(by_id.items()):
        tagged = entries.get(product, {}).get("columns", {})
        present, personal = gate.columns(contract), gate.personal(contract)
        for col in sorted(tagged):
            if col not in present:
                found.append(f"{product} {col}: tagged, but not in the contract")
            elif col not in personal:
                found.append(
                    f"{product} {col}: tagged, but the contract does not classify it personal"
                )
            elif masking.get(tagged[col]) == NULLIFY and col in required(contract):
                found.append(f"{product} {col}: required by the contract, nullified by its tag")
        found += [
            f"{product} {col}: personal, but not tagged" for col in sorted(personal - set(tagged))
        ]
    for tag, places in marked.items():
        if not places and tag not in awaited:
            found.append(f"{tag}: marks no column and no product awaits it")
        if places and tag in awaited:
            found.append(f"{tag}: awaited, but already marks {', '.join(places)}")
    return found


def tagged_readers(access: Doc, columns: Doc) -> set[str]:
    """The personas that read by rows a product carrying a tagged column: the tags' readers."""
    tagged = tagged_products(columns)
    return {
        g["persona"] for g in access["grants"] if g["access"] in READS and g["product"] in tagged
    }


def test_each_reader_of_a_tagged_product_reads_each_tag_in_clear_or_masked_never_both(
    columns: dict[str, Any], access: dict[str, Any]
) -> None:
    readers = tagged_readers(access, columns)
    for tag in columns["tags"]:
        clear, masked = set(tag["clear"]), set(tag["masked"])
        assert clear & masked == set(), tag["id"]
        assert clear | masked == readers, tag["id"]


def test_a_persona_reading_no_tagged_product_by_rows_reads_no_tag(
    columns: dict[str, Any], access: dict[str, Any]
) -> None:
    others = {p["id"] for p in access["personas"]} - tagged_readers(access, columns)
    for tag in columns["tags"]:
        assert others.isdisjoint(tag["clear"] + tag["masked"]), tag["id"]


def test_no_agent_persona_reads_a_tag_in_clear(
    columns: dict[str, Any], access: dict[str, Any]
) -> None:
    agents = {p["id"] for p in access["personas"] if p["kind"] == "agent"}
    for tag in columns["tags"]:
        assert agents.isdisjoint(tag["clear"]), tag["id"]


def test_entity_accountants_read_every_tag_masked(
    columns: dict[str, Any], access: dict[str, Any]
) -> None:
    accountants = {f"accountant-{e['id']}" for e in access["entities"]}
    for tag in columns["tags"]:
        assert accountants <= set(tag["masked"]), tag["id"]


def test_the_tagged_columns_are_exactly_the_contracts_personal_columns(
    columns: Doc, access: Doc
) -> None:
    assert column_list_breaks(columns, access, contracts()) == []


# An invented contract, persona catalogue and column list, in the shapes of the real ones, that the
# planted failures below change.
FIXTURE_CONTRACT = """
id: payments
schema:
  - name: payments
    properties:
      - {name: payment_key, required: true}
      - {name: payee, required: true, classification: personal}
      - {name: reference, classification: personal}
      - {name: amount, required: true}
"""
FIXTURE_ACCESS = """
data_products: [{id: payments}, {id: ledger}, {id: totals}]
"""
FIXTURE_COLUMNS = """
tags:
  - {id: account, masking: last-four}
  - {id: holder, masking: nullify}
  - {id: person, masking: hash}
products:
  payments:
    columns: {payments.payee: person, payments.reference: holder}
  ledger:
    awaiting: [account]
"""


def fixture() -> tuple[Doc, Doc, dict[str, Doc]]:
    contract = yaml.safe_load(FIXTURE_CONTRACT)
    return yaml.safe_load(FIXTURE_COLUMNS), yaml.safe_load(FIXTURE_ACCESS), {"payments": contract}


def test_the_invented_fixture_agrees_with_its_contract() -> None:
    assert column_list_breaks(*fixture()) == []


def test_a_personal_column_left_untagged_is_reported() -> None:
    columns, access, by_id = fixture()
    columns["products"]["payments"]["columns"].pop("payments.reference")
    breaks = column_list_breaks(columns, access, by_id)
    assert "payments payments.reference: personal, but not tagged" in breaks
