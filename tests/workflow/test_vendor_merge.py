"""Vendor merges (`workflow/proposals/vendor_merge.py`): two names matched to one LEI."""

from pathlib import Path

import pytest
from langgraph.checkpoint.memory import InMemorySaver

from tests.workflow.test_engine import ACCRUAL, APPROVERS, KEY, evidence
from tests.workflow.test_erp import erp  # noqa: F401 - the ERP fixture
from workflow.approval import Decision, sign
from workflow.engine import Workflow
from workflow.erp import identities, odoo
from workflow.proposals.vendor_merge import Match, Merges, matches, proposal

DELOITTE = Match("213800GFW5ZLF5G5OH34", ("DELOITTE LLP", "Deloitte LLP"))


def test_names_matched_to_one_lei_are_a_match(warehouse: Path) -> None:
    assert matches(warehouse, "uk-transport") == [DELOITTE]
    assert matches(warehouse, "chicago") == []


def histories(admin: odoo.Odoo) -> dict[str, int]:
    """Each named vendor's bills."""
    domain = [("name", "in", list(DELOITTE.names))]
    vendors = admin.execute("res.partner", "search_read", domain, fields=["name"])
    return {
        v["name"]: admin.execute("account.move", "search_count", [("partner_id", "=", v["id"])])
        for v in vendors
    }


@pytest.mark.stack
def test_only_an_approved_merge_leaves_one_vendor_with_both_histories(
    erp: odoo.Odoo,  # noqa: F811
    tmp_path: Path,
) -> None:
    for name in DELOITTE.names:
        vendor = erp.execute("res.partner", "create", {"name": name})
        line = {"name": "services", "quantity": 1, "price_unit": 100}
        bill = {"move_type": "in_invoice", "partner_id": vendor, "invoice_date": "2026-01-15"}
        erp.execute("account.move", "create", bill | {"invoice_line_ids": [(0, 0, line)]})
    approver = identities.as_persona("approver")
    merges = Merges(approver, identities.action(erp, "merge_vendors_action"))
    workflow = Workflow(merges, InMemorySaver(), APPROVERS, evidence(tmp_path))

    rejected = proposal(DELOITTE, ACCRUAL["requester"])
    workflow.decide(workflow.propose(rejected), Decision("approver", False))
    assert histories(erp) == {"DELOITTE LLP": 1, "Deloitte LLP": 1}

    approved = proposal(DELOITTE, ACCRUAL["requester"] | {"turn": 2})
    assert workflow.decide(workflow.propose(approved), sign(KEY, "approver", approved)) == "posted"
    assert histories(erp) == {"DELOITTE LLP": 2}
