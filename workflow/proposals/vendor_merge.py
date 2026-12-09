"""Vendor records matched to one legal entity (LEI), each a proposal to merge them in the ERP.

`matches` reads the warehouse's `vendor_entity` matches with their rule and score; an LEI with
more than three names is left out, since the ERP merges three at most. `proposal` turns a match
into a workflow proposal. `Merges` is its ledger: drafting only reads, and posting merges the
named vendors as the approver."""

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import duckdb

from workflow.erp import identities
from workflow.erp.odoo import Odoo

SHARED_LEI = """
select lei, list((vendor_name, match_rule, match_score) order by vendor_name)
from vendor_entity
where entity_id = ? and match_status = 'matched'
group by lei
having count(*) between 2 and 3
order by lei
"""


@dataclass(frozen=True)
class Match:
    entity: str
    lei: str
    names: tuple[tuple[str, str, float], ...]  # (name, rule, score)


def matches(warehouse: Path, entity: str) -> list[Match]:
    with duckdb.connect(str(warehouse), read_only=True) as db:
        rows = db.execute(SHARED_LEI, [entity]).fetchall()
    return [Match(entity, lei, tuple(tuple(n) for n in names)) for lei, names in rows]


def proposal(match: Match, requester: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "kind": "merge_vendors",
        "requester": dict(requester),
        "entity": match.entity,
        "lei": match.lei,
        "names": [{"name": n, "rule": r, "score": s} for n, r, s in match.names],
    }


class Merges:
    def __init__(self, reader: Odoo, approver: Odoo, action: int) -> None:
        self.reader = reader
        self.approver = approver
        self.action = action

    def draft(self, run: str, proposal: Mapping[str, Any]) -> str:
        """The vendors to merge, by ERP id; each name must name exactly one vendor that is no
        user's, in the ERP's own entity."""
        if proposal["entity"] != identities.ENTITY:
            raise ValueError(
                f"the ERP keeps {identities.ENTITY}'s books, not {proposal['entity']}'s"
            )
        ids = []
        for named in proposal["names"]:
            domain = [("name", "=", named["name"]), ("user_ids", "=", False)]
            found = self.reader.execute("res.partner", "search", domain)
            if len(found) != 1:
                raise LookupError(f"{len(found)} ERP vendors named {named['name']!r}")
            ids += found
        return "/".join(map(str, ids))

    def post(self, draft: str) -> None:
        identities.merge(self.approver, self.action, [int(i) for i in draft.split("/")])
