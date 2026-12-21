import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest

from ingest import lineage
from ingest.fetch import SOURCES, landing_path, load_sources, location, request_url
from ingest.load import load
from tests.ingest.test_load import BUCKET, ENV, LANDED, PROJECT, Bq, bucket_holding
from tests.models.dbt_build import PROJECT as DBT_PROJECT
from tests.models.dbt_build import Build, built


def to_file(monkeypatch: pytest.MonkeyPatch, path: Path) -> dict[str, str]:
    settings = {
        "OPENLINEAGE__TRANSPORT__TYPE": "file",
        "OPENLINEAGE__TRANSPORT__LOG_FILE_PATH": str(path),
        "OPENLINEAGE__TRANSPORT__APPEND": "true",
    }
    for key, value in settings.items():
        monkeypatch.setenv(key, value)
    return settings


def events(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text().splitlines()]


def test_each_load_sends_its_landed_file_in_and_its_table_out(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    to_file(monkeypatch, tmp_path / "events.jsonl")
    load(LANDED, ENV, Bq(), bucket_holding(*LANDED))
    edges = [
        ((e["inputs"][0]["namespace"], e["inputs"][0]["name"]), e["outputs"][0]["name"])
        for e in events(tmp_path / "events.jsonl")
    ]
    assert edges == [
        ((f"gs://{BUCKET}", "chicago-contracts"), f"{PROJECT}.landed.chicago_contracts"),
        ((f"gs://{BUCKET}", "ecb-rates"), f"{PROJECT}.landed.ecb_rates"),
    ]


def test_a_lineage_transport_that_fails_stops_no_load(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    to_file(monkeypatch, tmp_path / "no-such-folder" / "events.jsonl")
    tables = load(LANDED, ENV, Bq(), bucket_holding(*LANDED))
    assert [t.table for t in tables] == ["landed.chicago_contracts", "landed.ecb_rates"]
    assert capsys.readouterr().err.count("lineage: not sent") == 2


@pytest.mark.parametrize(
    ("variables", "clients"),
    [
        ({}, 0),
        ({"OPENLINEAGE_URL": "", "OPENLINEAGE__TRANSPORT__TYPE": ""}, 0),
        ({"OPENLINEAGE_CONFIG": "openlineage.yml", "OPENLINEAGE_NAMESPACE": "x"}, 0),
        ({"OPENLINEAGE_URL": "http://localhost:5000"}, 2),
    ],
)
def test_only_a_set_url_or_transport_makes_a_client(
    monkeypatch: pytest.MonkeyPatch, variables: dict[str, str], clients: int
) -> None:
    for key in [k for k in os.environ if k.startswith("OPENLINEAGE")]:
        monkeypatch.delenv(key)
    for key, value in variables.items():
        monkeypatch.setenv(key, value)
    made: list[None] = []
    monkeypatch.setattr(lineage, "OpenLineageClient", lambda: made.append(None))
    load(LANDED, ENV, Bq(), bucket_holding(*LANDED))
    assert len(made) == clients


def test_dbt_ol_traces_a_mart_to_the_models_it_is_built_from(
    build: Build, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    path = tmp_path / "dbt.jsonl"
    env = build.env | to_file(monkeypatch, path)
    project = ["--project-dir", str(DBT_PROJECT), "--profiles-dir", str(DBT_PROJECT)]
    dbt_ol = Path(sys.executable).with_name("dbt-ol")
    subprocess.run(
        [
            dbt_ol,
            "send-events",
            *project,
            "--target",
            "local",
            "--target-path",
            str(build.cwd / "target"),
        ],
        env=env,
        cwd=build.cwd,
        check=True,
        capture_output=True,
    )
    inputs: dict[str, set[str]] = {}
    for event in events(path):
        for output in event.get("outputs", []):
            inputs.setdefault(output["name"], set()).update(i["name"] for i in event["inputs"])
    reached, todo = set(), ["ledger_lab.main.payments"]
    while todo:
        name = todo.pop()
        if name not in reached:
            reached.add(name)
            todo.extend(inputs.get(name, ()))
    assert {
        "ledger_lab.main.stg_chicago__payments",
        "ledger_lab.main.stg_uk_transport__spend",
    } <= reached


def walk(events: list[dict[str, Any]], start: set[str]) -> set[tuple[str, str]]:
    """The source downloads (URL path, SHA-256) reached from `start`, through the models, the
    landed tables and the fetch that landed them."""
    inputs: dict[str, set[str]] = {}
    fetched: dict[str, set[tuple[str, str]]] = {}
    for event in events:
        for output in event.get("outputs", []):
            inputs.setdefault(output["name"], set()).update(i["name"] for i in event["inputs"])
            for symlink in output.get("facets", {}).get("symlinks", {}).get("identifiers", []):
                fetched.setdefault(symlink["name"], set()).update(
                    (i["name"], i["facets"]["checksum"]["sha256"]) for i in event["inputs"]
                )
    reached: set[tuple[str, str]] = set()
    seen, todo = set(), list(start)
    while todo:
        name = todo.pop()
        if name in seen:
            continue
        seen.add(name)
        todo.extend(inputs.get(name, ()))
        reached |= fetched.get(name.split(".", 1)[-1], set())
    return reached


@pytest.mark.landed
def test_a_payments_figure_traces_to_its_source_file_and_checksum(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    landing = landing_path().resolve()
    sources = load_sources(SOURCES)
    for name in ("chicago-contracts", "chicago-payments", "uk-transport-spend"):
        if not (landing / name).exists():
            pytest.skip(f"{name} is not landed")
    (tmp_path / "build").mkdir()
    build = built(tmp_path / "build", "landed", landing)
    path = tmp_path / "events.jsonl"
    env = build.env | to_file(monkeypatch, path)
    project = ["--project-dir", str(DBT_PROJECT), "--profiles-dir", str(DBT_PROJECT)]
    target = ["--target", "local", "--target-path", str(build.cwd / "target")]
    dbt_ol = Path(sys.executable).with_name("dbt-ol")
    subprocess.run(
        [dbt_ol, "send-events", *project, *target],
        env=env,
        cwd=build.cwd,
        check=True,
        capture_output=True,
    )
    members = ("chicago-contracts", "chicago-payments")
    downloads = {str(request_url(sources[m])): sources[m]["sha256"] for m in members}
    lineage.fetched("chicago", downloads, location(landing), members)
    sent = events(path)
    [mart] = [
        o for e in sent for o in e.get("outputs", []) if o["name"].endswith(".main.payments")
    ][-1:]
    amount = mart["facets"]["columnLineage"]["fields"]["amount"]["inputFields"]
    reached = walk(sent, {field["name"] for field in amount})
    payments = sources["chicago-payments"]
    assert (httpx.URL(payments["query"]["url"]).path, payments["sha256"]) in reached
    print("payments.amount reaches:", sorted(reached))


def test_an_extract_sends_its_posting_sources_in_and_its_checksum_out(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    to_file(monkeypatch, tmp_path / "events.jsonl")
    lineage.posted("erp-journal-lines", ["chicago-payments"], "file:///landing", "ab" * 32)
    (sent,) = events(tmp_path / "events.jsonl")
    assert [(i["namespace"], i["name"]) for i in sent["inputs"]] == [
        ("ledger-lab", "landed.chicago_payments")
    ]
    (out,) = sent["outputs"]
    assert (out["name"], out["facets"]["checksum"]["sha256"]) == ("erp-journal-lines", "ab" * 32)
