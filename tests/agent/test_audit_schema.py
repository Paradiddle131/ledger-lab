"""Refusal of broken audit records: their chain, links and bound SQL."""

import copy
import json
from typing import Any

import pytest
import yaml
from conftest import REPO
from jsonschema import Draft202012Validator

from agent.audit import (
    ChainBroken,
    LinkBroken,
    UnboundValue,
    bind,
    canonical,
    check_bound,
    check_times,
    load_record,
    new_salt,
    record_digest,
    seal,
    sealed_result,
    verify_chain,
    verify_links,
)

SCHEMA = REPO / "agent/audit.schema.json"
EXAMPLES = REPO / "tests/agent/audit_examples.yaml"
CLEAR_VALUE = "Chicago paid 1234.50"


@pytest.fixture(scope="module")
def schema() -> dict[str, Any]:
    doc = json.loads(SCHEMA.read_text())
    Draft202012Validator.check_schema(doc)
    return doc


@pytest.fixture(scope="module")
def validator(schema: dict[str, Any]) -> Draft202012Validator:
    return Draft202012Validator(schema)


@pytest.fixture
def examples() -> dict[str, Any]:
    return yaml.safe_load(EXAMPLES.read_text())


def example(position: int) -> dict[str, Any]:
    return yaml.safe_load(EXAMPLES.read_text())["records"][position]


def errors(validator: Draft202012Validator, record: dict[str, Any]) -> list[str]:
    return [e.message for e in validator.iter_errors(record)]


def at(value: Any, path: str) -> Any:
    for step in path.split("/"):
        value = value[int(step)] if isinstance(value, list) else value[step]
    return value


def put(record: dict[str, Any], path: str, value: Any) -> None:
    parent, _, last = path.rpartition("/")
    (at(record, parent) if parent else record)[last] = value


def personas_of(record: dict[str, Any]) -> dict[str, str]:
    named: dict[str, str] = {}
    if record["kind"] == "answer":
        if "persona" in record["asker"]:
            named[record["asker"]["persona"]] = "human"
        for run in record["runs"]:
            named.setdefault(run["as"], "any")
    elif record["kind"] == "proposal":
        named[record["requester"]["persona"]] = "human"
        named[record["agent"]] = "agent"
    elif record["kind"] == "approval":
        named[record["approver"]] = "human"
    return named


def unknown_personas(record: dict[str, Any], access: dict[str, Any]) -> list[str]:
    kinds = {p["id"]: p["kind"] for p in access["personas"]}
    return sorted(
        persona
        for persona, kind in personas_of(record).items()
        if persona not in kinds or kind not in ("any", kinds[persona])
    )


def test_the_examples_validate_their_chain_and_links_verify_and_their_sql_is_bound(
    validator: Draft202012Validator, examples: dict[str, Any]
) -> None:
    records = examples["records"]
    assert [r["kind"] for r in records] == ["answer", "proposal", "approval", "posting"]
    for record in records:
        assert errors(validator, record) == [], record["seq"]
        check_times(record)
        for run in record.get("runs", []):
            check_bound(run["query"]["text"], run["engine"])
    head = verify_chain(records)
    assert head == records[-1]["digest"]
    assert verify_chain(records[1:], prev=records[0]["digest"], seq=1) == head
    verify_links(records)
    assert [load_record(canonical(r).decode()) for r in records] == records


def test_a_field_the_record_requires_is_refused_when_missing(
    validator: Draft202012Validator,
) -> None:
    record = example(0)
    del record["at"]
    assert errors(validator, record) != []


@pytest.mark.parametrize("field", ["approval", "entry"])
def test_a_posting_without_what_it_names_is_refused(
    field: str, validator: Draft202012Validator
) -> None:
    record = example(3)
    del record[field]
    assert errors(validator, record) != []


def test_a_refused_call_carries_no_text_of_the_model(validator: Draft202012Validator) -> None:
    record = example(0) | {"refused": [{"reason": "policy"}]}
    assert errors(validator, record) == []
    for text in ({"reason": CLEAR_VALUE}, {"reason": "policy", "message": "x"}):
        assert errors(validator, record | {"refused": [text]}) != []


def test_an_unknown_field_is_refused(validator: Draft202012Validator) -> None:
    record = example(0)
    record["unknown_field"] = "x"
    assert errors(validator, record) != []


@pytest.mark.parametrize(
    ("position", "path", "value"),
    [
        (0, "answer", CLEAR_VALUE),
        (0, "digest", "A" * 64),
        (0, "runs/0/as", "Nobody"),
        (3, "entry", CLEAR_VALUE),
        (3, "approval/digest", "A" * 64),
        (3, "approval/persona", "approver"),
        (3, "approver", "approver"),
    ],
)
def test_a_wrong_value_is_refused(
    position: int, path: str, value: Any, validator: Draft202012Validator
) -> None:
    record = example(position)
    assert errors(validator, record) == []
    put(record, path, value)
    assert errors(validator, record) != [], path


