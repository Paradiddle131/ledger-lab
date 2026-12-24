"""The OKF bundle: OKF's validator, each metric's surface, and the agent refusing a stale model."""

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest
import yaml

from agent import ask
from semantics import bundle, export

REPO = Path(__file__).resolve().parents[2]
VALIDATOR = (
    "https://raw.githubusercontent.com/open-knowledge-format/open-knowledge-format/"
    "dfef2d1572aba0f9a1b7d305f6cf02836b62cce1/skills/okf-generate/scripts/validate.py"
)
SHA256 = (
    "7f92df7d6a2118a5b7e5c388aa97de48f6ad31b942abc9e2fc7d344830661f49"  # pragma: allowlist secret
)


def test_the_bundle_passes_okfs_validator_with_no_warning(tmp_path: Path) -> None:
    served = httpx.get(VALIDATOR, timeout=60, follow_redirects=True)
    for wait in (2, 5, 15):
        if not served.is_server_error:
            break
        time.sleep(wait)
        served = httpx.get(VALIDATOR, timeout=60, follow_redirects=True)
    script = served.raise_for_status().content
    assert hashlib.sha256(script).hexdigest() == SHA256
    (tmp_path / "validate.py").write_bytes(script)
    run = subprocess.run(  # noqa: S603
        [sys.executable, "-I", "validate.py", str(REPO / bundle.BUNDLE), "--strict"],
        cwd=tmp_path,
        env={"PATH": os.environ["PATH"]},
        capture_output=True,
        text=True,
    )
    assert run.returncode == 0, run.stdout + run.stderr


def test_each_verified_query_asks_within_its_metrics_surface() -> None:
    model = yaml.safe_load((REPO / bundle.OSSIE).read_text())
    fields = {d["name"]: {f["name"] for f in d["fields"]} for d in model["datasets"]}
    surfaces = {h["metric"]: h for _, h, _ in bundle.concepts(REPO, "metrics")}
    for query in export.checked(REPO, export.VERIFIED)["verified_queries"]:
        surface = surfaces[query["metric"]]
        named = set(query["group_by"]) | set(
            re.findall(r"Dimension\('(\w+)'", query.get("where", ""))
        )
        for name in named:
            entity, field = name.split("__")
            asked = (
                surface.get("default_time_dimension")
                if entity == "metric_time"
                else next(f"{d}.{field}" for d, held in fields.items() if entity in held)
            )
            assert asked in surface["dimensions"], f"{query['id']} asks {name}"
    for surface in surfaces.values():
        for dimension in surface["dimensions"]:
            dataset, field = dimension.split(".")
            assert field in fields[dataset], dimension


def test_the_agent_refuses_a_context_written_for_another_model(tmp_path: Path) -> None:
    context = json.loads((REPO / export.CONTEXT).read_text())
    stale = tmp_path / "context.json"
    stale.write_text(json.dumps(context | {export.PIN: "sha256:another"}))
    assert ask.load_context(REPO / export.CONTEXT)
    with pytest.raises(bundle.BundleError, match="stale"):
        ask.load_context(stale)


def test_a_computation_without_its_sql_is_refused(tmp_path: Path) -> None:
    shutil.copytree(REPO / bundle.BUNDLE, tmp_path / bundle.BUNDLE)
    shutil.copyfile(REPO / export.VERIFIED, tmp_path / export.VERIFIED)
    query = tmp_path / bundle.BUNDLE / "computations" / "remaining-commitment.md"
    query.write_text(query.read_text().split("# Computation")[0])
    with pytest.raises(export.ExportError, match="sql"):
        export.checked(tmp_path, export.VERIFIED)


def test_a_model_edited_by_hand_breaks_every_pin(tmp_path: Path) -> None:
    shutil.copytree(REPO / bundle.BUNDLE, tmp_path / bundle.BUNDLE)
    model = (REPO / bundle.OSSIE).read_text()
    assert bundle.stale_pin(tmp_path, model) is None
    assert "pins another model" in (bundle.stale_pin(tmp_path, model + "# edited\n") or "")
    bundle.pin(tmp_path, model + "# edited\n")
    assert bundle.stale_pin(tmp_path, model + "# edited\n") is None
    surface = tmp_path / bundle.BUNDLE / "metrics" / "posted-amount.md"
    surface.write_text(
        surface.read_text().replace("/ledger_lab.ossie.yaml", "/other.ossie.yaml", 1)
    )
    found = bundle.stale_pin(tmp_path, model + "# edited\n") or ""
    assert "posted-amount.md names another model" in found
