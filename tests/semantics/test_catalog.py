"""Pushing the OKF bundle to the catalog with kcmd (`semantics/catalog.py`), and reading it back."""

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml
from fences import unquote, variable

from agent import ask
from semantics import bundle, catalog, export

OURS = catalog.records(catalog.REPO / bundle.BUNDLE, from_catalog=False)


def as_pulled(source: Path, folder: Path) -> Path:
    """The bundle as kcmd's pull writes it: labels in `x-kcmd`, the root index as `agents.md`."""
    shutil.copytree(source, folder)
    (folder / "index.md").rename(folder / "agents.md")
    for path in folder.rglob("*.md"):
        _, front, body = path.read_text().split("---\n", 2)
        head = yaml.safe_load(front)
        if path.name == "agents.md":
            head["type"] = "knowledge-base"
        labels = bundle.labels(head)
        head.pop("extra", None)
        head["x-kcmd"] = {"v": 1, "entryType": "document", "entrySource": {"labels": labels}}
        path.write_text(f"---\n{yaml.safe_dump(head, sort_keys=False)}---\n\n{body}")
    return folder


def test_every_concept_reads_back_with_its_description_and_labels(tmp_path: Path) -> None:
    pulled = as_pulled(catalog.REPO / bundle.BUNDLE, tmp_path / "bundle")
    assert catalog.differences(OURS, catalog.records(pulled, from_catalog=True)) == []
    term = OURS["terms/accrual"]
    context = json.loads((catalog.REPO / export.CONTEXT).read_text())
    assert term["description"] == context["glossary"]["accrual"]["definition"]
    assert term["labels"] == {"owner": "group-controller"}
    assert OURS["computations/spend-against-award"]["labels"]["version"].isdigit()


def test_a_lost_label_an_edited_body_and_an_unknown_entry_are_each_named(tmp_path: Path) -> None:
    pulled = as_pulled(catalog.REPO / bundle.BUNDLE, tmp_path / "bundle")
    accrual = pulled / "terms" / "accrual.md"
    accrual.write_text(accrual.read_text().replace("owner: group-controller", "owner: auditor"))
    query = pulled / "computations" / "remaining-commitment.md"
    query.write_text(query.read_text().replace("select", "select distinct", 1))
    (pulled / "terms" / "voucher.md").rename(pulled / "terms" / "stray.md")
    assert catalog.differences(OURS, catalog.records(pulled, from_catalog=True)) == [
        "computations/remaining-commitment: body differ",
        "terms/accrual: labels differ",
        "terms/stray: in the catalog, not in the bundle",
        "terms/voucher: missing",
    ]


def test_every_label_fits_the_catalogs_label_rules() -> None:
    for entry, record in OURS.items():
        for key, value in record["labels"].items():
            assert re.fullmatch(r"[a-z][a-z0-9_-]{0,62}", key), (entry, key)
            assert isinstance(value, str) and re.fullmatch(r"[a-z0-9_-]{0,63}", value), (entry, key)