def test_only_the_repair_desk_asks_back_and_it_keeps_its_plan_out_of_the_native_fields(
    validator: Draft202012Validator,
) -> None:
    record = example(0) | {"outcome": "asked", "runs": [], "metrics": []}
    assert errors(validator, record) != []
    record["agent"] = "repair-desk"
    assert errors(validator, record) == []
    assert errors(validator, record | {"reason": "policy"}) != []
    assert errors(validator, record | {"aggregate_tables": []}) != []
    without = {k: v for k, v in record.items() if k != "answer"}
    assert errors(validator, without) != []


def test_a_refused_or_stopped_turn_states_its_reason_and_only_no_identity_leaves_out_the_persona(
    validator: Draft202012Validator,
) -> None:
    record = example(0)
    record.update(outcome="abstained", runs=[], metrics=[])
    assert errors(validator, record) == []
    record.update(outcome="refused", reason="policy")
    assert errors(validator, record) == []
    record.update(outcome="refused", reason="unplanned")
    assert errors(validator, record) == []
    record.update(outcome="refused", reason="model-refusal-cap")
    assert errors(validator, record) != [], "the refusal cap stops a turn and refuses none"
    record.update(outcome="stopped", reason="model-call-cap")
    assert errors(validator, record) == []
    record.update(outcome="stopped", reason="unplanned")
    assert errors(validator, record) != [], "an unplanned call refuses, it stops no turn"
    record.update(outcome="refused", reason="no-identity")
    assert errors(validator, record) != [], "a turn with no identity names a persona"
    del record["asker"]["persona"]
    assert errors(validator, record) == []
    record["runs"] = example(0)["runs"]
    assert errors(validator, record) != [], "a turn with no identity ran a query"
    record.update(runs=[], outcome="refused", reason="policy")
    assert errors(validator, record) != [], "only a turn with no identity has no persona"


def test_a_failed_turn_states_its_reason_keeps_its_runs_and_has_no_answer_seal(
    validator: Draft202012Validator,
) -> None:
    record = example(0)
    record.update(outcome="failed", reason="model-error")
    assert errors(validator, record) != [], "a failed turn showed no answer to seal"
    del record["answer"]
    assert errors(validator, record) == [], "a failed turn keeps the runs that returned"
    record.update(runs=[], metrics=[])
    assert errors(validator, record) == []
    del record["reason"]
    assert errors(validator, record) != [], "a failed turn states its reason"


@pytest.mark.parametrize(
    ("path", "named"), [("runs/0/as", "nobody-at-all"), ("asker/persona", "proposer")]
)
def test_a_persona_the_catalogue_lacks_or_holds_as_another_kind_is_refused(
    path: str, named: str, validator: Draft202012Validator, access: dict[str, Any]
) -> None:
    record = example(0)
    put(record, path, named)
    assert errors(validator, record) == []
    assert unknown_personas(record, access) == [named]


def test_a_time_that_is_no_real_instant_is_refused(validator: Draft202012Validator) -> None:
    record = example(0)
    put(record, "at", "2026-02-30T10:00:05Z")
    record["digest"] = record_digest(record)
    assert errors(validator, record) == [], "the pattern alone lets it through"
    with pytest.raises(ChainBroken, match="not a real instant"):
        verify_chain([record])


def test_the_canonical_form_is_rfc_8785s() -> None:
    values = {
        "numbers": [333333333.33333329, 1e30, 4.50, 2e-3, 0.000000000000000000000000001],
        "string": '€$\u000f\nA\'B"\\\\"/',
        "literals": [None, True, False],
    }
    assert (
        canonical(values)
        == (
            r'{"literals":[null,true,false],"numbers":[333333333.3333333,1e+30,4.5,0.002,1e-27],'
            r'"string":"€$\u000f\nA'
            "'"
            r'B\"\\\\\"/"}'
        ).encode()
    )


def test_a_broken_previous_digest_is_found(examples: dict[str, Any]) -> None:
    records = copy.deepcopy(examples["records"])
    records[1]["prev"] = records[1]["digest"]
    records[1]["digest"] = record_digest(records[1])
    with pytest.raises(ChainBroken, match="record 1: prev"):
        verify_chain(records)
    with pytest.raises(ChainBroken, match="record 0: prev"):
        verify_chain(examples["records"], prev="f" * 64)


def test_a_body_that_does_not_match_its_digest_is_found(examples: dict[str, Any]) -> None:
    records = copy.deepcopy(examples["records"])
    records[0]["runs"][0]["query"]["text"] += " or true"
    with pytest.raises(ChainBroken, match="record 0: the body"):
        verify_chain(records)


