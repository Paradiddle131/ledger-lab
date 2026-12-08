"""Each persona in `access/personas.yaml` as an identity a test can act as.

Tests read through qualified names, since temporary objects can shadow unqualified ones.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

# `aggregate`, `draft` and `post` read no product rows (see access/compile.py).
READS = frozenset({"read", "edit"})


class UnknownPersonaError(KeyError):
    """The persona is not in the catalogue."""


class ReservedPersonaError(ValueError):
    """A persona id that DuckDB reserves or the build uses."""


@dataclass(frozen=True)
class Identity:
    persona: str
    reads: Mapping[str, frozenset[str] | None]

    def service_account(self, project: str) -> str:
        return f"{self.persona}@{project}.iam.gserviceaccount.com"


def identity(catalogue: Mapping[str, Any], persona: str) -> Identity:
    if persona not in {p["id"] for p in catalogue["personas"]}:
        raise UnknownPersonaError(f"{persona} is not a persona in access/personas.yaml")
    scope = {p["id"]: p["scope"] for p in catalogue["data_products"]}
    entities: dict[str, set[str]] = {}
    for grant in catalogue["grants"]:
        if ("entity" in grant) != (scope[grant["product"]] == "entity"):
            raise ValueError(
                f"an entity is named exactly when the product is entity-scoped: {grant}"
            )
        if grant["persona"] == persona and grant["access"] in READS:
            entities.setdefault(grant["product"], set()).update(
                [grant["entity"]] if "entity" in grant else []
            )
    reads = {
        product: frozenset(seen) if scope[product] == "entity" else None
        for product, seen in entities.items()
    }
    return Identity(persona, reads)
