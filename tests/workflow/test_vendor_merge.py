"""Vendor merges (`workflow/proposals/vendor_merge.py`): names matched to one LEI."""

import uuid
from pathlib import Path
from typing import cast

import duckdb
import pytest
from langgraph.checkpoint.memory import InMemorySaver

from tests.workflow.test_engine import ACCRUAL, APPROVERS, KEY, RUN_KEY, evidence
from tests.workflow.test_erp import erp  # noqa: F401 - the ERP fixture
from workflow.approval import Decision, Refused, sign
from workflow.engine import Workflow
from workflow.erp import identities, odoo
from workflow.proposals.vendor_merge import Match, Merges, matches, proposal

LEI = "213800GFW5ZLF5G5OH34"


def test_names_matched_to_one_lei_are_a_match_with_their_evidence(warehouse: Path) -> None:
    deloitte = [("DELOITTE LLP", "exact", 1.0), ("Deloitte LLP", "exact", 1.0)]
    assert matches(warehouse, "uk-transport") == [Match("uk-transport", LEI, tuple(deloitte))]
    assert matches(warehouse, "chicago") == []


def test_names_with_two_legal_forms_are_never_a_match(warehouse: Path, tmp_path: Path) -> None:
    with duckdb.connect(str(warehouse), read_only=True) as db:
        forms = db.execute(
            "select distinct legal_form from vendor_entity where vendor_name ilike 'deloitte llp'"
        ).fetchall()
    assert forms == [("llp",)]
    built = tmp_path / "vendors.duckdb"
    with duckdb.connect(str(built)) as db:
        db.execute(
            "create table vendor_entity as select *, 'chicago' as entity_id, 'matched' as"
            " match_status, 'legal_form_dropped' as match_rule, 0.7 as match_score from (values"
            " ('A', 'EXAMPLE LLC', 'llc'), ('A', 'EXAMPLE INC', 'inc'),"
            " ('B', 'OTHER LLC', 'llc'), ('B', 'OTHER', ''))"
            " as t(lei, vendor_name, legal_form)"
        )
    assert [m.lei for m in matches(built, "chicago")] == ["B"]


def test_a_match_gone_by_the_approval_is_refused() -> None:
    gone = Merges(cast(odoo.Odoo, None), cast(odoo.Odoo, None), 0, lambda: [])
    asked = {"entity": "chicago", "lei": LEI, "names": [], "requester": {}}
    with pytest.raises(Refused, match="any more"):
        gone.rebuild(asked, "")


def vendors(admin: odoo.Odoo, names: list[str]) -> list[int]:
    created = []
    for name in names:
        vendor = admin.execute("res.partner", "create", {"name": name})
        line = {"name": "services", "quantity": 1, "price_unit": 100}
        bill = {"move_type": "in_invoice", "partner_id": vendor, "invoice_date": "2026-01-15"}
        admin.execute("account.move", "create", bill | {"invoice_line_ids": [(0, 0, line)]})
        created.append(vendor)
    return created


def histories(admin: odoo.Odoo, names: list[str]) -> dict[str, int]:
    found = admin.execute("res.partner", "search_read", [("name", "in", names)], fields=["name"])
    return {
        v["name"]: admin.execute("account.move", "search_count", [("partner_id", "=", v["id"])])
        for v in found
    }


@pytest.mark.stack
def test_only_an_approved_merge_leaves_one_vendor_with_both_histories(
    erp: odoo.Odoo,  # noqa: F811
    tmp_path: Path,
) -> None:
    # The sample's one real pair is UK Transport's; the ERP keeps Chicago's books, so the pair
    # enters it here as Chicago vendors, made unique per run.
    run = uuid.uuid4().hex[:8]
    names = [f"DELOITTE LLP {run}", f"Deloitte LLP {run}"]
    vendors(erp, names)
    match = Match("chicago", LEI, tuple((n, "exact", 1.0) for n in names))
    proposer, approver = identities.as_persona("proposer"), identities.as_persona("approver")
    found = [match]
    merges = Merges(
        proposer, approver, identities.action(erp, "merge_vendors_action"), lambda: found
    )
    workflow = Workflow(merges, InMemorySaver(), APPROVERS, evidence(tmp_path), RUN_KEY)

    rejected = proposal(match, ACCRUAL["requester"])
    workflow.decide(workflow.propose(rejected), Decision("approver", False))
    assert histories(erp, names) == dict.fromkeys(names, 1)

    approved = proposal(match, ACCRUAL["requester"] | {"turn": 2})
    run = workflow.propose(approved)
    assert workflow.decide(run, sign(KEY, "approver", *workflow.asked(run))) == "posted"
    assert histories(erp, names) == {names[0]: 2}