@pytest.mark.parametrize("env", [{}, {"GCP_PROJECT": "another-lab", "LEDGER_LAB_GCP_PROJECT": "x"}])
def test_outside_the_labs_own_environment_kcmd_is_never_run(
    env: dict[str, str], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    for name in ("GCP_PROJECT", "LEDGER_LAB_GCP_PROJECT"):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(catalog, "kcmd", lambda *a: pytest.fail("kcmd ran"))
    assert catalog.main(["check"]) == 1
    assert "own environment" in capsys.readouterr().err


def test_kcmd_gets_the_labs_project_region_and_token_and_a_failure_hides_who_and_which(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gcloud = tmp_path / "real" / "gcloud"
    gcloud.parent.mkdir()
    # Answers as gcloud does: config from CLOUDSDK_* first, an error naming the account.
    gcloud.write_text(
        '#!/bin/sh\ncase "$*" in\n'
        '  "-q config get-value project") echo "$CLOUDSDK_CORE_PROJECT" ;;\n'
        '  "-q config get-value compute/region") echo "$CLOUDSDK_COMPUTE_REGION" ;;\n'
        '  "auth print-access-token --verbosity=error") echo "[jane.doe@example.org]" >&2 ;;\n'
        "esac\n"
    )
    fake = tmp_path / "kcmd"
    fake.write_text(
        "#!/bin/sh\nfor q in 'config get-value project' 'config get-value compute/region' \\\n"
        "  'auth application-default print-access-token'; do gcloud -q $q; done\n"
        'p="$CLOUDSDK_CORE_PROJECT"\n'
        'echo "projects/$p/locations/us-central1/entryGroups/ledger-lab-okf (status 429)" >&2\n'
        "echo 'API not used in project 123456789012' >&2\n"
        'echo "denied for lab-agent@${p}.iam.gserviceaccount.com" >&2\n'
        'echo "on serviceAccounts/lab-agent%40${p}.iam.gserviceaccount.com" >&2\n'
        'echo "and ${p}@appspot.gserviceaccount.com" >&2\n'
        "exit 3\n"
    )
    for script in (gcloud, fake):
        script.chmod(0o700)
    monkeypatch.setattr(catalog, "KCMD", fake)
    monkeypatch.setattr(catalog, "BACKOFF", (0, 0))
    monkeypatch.setenv("PATH", f"{gcloud.parent}{os.pathsep}{os.environ['PATH']}")
    (tmp_path / "workspace").mkdir()
    with pytest.raises(catalog.CatalogError) as failed:
        catalog.kcmd(["pull"], tmp_path / "workspace", "the-lab-482913", "pull")
    error = str(failed.value)
    assert "the-lab" not in error
    assert "@" not in error and "%40" not in error
    assert re.search(r"\d{6,}", error) is None
    assert error.splitlines() == [
        "pull failed:",
        "<hidden>",
        catalog.LOCATION,
        "[<hidden>]",
        "projects/<hidden>/locations/us-central1/entryGroups/ledger-lab-okf (status 429)",
        "API not used in project <hidden>",
        "denied for <hidden>",
        "on serviceAccounts/<hidden>",
        "and <hidden>",
    ]


def test_a_rate_limited_pull_starts_again_from_an_empty_workspace_and_then_gives_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tries = tmp_path / "tries"
    fake = tmp_path / "kcmd"
    # Leaves a half pull behind; a non-empty workspace means it was not cleared.
    fake.write_text(
        '#!/bin/sh\necho try >> "$TRIES"\n[ -z "$(ls)" ] || exit 9\ntouch half\n'
        '[ "$(wc -l < "$TRIES")" -ge "$PASS_ON" ] && exit 0\n'
        "echo 'Error: failed to read entry links (status 429)' >&2; exit 1\n"
    )
    fake.chmod(0o700)
    monkeypatch.setattr(catalog, "KCMD", fake)
    monkeypatch.setattr(catalog, "BACKOFF", (0, 0))
    monkeypatch.setenv("TRIES", str(tries))
    monkeypatch.setenv("PASS_ON", "3")
    (tmp_path / "workspace").mkdir()
    catalog.kcmd(["init"], tmp_path / "workspace", "p", "pull")
    assert tries.read_text().count("try") == 3
    tries.unlink()
    monkeypatch.setenv("PASS_ON", "4")
    for left in (tmp_path / "workspace").iterdir():
        left.unlink()
    with pytest.raises(catalog.CatalogError, match="status 429"):
        catalog.kcmd(["init"], tmp_path / "workspace", "p", "pull")
    assert tries.read_text().count("try") == 3


def test_an_empty_bundle_is_neither_pushed_nor_read_back_as_a_match(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / bundle.BUNDLE).mkdir(parents=True)
    (tmp_path / "workspace" / "bundle").mkdir(parents=True)
    monkeypatch.setattr(catalog, "pulled", lambda project, scratch: tmp_path / "workspace")
    assert catalog.check("p", tmp_path) == [f"{bundle.BUNDLE}: no concept to compare"]
    monkeypatch.setattr(catalog, "kcmd", lambda *a: pytest.fail("kcmd ran"))
    with pytest.raises(catalog.CatalogError, match="holds no concept"):
        catalog.publish("p", tmp_path)
    (tmp_path / bundle.BUNDLE / "index.md").write_text("---\ntitle: Index only\n---\n")
    with pytest.raises(catalog.CatalogError, match="holds no concept"):
        catalog.publish("p", tmp_path)


def test_the_context_set_is_in_the_region_platform_gcp_declares() -> None:
    assert unquote(variable("region")["default"]) == catalog.LOCATION


@pytest.mark.catalog
def test_the_pushed_context_set_reads_back_as_the_bundle() -> None:
    project = catalog.lab_project(os.environ)
    assert project is not None, "runs only in the lab's own environment"
    catalog.publish(project)
    assert catalog.check(project) == []


@pytest.mark.catalog
def test_a_changed_definition_reaches_the_catalog_and_the_agent_in_one_release(
    tmp_path: Path,
) -> None:
    project = catalog.lab_project(os.environ)
    assert project is not None, "runs only in the lab's own environment"
    tree = tmp_path / "tree"
    subprocess.run(["git", "clone", "-q", "--shared", str(catalog.REPO), str(tree)], check=True)  # noqa: S603, S607
    metrics = tree / "semantics" / "metricflow" / "contracts.yml"
    old = "term: spend-against-award, role: headline, version: 1}"
    assert old in metrics.read_text()
    metrics.write_text(metrics.read_text().replace(old, old.replace("1}", "2}")))
    # Its verified queries carry its version (`semantics/export.py` holds them equal).
    for query in (tree / "semantics" / "okf" / "computations").glob("spend-against-award*.md"):
        query.write_text(query.read_text().replace('version: "1"\n', 'version: "2"\n'))
    assert export.main([], tree) == 0
    try:
        catalog.publish(project, tree)
        assert catalog.check(project, tree) == []
        assert "computations/spend-against-award: labels differ" in catalog.check(project)
        context = ask.load_context(tree / export.CONTEXT, tree / bundle.OSSIE)
        assert context["spend-against-award"].version == 2
    finally:
        catalog.publish(project)
    assert catalog.check(project) == []
