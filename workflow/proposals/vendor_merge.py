"""Vendor records matched to one legal entity (LEI), each a proposal to merge them in the ERP.

`matches` reads the warehouse's `vendor_entity` matches; `proposal` turns one into a workflow
proposal; `Merges` is its ledger: drafting changes nothing in the ERP, and posting merges the
named vendors as the approver."""

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import duckdb

from workflow.erp import identities
from workflow.erp.odoo import Odoo

SHARED_LEI = """
select lei, list(vendor_name order by vendor_name)
from vendor_entity
where entity_id = ? and match_status = 'matched'
group by lei
having count(*) > 1
order by lei
"""


@dataclass(frozen=True)
class Match:
    lei: str
    names: tuple[str, ...]


def matches(warehouse: Path, entity: str) -> list[Match]:
    with duckdb.connect(str(warehouse), read_only=True) as db:
        return [
            Match(lei, tuple(names)) for lei, names in db.execute(SHARED_LEI, [entity]).fetchall()
        ]


def proposal(match: Match, requester: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "kind": "merge_vendors",
        "requester": dict(requester),
        "lei": match.lei,
        "names": list(match.names),
    }


class Merges:
    def __init__(self, approver: Odoo, action: int) -> None:
        self.approver = approver
        self.action = action

    def draft(self, run: str, proposal: Mapping[str, Any]) -> str:
        """The vendors to merge, by ERP id; each name must name exactly one vendor."""
        ids = []
        for name in proposal["names"]:
            found = self.approver.execute("res.partner", "search", [("name", "=", name)])
            if len(found) != 1:
                raise LookupError(f"{len(found)} ERP vendors named {name!r}")
            ids += found
        return "/".join(map(str, ids))

    def post(self, draft: str) -> None:
        identities.merge(self.approver, self.action, [int(i) for i in draft.split("/")])