@pytest.mark.stack
@pytest.mark.parametrize("moved", ["restated match", "vendor merged in"])
def test_a_merge_whose_match_or_vendors_moved_since_approval_is_refused(
    erp: odoo.Odoo,  # noqa: F811
    tmp_path: Path,
    moved: str,
) -> None:
    run = uuid.uuid4().hex[:8]
    names = [f"DELOITTE LLP {run}", f"Deloitte LLP {run}"]
    [first, _, newer] = vendors(erp, [*names, f"newer {run}"])
    match = Match("chicago", LEI, tuple((n, "exact", 1.0) for n in names))
    found = [match]
    action = identities.action(erp, "merge_vendors_action")
    approver = identities.as_persona("approver")
    merges = Merges(identities.as_persona("proposer"), approver, action, lambda: found)
    workflow = Workflow(merges, InMemorySaver(), APPROVERS, evidence(tmp_path), RUN_KEY)
    asked = proposal(match, ACCRUAL["requester"])
    run = workflow.propose(asked)
    if moved == "restated match":
        found = [Match("chicago", LEI, ((names[0], "exact", 1.0), (names[1], "fuzzy", 0.9)))]
    else:
        identities.merge(approver, action, [first, newer])  # a vendor the approver never saw
    with pytest.raises(Refused):
        workflow.decide(run, sign(KEY, "approver", *workflow.asked(run)))
    assert workflow.status(run) == "waiting"
    assert histories(erp, names) == {names[0]: 1 if moved == "restated match" else 2, names[1]: 1}


@pytest.mark.stack
@pytest.mark.parametrize("other", ["approver's own", "company's", "archived", "unbilled"])
def test_the_approver_merges_only_active_vendors_with_bills(
    erp: odoo.Odoo,  # noqa: F811
    other: str,
) -> None:
    approver = identities.as_persona("approver")
    [vendor] = vendors(erp, [f"vendor {uuid.uuid4().hex[:8]}"])
    [me] = erp.execute("res.users", "search_read", [("login", "=", "approver")], ["partner_id"])
    [company] = erp.execute("res.company", "read", [1], ["partner_id"])
    [archived] = vendors(erp, [f"archived {uuid.uuid4().hex[:8]}"])
    erp.execute("res.partner", "write", [archived], {"active": False})
    partners = {
        "approver's own": [me["partner_id"][0]],
        "company's": [company["partner_id"][0]],
        "archived": [archived],
        "unbilled": [erp.execute("res.partner", "create", {"name": "unbilled"})],
    }[other]
    for partner in partners if other != "unbilled" else []:  # billed: its own check refuses it
        line = {"name": "services", "quantity": 1, "price_unit": 1}
        bill = {"move_type": "in_invoice", "partner_id": partner, "invoice_date": "2026-01-15"}
        erp.execute("account.move", "create", bill | {"invoice_line_ids": [(0, 0, line)]})
    with pytest.raises(RuntimeError, match="A merge takes"):
        identities.merge(
            approver, identities.action(erp, "merge_vendors_action"), [vendor, *partners]
        )


def test_a_merge_for_another_entitys_books_is_refused() -> None:
    other = proposal(Match("uk-transport", LEI, ()), ACCRUAL["requester"])
    with pytest.raises(ValueError, match="chicago's books"):
        Merges(cast(odoo.Odoo, None), cast(odoo.Odoo, None), 0, list).draft("run", other)


@pytest.mark.stack
def test_a_name_that_is_not_exactly_one_vendor_is_refused(erp: odoo.Odoo) -> None:  # noqa: F811
    twice, unbilled = (f"{name} {uuid.uuid4().hex[:8]}" for name in ("twice", "no bills"))
    vendors(erp, [twice, twice])
    erp.execute("res.partner", "create", {"name": unbilled})
    merges = Merges(identities.as_persona("proposer"), cast(odoo.Odoo, None), 0, list)
    for name in (twice, unbilled):
        named = proposal(Match("chicago", LEI, ((name, "exact", 1.0),)), ACCRUAL["requester"])
        with pytest.raises(LookupError, match="ERP vendors named"):
            merges.draft("run", named)
