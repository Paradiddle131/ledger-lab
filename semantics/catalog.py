"""Publish the metric context's glossary and verified queries to the lab's catalog glossary.

`python -m semantics.catalog publish` creates or updates one term per glossary entry and per
verified query, then reads them back; `check` only reads back. Either fails on a difference. Lab's
own environment only, into the glossary `platform/gcp/glossary.tf` declares. Nothing is deleted:
a term the context drops stays until the owner removes it."""

import argparse
import importlib.util
import json
import os
import shutil
import subprocess
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import httpx

from semantics.export import CONTEXT

REPO = Path(__file__).resolve().parents[1]
# platform/gcp/variables.tf's default region; a test holds them equal.
LOCATION = "us-central1"
GLOSSARY = "ledger-lab-metrics"
API = "https://dataplex.googleapis.com/v1"
CATEGORIES = {"terms": "Finance terms", "verified-queries": "Verified queries"}
SENT = ("displayName", "description", "labels")
Term = dict[str, Any]


class CatalogError(Exception):
    """The message names the term or step, never the project or an API's words."""


def lab_project(env: Mapping[str, str]) -> str | None:
    seam = REPO / "platform" / "gcp_project.py"
    spec = importlib.util.spec_from_file_location("gcp_project", seam)
    if spec is None or spec.loader is None:
        raise CatalogError(f"cannot load {seam.name}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.lab_project_or_none(env)


def glossary(project: str) -> str:
    return f"projects/{project}/locations/{LOCATION}/glossaries/{GLOSSARY}"


def terms(context: Mapping[str, Any]) -> dict[str, Term]:
    """The terms the context gives, by term id."""
    wanted: dict[str, Term] = {}
    for key, entry in sorted(context["glossary"].items()):
        wanted[key] = {
            "displayName": entry["term"],
            "description": entry["definition"],
            "labels": {"owner": entry["owner"]},
            "category": "terms",
        }
    for metric, block in sorted(context["metrics"].items()):
        for query in block.get("verified_queries", []):
            # Query ids share names with glossary terms, and a glossary's term ids are one set.
            wanted[f"query-{query['id']}"] = {
                "displayName": query["question"],
                "description": query["sql"].strip(),
                "labels": {"metric": metric, "version": str(block["version"])},
                "category": "verified-queries",
            }
    return wanted


def token() -> str:
    gcloud = shutil.which("gcloud") or "gcloud"
    try:
        done = subprocess.run(  # noqa: S603
            [gcloud, "auth", "print-access-token", "--verbosity=error"],
            capture_output=True,
            text=True,
            check=False,
            timeout=120,
        )
    except (OSError, subprocess.TimeoutExpired):
        raise CatalogError("no login token (gcloud did not run)") from None
    if done.returncode != 0 or not done.stdout.strip():
        raise CatalogError("no login token (gcloud printed none)")
    return done.stdout.strip()


def call(client: httpx.Client, method: str, path: str, step: str, **kwargs: Any) -> Any:
    """The answer's JSON, or None on a 404."""
    try:
        answer = client.request(method, f"{API}/{path}", **kwargs)
    except httpx.HTTPError as error:
        raise CatalogError(f"{step}: {type(error).__name__}") from None
    if answer.status_code == 404:
        return None
    if answer.status_code >= 400:
        raise CatalogError(f"{step}: status {answer.status_code}")
    return answer.json()


def read(client: httpx.Client, root: str) -> dict[str, Term]:
    """The glossary's terms by term id, shaped as `terms` shapes them."""
    found: dict[str, Term] = {}
    page = ""
    while True:
        params: dict[str, Any] = {"pageSize": 1000} | ({"pageToken": page} if page else {})
        body = call(client, "GET", f"{root}/terms", "list terms", params=params)
        if body is None:
            raise CatalogError("list terms: the glossary is not there")
        for term in body.get("terms", []):
            # The API may name the project by number: only the category's id is compared.
            parent = term.get("parent", "")
            found[term["name"].rsplit("/", 1)[-1]] = {
                "displayName": term.get("displayName", ""),
                "description": term.get("description", ""),
                "labels": term.get("labels", {}),
                "category": parent.rsplit("/categories/", 1)[-1]
                if "/categories/" in parent
                else "",
            }
        if not (page := body.get("nextPageToken", "")):
            return found


def publish(client: httpx.Client, project: str, context: Mapping[str, Any]) -> list[str]:
    """Create or update each term that differs; return their ids."""
    root = glossary(project)
    for category, title in CATEGORIES.items():
        if call(client, "GET", f"{root}/categories/{category}", f"read {category}") is None:
            body = {"displayName": title, "parent": root}
            params = {"categoryId": category}
            call(
                client, "POST", f"{root}/categories", f"create {category}", json=body, params=params
            )
    found = read(client, root)
    changed = []
    for key, term in terms(context).items():
        body = {f: term[f] for f in SENT} | {"parent": f"{root}/categories/{term['category']}"}
        if key not in found:
            call(
                client, "POST", f"{root}/terms", f"create {key}", json=body, params={"termId": key}
            )
        elif found[key] != term:
            fields = [f for f in term if found[key][f] != term[f]]
            mask = ",".join("parent" if f == "category" else f for f in fields)
            path = f"{root}/terms/{key}"
            call(client, "PATCH", path, f"update {key}", json=body, params={"updateMask": mask})
        else:
            continue
        changed.append(key)
    return changed


def check(client: httpx.Client, project: str, context: Mapping[str, Any]) -> list[str]:
    """One line per term of the context the glossary lacks or holds otherwise."""
    found = read(client, glossary(project))
    return [
        f"{key}: {'missing' if key not in found else 'differs'}"
        for key, term in terms(context).items()
        if found.get(key) != term
    ]


def main(argv: Sequence[str]) -> int:
    parser = argparse.ArgumentParser(description="publish the metric context to the catalog")
    parser.add_argument("action", choices=["publish", "check"])
    args = parser.parse_args(argv)
    project = lab_project(os.environ)
    if project is None:
        print("catalog: only in the lab's own environment", file=sys.stderr)
        return 1
    context = json.loads((REPO / CONTEXT).read_text(encoding="utf-8"))
    try:
        headers = {"Authorization": f"Bearer {token()}"}
        with httpx.Client(headers=headers, timeout=60) as client:
            if args.action == "publish":
                print(f"catalog: {len(publish(client, project, context))} terms created or updated")
            problems = check(client, project, context)
    except CatalogError as error:
        print(f"catalog: {error}", file=sys.stderr)
        return 1
    if problems:
        print("catalog: the glossary differs from the context:", *problems, sep="\n  ")
        return 1
    print(f"catalog: all {len(terms(context))} terms match the context")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
