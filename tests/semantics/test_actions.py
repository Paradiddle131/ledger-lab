"""The agent's actions as an Ossie actions document: Appendix A's checks, and the code held to it.

Each negative edit changes one line of our own documents and must fail only its named check, as
the draft's own negative fixtures do."""

import copy
import importlib
import inspect
from collections.abc import Callable
from typing import Any

import pytest

from semantics import actions, bundle
from workflow import close, repair_plan
from workflow.proposals import accrual, duplicates, over_award, vendor_merge

Doc = dict[str, Any]
ACTIONS = actions.load(actions.REPO / actions.ACTIONS)
MODEL = actions.load(actions.REPO / bundle.OSSIE)
BINDING = actions.load(actions.REPO / str(actions.BINDINGS).format("odoo"))


def action(doc: Doc, name: str) -> Doc:
    return next(a for a in doc["actions"] if a["name"] == name)


def test_our_actions_and_binding_pass_every_check() -> None:
    assert actions.problems(ACTIONS, MODEL, BINDING) == []


def edit_actions(change: Callable[[Doc], object]) -> list[str]:
    doc = copy.deepcopy(ACTIONS)
    change(doc)
    return actions.problems(doc, MODEL, BINDING)


def edit_binding(change: Callable[[Doc], object]) -> list[str]:
    doc = copy.deepcopy(BINDING)
    change(doc)
    return actions.problems(ACTIONS, MODEL, doc)


NEGATIVES: dict[str, Callable[[], list[str]]] = {
    "A1": lambda: edit_actions(lambda d: d["semantic_model_ref"].update(name="another_model")),
    "A2": lambda: edit_binding(lambda d: d["actions"][0].update(parameters=[])),
    "A3": lambda: edit_binding(lambda d: d["actions"][0].update(name="post_payment_run")),
    "A4": lambda: edit_actions(
        lambda d: action(d, "accrual")["affects"][0].update(concept="Ledger")
    ),
    "B1": lambda: edit_actions(
        lambda d: action(d, "hold_duplicate_payment").update(name="accrual")
    ),
    "B2": lambda: edit_actions(
        lambda d: action(d, "accrual").update(preconditions=["MonthIsClosed"])
    ),
    "B3": lambda: edit_actions(lambda d: action(d, "accrual").update(target={"sql": {}})),
    "C1": lambda: edit_actions(
        lambda d: action(d, "hold_duplicate_payment")["parameters"][0].update(
            field="payments.payee"
        )
    ),
    "C2": lambda: edit_actions(
        lambda d: action(d, "accrual")["parameters"][1].update(datatype="ledger")
    ),
    "C3": lambda: edit_actions(
        lambda d: action(d, "hold_duplicate_payment")["parameters"][0].update(datatype="String")
    ),
    "C4": lambda: edit_actions(
        lambda d: action(d, "accrual")["parameters"][2].update(
            description="The month to accrue, YYYY-MM."
        )
    ),
    "C5": lambda: edit_actions(
        lambda d: action(d, "accrual")["parameters"][3].update(required=True, default="")
    ),
    "D1": lambda: edit_actions(
        lambda d: action(d, "accrual")["affects"][0].update(dataset="journal")
    ),
    "D2": lambda: edit_actions(
        lambda d: action(d, "accrual")["affects"][0].update(operation="modify", fields=["amount"])
    ),
    "D3": lambda: edit_actions(
        lambda d: action(d, "accrual")["affects"][0].update(operation="delete", fields=["debit"])
    ),
    "D4": lambda: edit_actions(
        lambda d: action(d, "accrual")["affects"].append(
            {"dataset": "ledger", "operation": "create"}
        )
    ),
    "E1": lambda: edit_actions(
        lambda d: action(d, "accrual")["reversibility"].update(kind="undoable")
    ),
    "E2": lambda: edit_actions(
        lambda d: action(d, "accrual").update(
            reversibility={"kind": "compensating", "compensating_action": "reverse_accrual"}
        )
    ),
    "E3": lambda: edit_actions(
        lambda d: action(d, "accrual")["reversibility"].update(compensating_action="merge_vendors")
    ),
    "E4": lambda: edit_actions(
        lambda d: action(d, "accrual")["reversibility"].update(window="30 days")
    ),
    "G1": lambda: edit_binding(lambda d: d["actions"][0].update(target={})),
    "G2": lambda: edit_binding(
        lambda d: d["actions"][0].update(target={"mcp": {"server": "https://erp.example.com/mcp"}})
    ),
    "G3": lambda: edit_binding(
        lambda d: d["actions"][0].update(
            target={"mcp": {"server": "s", "tool": "t", "parameter_map": {"months": "m"}}}
        )
    ),
    "G5": lambda: edit_binding(
        lambda d: d["actions"][0].update(target={"sql": {"statements": ["CALL accrue(@months)"]}})
    ),
    "G6": lambda: edit_binding(
        lambda d: d["actions"][0]["target"]["nonportable_extensions"][0]["data"].update(api_key="x")
    ),
    "G8": lambda: edit_binding(
        lambda d: d["actions"][0].update(
            target={"mcp": {"server": "s", "tool": "t", "security": {"scopes": "ledger.write"}}}
        )
    ),
    "H1": lambda: edit_actions(lambda d: d["constraints"][0].update(description="")),
    "H2": lambda: edit_actions(lambda d: d["constraints"][2].update(datasets=["contracts"])),
    "H3": lambda: edit_actions(
        lambda d: d["constraints"][2].update(expression={"sql": "chicago_contracts.over_award > 0"})
    ),
    "H4": lambda: edit_actions(lambda d: d["constraints"][0].update(external_ref={"uri": ""})),
    "H5": lambda: edit_actions(
        lambda d: d["constraints"][2].update(expression="chicago_contracts.paid_over_award > 0")
    ),
}


@pytest.mark.parametrize("check_id", NEGATIVES)
def test_each_one_line_edit_fails_only_its_check(check_id: str) -> None:
    found = NEGATIVES[check_id]()
    assert found and {f.split(":")[0] for f in found} == {check_id}, found


def test_each_bound_action_names_the_ledger_class_it_runs_through_and_no_hold_is_bound() -> None:
    assert set(actions.bound("odoo")) == {"accrual", "merge_vendors", "repair_plan"}
    for name, target in actions.bound("odoo").items():
        module, _, attribute = target.partition(":")
        ledger = getattr(importlib.import_module(module), attribute)
        assert inspect.isclass(ledger) and ledger.__module__ == module, name


def test_the_close_builds_a_ledger_only_for_a_bound_action(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(close.actions, "bound", lambda profile: {"accrual": "x"})
    monkeypatch.setattr(close.identities, "as_persona", lambda persona: None)
    monkeypatch.setattr(close.identities, "action", lambda erp, name: 0)
    assert list(close.drafts(None, None)) == ["accrual"]  # type: ignore[arg-type]


KINDS = {"accrual": accrual, "merge_vendors": vendor_merge}
KINDS |= {"repair_plan": repair_plan}
KINDS |= {"hold_duplicate_payment": duplicates, "hold_over_award_payment": over_award}


def test_every_proposal_kind_is_a_declared_action_and_carries_its_parameters() -> None:
    assert {a["name"] for a in ACTIONS["actions"]} == set(KINDS)
    for declared in ACTIONS["actions"]:
        written = inspect.getsource(KINDS[declared["name"]].proposal)
        names = [
            p.get("name") or p["field"].split(".")[1] for p in declared.get("parameters") or []
        ]
        for key in ["kind", *names]:
            assert f'"{key}":' in written, (declared["name"], key)
