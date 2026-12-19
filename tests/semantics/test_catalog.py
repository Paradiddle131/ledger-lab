"""Publishing the metric context to the catalog glossary (`semantics/catalog.py`), on a fake."""

import json
import os
import subprocess
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from fences import blocks, unquote, variable

from agent import ask
from operations import release
from semantics import bundle, catalog, export

PROJECT = "the-lab-project"
ROOT = catalog.glossary(PROJECT)
CONTEXT = json.loads((catalog.REPO / catalog.CONTEXT).read_text(encoding="utf-8"))


class Glossary:
    """The glossary as the REST API serves it, two terms a page, its project named by number."""

    def __init__(self) -> None:
        self.terms: dict[str, dict[str, Any]] = {}
        self.calls: list[tuple[str, str, dict[str, str]]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/v1/")
        params = dict(request.url.params)
        self.calls.append((request.method, path, params))
        body = json.loads(request.content) if request.content else {}
        if path == f"{ROOT}/terms" and request.method == "GET":
            names = sorted(self.terms)
            start = int(params.get("pageToken") or 0)
            page = [self.terms[n] for n in names[start : start + 2]]
            more = {"nextPageToken": str(start + 2)} if start + 2 < len(names) else {}
            return httpx.Response(200, json={"terms": page} | more)
        if path == f"{ROOT}/terms" and request.method == "POST":
            return self.store(params["termId"], body)
        if path.startswith(f"{ROOT}/terms/") and request.method == "PATCH":
            key = path.rsplit("/", 1)[-1]
            fields = params["updateMask"].split(",")
            return self.store(key, self.terms[key] | {f: body[f] for f in fields})
        return httpx.Response(400, json={"error": f"no route for {request.method} {path}"})

    def store(self, key: str, term: dict[str, Any]) -> httpx.Response:
        parent = term["parent"].replace(PROJECT, "123456789012")
        name = f"{ROOT.replace(PROJECT, '123456789012')}/terms/{key}"
        self.terms[key] = term | {"name": name, "parent": parent}
        return httpx.Response(200, json=self.terms[key])


@pytest.fixture
def fake() -> Iterator[tuple[Glossary, httpx.Client]]:
    glossary = Glossary()
    with httpx.Client(transport=httpx.MockTransport(glossary)) as client:
        yield glossary, client


def test_every_glossary_entry_and_verified_query_is_published_and_reads_back(
    fake: tuple[Glossary, httpx.Client],
) -> None:
    glossary, client = fake
    published = catalog.publish(client, PROJECT, CONTEXT)
    queries = sum(len(m.get("verified_queries", [])) for m in CONTEXT["metrics"].values())
    assert len(published) == len(CONTEXT["glossary"]) + queries
    assert catalog.check(client, PROJECT, CONTEXT) == []
    term = glossary.terms["accrual"]
    assert term["description"] == CONTEXT["glossary"]["accrual"]["definition"]
    assert catalog.publish(client, PROJECT, CONTEXT) == []


def test_a_term_changed_in_the_catalog_is_reported_and_put_back_alone(
    fake: tuple[Glossary, httpx.Client],
) -> None:
    glossary, client = fake
    catalog.publish(client, PROJECT, CONTEXT)
    glossary.terms["accrual"]["description"] = "Edited in the catalog."
    del glossary.terms["query-spend-against-award"]
    assert catalog.check(client, PROJECT, CONTEXT) == [
        "accrual: differs",
        "query-spend-against-award: missing",
    ]
    glossary.calls.clear()
    assert catalog.publish(client, PROJECT, CONTEXT) == ["accrual", "query-spend-against-award"]
    writes = [(m, p.rsplit("/", 1)[-1], q) for m, p, q in glossary.calls if m != "GET"]
    assert writes == [
        ("PATCH", "accrual", {"updateMask": "description"}),
        ("POST", "terms", {"termId": "query-spend-against-award"}),
    ]
    assert catalog.check(client, PROJECT, CONTEXT) == []


def test_a_refused_call_names_the_step_not_the_project() -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        return httpx.Response(403, json={"error": f"denied for {PROJECT}"})

    with (
        httpx.Client(transport=httpx.MockTransport(refuse)) as client,
        pytest.raises(catalog.CatalogError, match="list terms: status 403") as refused,
    ):
        catalog.publish(client, PROJECT, CONTEXT)
    assert PROJECT not in str(refused.value)


@pytest.mark.parametrize("env", [{}, {"GCP_PROJECT": "another-lab", "LEDGER_LAB_GCP_PROJECT": "x"}])
def test_outside_the_labs_own_environment_nothing_is_called(
    env: dict[str, str], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    for name in ("GCP_PROJECT", "LEDGER_LAB_GCP_PROJECT"):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(catalog, "token", lambda: pytest.fail("a token was minted"))
    assert catalog.main(["check"]) == 1
    assert "own environment" in capsys.readouterr().err


def test_the_glossary_published_to_is_the_one_platform_gcp_declares() -> None:
    declared = blocks("resource")[("google_dataplex_glossary", "metrics")]
    assert unquote(declared["glossary_id"]) == catalog.GLOSSARY
    assert declared["location"] == "${var.region}"
    assert unquote(variable("region")["default"]) == catalog.LOCATION


@pytest.mark.catalog
def test_the_published_glossary_reads_back_as_the_context() -> None:
    project = catalog.lab_project(os.environ)
    assert project is not None, "runs only in the lab's own environment"
    headers = {"Authorization": f"Bearer {catalog.token()}"}
    with httpx.Client(headers=headers, timeout=60) as client:
        catalog.publish(client, project, CONTEXT)
        assert catalog.check(client, project, CONTEXT) == []


@pytest.mark.catalog
def test_a_changed_definition_reaches_the_catalog_and_the_agent_in_one_release(
    tmp_path: Path,
) -> None:
    project = catalog.lab_project(os.environ)
    assert project is not None, "runs only in the lab's own environment"
    tree = tmp_path / "tree"
    subprocess.run(["git", "clone", "-q", "--shared", str(catalog.REPO), str(tree)], check=True)  # noqa: S603, S607
    before = release.components(tree)
    metrics = tree / "semantics" / "metricflow" / "contracts.yml"
    old = "term: spend-against-award, role: headline, version: 1}"
    assert old in metrics.read_text()
    metrics.write_text(metrics.read_text().replace(old, old.replace("1}", "2}")))
    # Its verified queries carry its version (`semantics/export.py` holds them equal).
    for query in (tree / "semantics" / "okf" / "computations").glob("spend-against-award*.md"):
        query.write_text(query.read_text().replace("version: 1\n", "version: 2\n"))
    assert export.main([], tree) == 0
    assert release.components(tree)["metrics"] != before["metrics"]
    changed = json.loads((tree / catalog.CONTEXT).read_text())
    headers = {"Authorization": f"Bearer {catalog.token()}"}
    with httpx.Client(headers=headers, timeout=60) as client:
        try:
            catalog.publish(client, project, changed)
            found = catalog.read(client, catalog.glossary(project))
            assert found["query-spend-against-award"]["labels"]["version"] == "2"
            assert (
                ask.load_context(tree / catalog.CONTEXT, tree / bundle.OSSIE)[
                    "spend-against-award"
                ].version
                == 2
            )
        finally:
            catalog.publish(client, project, CONTEXT)
        assert catalog.check(client, project, CONTEXT) == []
