"""The descriptions BigQuery shows on what personas read (`access/descriptions.py`)."""

import json
import re
from collections.abc import Sequence

import pytest

from access import descriptions, thresholds
from access.descriptions import Described, DescriptionError, Text, dbt_texts, described
from access.purpose_views import AGGREGATES
from access.row_policies import load
from agent.bigquery import load_catalogues, relations

PROJECT, WHERE = "the-lab", "somewhere"
SET = re.compile(r'alter column (\w+) set options \(description = ("(?:[^"\\]|\\.)*")\)')
WHOLE = re.compile(r'set options \(description = ("(?:[^"\\]|\\.)*")\)$')


class Bq:
    """A stand-in for `bq` that keeps the descriptions the statements set."""

    def __init__(self, wanted: Sequence[Described]) -> None:
        self.held = {(e.dataset, e.name): Text("", {}) for e in wanted}

    def apply(self, statement: str) -> None:
        dataset, name = re.findall(r"`the-lab\.(\w+)\.(\w+)`", statement)[0]
        text = self.held[dataset, name]
        columns = {c: json.loads(t) for c, t in SET.findall(statement)}
        table = text.table if columns else json.loads(WHOLE.findall(statement)[0])
        self.held[dataset, name] = Text(table, {**text.columns, **columns})

    def __call__(self, command: Sequence[str]) -> str:
        dataset, name = command[-1].removeprefix(f"{PROJECT}:").split(".")
        text = self.held[dataset, name]
        fields = [{"name": c, "description": t} for c, t in text.columns.items()]
        return json.dumps({"description": text.table, "schema": {"fields": fields}})


def published(wanted: Sequence[Described]) -> Bq:
    held = Bq(wanted)
    for statement in [sql for each in wanted for sql in each.sql(PROJECT)]:
        held.apply(statement)
    return held


def test_every_view_a_persona_reads_shows_a_text_on_itself_and_each_column() -> None:
    known = load_catalogues()
    texts = {(e.dataset, e.name): e.text for e in described()}
    read = {
        place
        for persona in known.access["personas"]
        for places in relations(persona["id"], known).values()
        for place in places
    }
    assert read and read <= texts.keys()
    assert all(texts[place].table and all(texts[place].columns.values()) for place in read)


def test_what_was_applied_reads_back_with_no_difference() -> None:
    wanted = described()
    assert descriptions.differences(PROJECT, WHERE, wanted, published(wanted)) == []


def test_a_text_changed_or_missing_in_bigquery_is_named() -> None:
    wanted = described()
    held = published(wanted)
    key = ("audit", "payments")
    columns = {**held.held[key].columns, "amount": "Something else."}
    del columns["currency"]
    held.held[key] = Text("", columns)
    assert sorted(descriptions.differences(PROJECT, WHERE, wanted, held)) == [
        "audit.payments",
        "audit.payments.amount",
        "audit.payments.currency",
    ]


def test_an_aggregate_view_says_whether_its_count_is_the_groups_or_one_rows() -> None:
    texts = {(e.dataset, e.name): e.text for e in described()}
    found = thresholds.views(load(), load(AGGREGATES))
    assert {view.count for view in found} == {"count_distinct", "max"}
    for view in found:
        text = texts[view.dataset, view.name]
        one_row = view.count == "max"
        assert ("on any one source row" in text.columns[view.units]) is one_row
        assert ("no source row of" in text.table) is one_row


def test_a_column_dbt_does_not_describe_is_refused() -> None:
    texts = dbt_texts()
    payments = texts["payments"]
    texts["payments"] = Text(payments.table, {**payments.columns, "amount": ""})
    with pytest.raises(DescriptionError, match="amount of payments"):
        described(texts)


def test_a_text_with_quotes_and_line_breaks_stays_one_string() -> None:
    text = 'a "quoted" \\ word\non two lines'
    (whole, _) = Described("view", "audit", "payments", Text(text, {"a": "b"})).sql(PROJECT)
    assert "\n" not in whole
    assert json.loads(WHOLE.findall(whole)[0]) == text
