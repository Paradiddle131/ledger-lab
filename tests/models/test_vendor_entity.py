"""The `vendor_entity` model maps each landed vendor name to a legal entity, or to none.

The labelled sample of public companies must produce no wrong match.
"""

import csv
import json
from pathlib import Path
from typing import Any

import duckdb
import pytest
import yaml

from ingest.entities import REGISTER, Register, match_key
from ingest.fetch import landing_path
from ingest.individuals import is_organisation
from ingest.uk_transport.spend import BODIES
from tests.ingest.test_uk_transport_spend import beside_a_firm
from tests.models.dbt_build import HASHED, SAMPLE, SEEDS, Build, built, dbt, query

SOURCES = ("chicago-contracts", "chicago-payments", "uk-transport-spend")
# The match floor sits just under what the rules reach, so a regression turns the test red.
RECALL = 0.93


def labelled() -> list[dict[str, Any]]:
    return yaml.safe_load(SAMPLE.read_text())["vendors"]


def scored(build: Build) -> dict[str, Any]:
    found = {
        (entity, name): (lei, f"{status} {rule or ''}".strip())
        for entity, name, lei, status, rule in query(
            build, "select entity_id, vendor_name, lei, match_status, match_rule from vendor_entity"
        )
    }
    by_rule: dict[str, dict[str, int]] = {}
    matched = right = expected = 0
    wrong = []
    for vendor in labelled():
        lei, rule = found[(vendor["entity"], vendor["name"])]
        counts = by_rule.setdefault(rule, {"names": 0, "right": 0})
        counts["names"] += 1
        counts["right"] += lei == vendor["lei"]
        expected += vendor["lei"] is not None
        if lei is not None:
            matched += 1
            right += lei == vendor["lei"]
            if lei != vendor["lei"]:
                wrong.append(vendor["name"])
    return {
        "precision": right / matched,
        "recall": right / expected,
        "matched": matched,
        "expected": expected,
        "wrong": wrong,
        "by rule": by_rule,
    }


def test_the_sample_holds_fifty_organisations_with_their_expected_match() -> None:
    vendors = labelled()
    assert len(vendors) >= 50
    assert len({(v["entity"], v["name"]) for v in vendors}) == len(vendors)
    assert sum(v["lei"] is not None for v in vendors) >= 40
    assert any(v["lei"] is None for v in vendors), "some names have no record to match"
    seeded = {
        name: [row for row in csv.DictReader((SEEDS / f"{name}.csv").open())]
        for name in ("vendor_contracts_sample", "vendor_suppliers_sample")
    }
    names = {("chicago", r["vendor_name"]) for r in seeded["vendor_contracts_sample"]}
    names |= {("uk-transport", r["supplier"]) for r in seeded["vendor_suppliers_sample"]}
    assert {(v["entity"], v["name"]) for v in vendors} | {
        ("chicago", HASHED),
        ("uk-transport", HASHED),
    } == names, "the seeds hold the labelled names as landed vendors, and nothing else"
    with (SEEDS / "vendor_legal_entities_sample.csv").open() as records:
        leis = {r["LEI"] for r in csv.DictReader(records)}
    assert {v["lei"] for v in vendors if v["lei"]} <= leis


def test_the_matching_makes_no_wrong_match_on_the_labelled_sample(build: Build) -> None:
    score = scored(build)
    print("labelled sample:", score)
    assert score["wrong"] == []
    assert score["recall"] >= RECALL
    assert not any(rule.startswith("hashed") for rule in score["by rule"])


def test_a_hashed_name_is_never_matched(build: Build) -> None:
    rows = query(
        build,
        "select lei, match_status, match_rule, match_score from vendor_entity"
        " where vendor_name = ?",
        HASHED,
    )
    assert rows == [(None, "hashed", None, None)] * 2


def model_keys(build: Build, names: list[str]) -> list[str]:
    result = dbt(
        build.env,
        build.cwd,
        "compile",
        "--inline",
        "select {{ vendor_match_key('n') }} as k from names order by i",
        "--output",
        "json",
        "--quiet",
    )
    assert result.returncode == 0, result.stdout + result.stderr
    sql = json.loads(result.stdout)["compiled"]
    con = duckdb.connect()
    # One statement, not executemany: a row-by-row insert of the register took minutes.
    con.execute(
        "create table names as select generate_subscripts($1, 1) as i, unnest($1) as n",
        [names],
    )
    return [str(k) for (k,) in con.execute(sql).fetchall()]


def test_the_models_key_is_the_landings_key(build: Build) -> None:
    names = [
        "Apple Inc.",
        "ACME (U.K.) LTD",
        "Doe & Roe,  Limited",
        "Coöperatie Example U.A.",
        "Coo\u0308peratie Example",
        "Ex_ample's  Garage—North",
        "“Example”   Holdings",
        "Example² Holdings",
        "Großhandel Example GmbH",
        "Example™ Brands",
        "ＥＸＡＭＰＬＥ ＬＴＤ",
        "Example\u200bWidgets",
        "Example\u00a0Widgets",
        "İstanbul Example",
    ]
    assert model_keys(build, names) == [match_key(n) for n in names]


@pytest.mark.landed
def test_the_real_landing_matches_the_sample_and_every_vouched_name(tmp_path: Path) -> None:
    landing = landing_path().resolve()
    for name in (*SOURCES, REGISTER):
        if not (landing / name).exists():
            pytest.skip(f"{name} is not landed")
    build = built(tmp_path, "landed", landing)
    score = scored(build)
    print("labelled sample on the real register:", score)
    assert score["wrong"] == []
    assert score["recall"] >= RECALL
    by_rule = query(
        build,
        "select entity_id, match_status, match_rule, count(*), sum(landed_rows)"
        " from vendor_entity group by all order by all",
    )
    print("names and rows by entity and rule:", by_rule)
    register = Register.landed()
    shown = query(
        build,
        "select vendor_name, match_rule from vendor_entity"
        " where match_status <> 'hashed' and vendor_name <> 'REDACTED'",
    )
    organisations = {name for name, _ in shown if is_organisation(name, BODIES)}
    clear = [(name, rule) for name, rule in shown if register.vouches(name)]
    vouched = organisations | {name for name, _ in clear}
    rest = {name for name, _ in shown} - vouched
    print("names in clear on the register's word alone:", len(clear), "beside a firm:", len(rest))
    assert clear, "the register vouches for some names"
    assert all(beside_a_firm(name, vouched) for name in rest), "no clear name lacks evidence"
    assert {rule for name, rule in clear if name not in organisations} == {"exact"}, (
        "the model finds each vouching record"
    )
    names = [
        str(n)
        for (n,) in query(
            build,
            "select distinct vendor_name from vendor_entity where match_status <> 'hashed'",
        )
    ]
    names += [
        str(n)
        for (n,) in duckdb.connect()
        .execute(
            'select distinct "Entity_LegalName" from read_parquet(?)', [str(landing / REGISTER)]
        )
        .fetchall()
    ]
    differ = sum(a != match_key(n) for a, n in zip(model_keys(build, names), names, strict=True))
    print(f"names whose model key differs from the landing's: {differ} of {len(names)}")
    assert differ == 0
