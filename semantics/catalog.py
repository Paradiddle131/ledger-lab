"""Push the OKF bundle, `semantics/okf/`, to the lab's Knowledge Catalog context set with Google's
`kcmd`, and read it back.

`python -m semantics.catalog publish` pulls the context set into a fresh workspace, lays the bundle
over it and pushes, so a concept the bundle drops is deleted; then it reads back. `check` only
reads back. kcmd is pinned in `semantics/kcmd/`, installed there on first use (Node 22.12 or
later). Lab's own environment only, into the context set `platform/gcp/catalog.tf` grants; the
owner creates it."""

import argparse
import importlib.util
import os
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import yaml

from semantics import bundle

REPO = Path(__file__).resolve().parents[1]
KCMD = REPO / "semantics" / "kcmd" / "node_modules" / ".bin" / "kcmd"
# platform/gcp/variables.tf's default region; a test holds them equal.
LOCATION = "us-central1"
CONTEXT_SET = "ledger-lab-okf"
# kcmd reads the project, region and token from gcloud; this answers them for the lab alone.
SHIM = """#!/bin/sh
case "$*" in
  "-q auth application-default print-access-token")
    exec "$KCMD_GCLOUD" auth print-access-token --verbosity=error ;;
  "-q config get-value project") printf '%s\\n' "$LEDGER_LAB_GCP_PROJECT" ;;
  "-q config get-value compute/region") printf '%s\\n' "$KCMD_REGION" ;;
  *) exec "$KCMD_GCLOUD" "$@" ;;
esac
"""
Record = dict[str, Any]


class CatalogError(Exception):
    """The message names the step, with the project's id replaced."""


def lab_project(env: Mapping[str, str]) -> str | None:
    seam = REPO / "platform" / "gcp_project.py"
    spec = importlib.util.spec_from_file_location("gcp_project", seam)
    if spec is None or spec.loader is None:
        raise CatalogError(f"cannot load {seam.name}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.lab_project_or_none(env)


def kcmd(args: Sequence[str], workspace: Path, project: str, step: str) -> str:
    """kcmd's output, run in `workspace` on the lab's project and region alone."""
    if not KCMD.is_file():
        install = ["npm", "ci", "--ignore-scripts", "--no-audit", "--no-fund", "--silent"]
        if subprocess.run(install, cwd=KCMD.parents[2], check=False).returncode != 0:  # noqa: S603
            raise CatalogError(f"{step}: kcmd did not install (npm ci in {KCMD.parents[2].name}/)")
    shim = workspace.parent / "bin"
    shim.mkdir(exist_ok=True)
    (shim / "gcloud").write_text(SHIM)
    (shim / "gcloud").chmod(0o700)
    env = os.environ | {
        "PATH": f"{shim}{os.pathsep}{os.environ.get('PATH', '')}",
        "KCMD_GCLOUD": shutil.which("gcloud") or "gcloud",
        "KCMD_REGION": LOCATION,
        "NODE_USE_ENV_PROXY": "1",
        "NODE_NO_WARNINGS": "1",
    }
    try:
        done = subprocess.run(  # noqa: S603
            [str(KCMD), *args],
            cwd=workspace,
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=600,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise CatalogError(f"{step}: {type(error).__name__}") from None
    out = (done.stdout + done.stderr).replace(project, "<project>")
    if done.returncode != 0:
        raise CatalogError(f"{step} failed:\n{out.strip()}")
    return out


def pulled(project: str, scratch: Path) -> Path:
    """A fresh workspace holding the context set as kcmd pulls it."""
    workspace = scratch / "workspace"
    workspace.mkdir()
    scope = f"{project}.{LOCATION}.{CONTEXT_SET}"
    kcmd(["init", "--entry-group", scope, "--format", "okf"], workspace, project, "pull")
    return workspace


def records(folder: Path, *, from_catalog: bool) -> dict[str, Record]:
    """Each concept's fields as the catalog keeps them, by entry id: its labels (`extra` in the
    bundle, kcmd's `x-kcmd` residue after a pull), every other frontmatter key, and its body."""
    found = {}
    for path in sorted(folder.rglob("*.md")):
        if any(part.startswith(".") for part in path.relative_to(folder).parts):
            continue
        _, front, body = path.read_text(encoding="utf-8").split("---\n", 2)
        head: Record = yaml.safe_load(front) or {}
        entry = path.relative_to(folder).with_suffix("").as_posix()
        if entry == "index":
            # kcmd keeps the root index as the `agents` entry of type `knowledge-base`.
            entry, head = "agents", {"type": "knowledge-base"} | head
        if from_catalog:
            residue: Record = head.pop("x-kcmd", None) or {}
            labels = (residue.get("entrySource") or {}).get("labels") or {}
        else:
            labels = bundle.labels(head)
            head.pop("extra", None)
        found[entry] = head | {"labels": labels, "body": body.strip()}
    return found


def differences(ours: Mapping[str, Record], theirs: Mapping[str, Record]) -> list[str]:
    """One line per entry the catalog lacks, holds otherwise or holds beyond the bundle."""
    found = []
    for entry in sorted(ours.keys() | theirs.keys()):
        if entry not in theirs:
            found.append(f"{entry}: missing")
        elif entry not in ours:
            found.append(f"{entry}: in the catalog, not in the bundle")
        elif ours[entry] != theirs[entry]:
            keys = sorted(
                k
                for k in ours[entry].keys() | theirs[entry].keys()
                if ours[entry].get(k) != theirs[entry].get(k)
            )
            found.append(f"{entry}: {', '.join(keys)} differ")
    return found


def check(project: str, repo: Path = REPO) -> list[str]:
    with tempfile.TemporaryDirectory(prefix="catalog-") as scratch:
        workspace = pulled(project, Path(scratch))
        theirs = records(workspace / "bundle", from_catalog=True)
    return differences(records(repo / bundle.BUNDLE, from_catalog=False), theirs)


def publish(project: str, repo: Path = REPO) -> str:
    """kcmd's summary of what the push changed."""
    with tempfile.TemporaryDirectory(prefix="catalog-") as scratch:
        workspace = pulled(project, Path(scratch))
        shutil.rmtree(workspace / "bundle")
        shutil.copytree(repo / bundle.BUNDLE, workspace / "bundle")
        out = kcmd(["push"], workspace, project, "push")
    return out.strip().splitlines()[-1] if out.strip() else "pushed"


def main(argv: Sequence[str]) -> int:
    parser = argparse.ArgumentParser(description="push the OKF bundle to the catalog with kcmd")
    parser.add_argument("action", choices=["publish", "check"])
    args = parser.parse_args(argv)
    project = lab_project(os.environ)
    if project is None:
        print("catalog: only in the lab's own environment", file=sys.stderr)
        return 1
    try:
        if args.action == "publish":
            print(f"catalog: {publish(project)}")
        problems = check(project)
    except CatalogError as error:
        print(f"catalog: {error}", file=sys.stderr)
        return 1
    if problems:
        print("catalog: the context set differs from the bundle:", *problems, sep="\n  ")
        return 1
    print(f"catalog: all {len(records(REPO / bundle.BUNDLE, from_catalog=False))} concepts match")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