def test_a_record_removed_or_moved_without_rewriting_what_follows_is_found(
    examples: dict[str, Any],
) -> None:
    records = copy.deepcopy(examples["records"])
    with pytest.raises(ChainBroken, match="expected position 1"):
        verify_chain([records[0], records[2]])
    records[1]["seq"], records[2]["seq"] = 2, 1
    for record in records:
        record["digest"] = record_digest(record)
    with pytest.raises(ChainBroken, match="record 1: prev"):
        verify_chain([records[0], records[2], records[1]])


def test_a_malformed_header_is_a_broken_chain(examples: dict[str, Any]) -> None:
    record = copy.deepcopy(examples["records"][0])
    record["seq"] = True
    with pytest.raises(ChainBroken, match="not an integer"):
        verify_chain([record])


def test_a_log_line_with_a_duplicate_key_is_refused(examples: dict[str, Any]) -> None:
    line = canonical(examples["records"][0]).decode()
    assert load_record(line) == examples["records"][0]
    with pytest.raises(ChainBroken, match="duplicate key"):
        load_record(line[:-1] + ',"outcome":"abstained"}')


def broken_link(change: str) -> list[dict[str, Any]]:
    records = yaml.safe_load(EXAMPLES.read_text())["records"]
    approval = records[2]
    if change == "another digest":
        approval["proposal"]["digest"] = "f" * 64
    elif change.startswith("the requester"):
        approval["approver"] = records[1]["requester"]["persona"]
        if change == "the requester rejects":
            approval["decision"] = "rejected"
    elif change == "a stranger withdraws":
        approval["decision"] = "withdrawn"
    posting = records[3]
    if change == "another approval":
        posting["approval"]["seq"] = 1
    elif change == "another entry":
        posting["entry"] = "example-move-2"
    elif change == "another approval digest":
        posting["approval"]["digest"] = "f" * 64
    elif change == "a later record":
        posting["approval"]["seq"] = 3
    elif change == "posted twice":
        records.append({**posting, "seq": 4})
    elif change == "a rejection":
        approval["decision"] = "rejected"
    return records


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ("another digest", "digest does not match"),
        ("the requester", "decided their own proposal"),
        ("the requester rejects", "decided their own proposal"),
        ("a stranger withdraws", "another person withdrew"),
        ("another approval", "record 3: names a record that is not an approval"),
        ("a rejection", "record 3: names a record that is not an approval"),
        ("another entry", "posts another entry"),
        ("another approval digest", "record 3: the approval's digest does not match"),
        ("a later record", "record 3: names no earlier record"),
        ("posted twice", "a second posting"),
    ],
)
def test_an_approval_or_posting_that_does_not_hold_against_what_it_names_is_refused(
    change: str, message: str
) -> None:
    verify_links(broken_link("none"))
    with pytest.raises(LinkBroken, match=message):
        verify_links(broken_link(change))


@pytest.mark.parametrize(
    ("sql", "engine"),
    [
        ("select count(*) from payments where entity_id = 'chicago'", "duckdb"),
        ("select count(*) from payments where amount > 25000", "duckdb"),
        ("select count(*) from payments where entity_id = b'chicago'", "bigquery"),
    ],
)
def test_sql_carrying_a_value_in_clear_is_refused(sql: str, engine: str) -> None:
    with pytest.raises(UnboundValue):
        check_bound(sql, engine)


@pytest.mark.parametrize(
    ("sql", "engine"),
    [
        ("select count(*) from payments where entity_id = $entity and amount > 0", "duckdb"),
        ("select count(*) from payments where entity_id = @entity and not is_repeat", "bigquery"),
    ],
)
def test_sql_with_every_value_bound_passes(sql: str, engine: str) -> None:
    check_bound(sql, engine)


UNREADABLE = {
    "deep": "select * from " + "(" * 1000 + "select 1" + ")" * 1000,
    "open-string": "select count(*) from payments where entity_id = 'chicago",
}


@pytest.mark.parametrize("sql", UNREADABLE.values(), ids=UNREADABLE.keys())
@pytest.mark.parametrize("read", [check_bound, bind], ids=["check_bound", "bind"])
def test_sql_that_cannot_be_read_is_refused_as_not_parsing(sql: str, read: Any) -> None:
    with pytest.raises(UnboundValue, match="does not parse"):
        read(sql, "duckdb")


def test_a_seal_refuses_a_salt_too_short_to_hide_its_value() -> None:
    with pytest.raises(ValueError, match="at least 22 base64url"):
        seal("x" * 21, "value")
    assert seal(new_salt(), "value") != seal(new_salt(), "value")


def test_a_result_seals_alike_in_any_row_order() -> None:
    rows = [["b", "2"], ["a", None], ["a", "1"]]
    salt = new_salt()
    assert seal(salt, sealed_result(["k", "v"], rows)) == seal(
        salt, sealed_result(["k", "v"], list(reversed(rows)))
    )
    assert sealed_result(["k", "v"], rows) != sealed_result(["v", "k"], rows)
