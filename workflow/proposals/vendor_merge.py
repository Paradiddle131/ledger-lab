"""Vendor records matched to one legal entity (LEI), each a proposal to merge them in the ERP.

`matches` reads `vendor_entity` matches with their rule and score, skipping an LEI with two legal
forms or over three names (the ERP's cap). `Merges` is the proposals' ledger: drafting only
reads; posting merges as the approver."""

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import duckdb

from workflow.approval import Refused
from workflow.erp import identities
from workflow.erp.odoo import Odoo

SHARED_LEI = """
select lei, list((vendor_name, match_rule, match_score) order by vendor_name)
from vendor_entity
where entity_id = ? and match_status = 'matched'
group by lei
having count(*) between 2 and 3 and count(distinct nullif(legal_form, '')) <= 1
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
    def __init__(
        self, reader: Odoo, approver: Odoo, action: int, found: Callable[[], Iterable[Match]]
    ) -> None:
        """`found` reads today's matches, such as `matches` on the warehouse."""
        self.reader = reader
        self.approver = approver
        self.action = action
        self.found = found

    def draft(self, run: str, proposal: Mapping[str, Any]) -> str:
        """The vendors to merge as `id:entries`, each with its count of ERP entries: each name must
        name exactly one partner with a vendor bill, in the ERP's own entity."""
        if proposal["entity"] != identities.ENTITY:
            raise ValueError(
                f"the ERP keeps {identities.ENTITY}'s books, not {proposal['entity']}'s"
            )
        ids: list[str] = []
        for named in proposal["names"]:
            domain = [("name", "=", named["name"]), ("invoice_ids.move_type", "=", "in_invoice")]
            found = self.reader.execute("res.partner", "search", domain)
            if len(found) != 1:
                raise LookupError(f"{len(found)} ERP vendors named {named['name']!r}")
            entries = self.reader.execute(
                "account.move", "search_count", [("partner_id", "=", found[0])]
            )
            ids.append(f"{found[0]}:{entries}")
        return "/".join(ids)

    def rebuild(self, asked: Mapping[str, Any], draft: str) -> dict[str, Any]:
        """Today's match for the LEI, refused when its names no longer name the drafted vendors with
        the entries they had, as when one absorbed another vendor, or when the match is gone."""
        key = (asked["entity"], asked["lei"])
        today = [m for m in self.found() if (m.entity, m.lei) == key]
        if not today:
            raise Refused(f"no vendors match {asked['lei']} any more")
        if self.draft("", asked) != draft:
            raise Refused(f"the vendors matched to {asked['lei']} changed")
        return proposal(today[0], asked["requester"])

    def post(self, draft: str) -> None:
        vendors = [int(v.split(":")[0]) for v in draft.split("/")]
        identities.merge(self.approver, self.action, vendors)
