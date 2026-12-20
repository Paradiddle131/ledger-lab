"""Push the OKF bundle, `semantics/okf/`, to the lab's catalog context set with Google's `kcmd`.

`python -m semantics.catalog publish` lays the bundle over a fresh pull and pushes, so a dropped
concept is deleted, then reads back; `check` only reads back. kcmd is pinned in `semantics/kcmd/`
and installed on first use. Lab's own environment only; the owner creates the context set."""

import argparse
import importlib.util
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from semantics import bundle

REPO = Path(__file__).resolve().parents[1]
KCMD = REPO / "semantics" / "kcmd" / "node_modules" / ".bin" / "kcmd"
# platform/gcp/variables.tf's default region.
LOCATION = "us-central1"
CONTEXT_SET = "ledger-lab-okf"
# kcmd asks gcloud for an application-default token, which cloud sessions lack.
SHIM = """#!/bin/sh
case "$*" in
  "-q auth application-default print-access-token")
    exec "$KCMD_GCLOUD" auth print-access-token --verbosity=error ;;
  *) exec "$KCMD_GCLOUD" "$@" ;;
esac
"""
# gcloud and API errors name the account's email, the project's id and its number.
EMAIL = r"[\w.+-]+(?:@|%40)[\w-]+(?:\.[\w-]+)+"
# A pull reads every entry's links at once and can pass Dataplex's per-minute read quota.
RATE_LIMITED = "(status 429)"
BACKOFF = (30, 60)
Record = dict[str, Any]


class CatalogError(Exception):
    """Names the step; the project id, emails and long numbers are hidden."""


def lab_project(env: Mapping[str, str]) -> str | None:
    seam = REPO / "platform" / "gcp_project.py"
    spec = importlib.util.spec_from_file_location("gcp_project", seam)
    if spec is None or spec.loader is None:
        raise CatalogError(f"cannot load {seam.name}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.lab_project_or_none(env)


def hidden(text: str, project: str) -> str:
    """One pass over the raw text, an email tried first, so no rule meets another's leftovers."""
    return re.sub(rf"{EMAIL}|{re.escape(project)}|\d{{6,}}", "<hidden>", text)


def kcmd(args: Sequence[str], workspace: Path, project: str, step: str) -> str:
    if not KCMD.is_file():
        install = ["npm", "ci", "--ignore-scripts", "--no-audit", "--no-fund", "--silent"]
        try:
            done = subprocess.run(install, cwd=KCMD.parents[2], check=False, timeout=600)  # noqa: S603
        except (OSError, subprocess.TimeoutExpired) as error:
            raise CatalogError(f"{step}: kcmd did not install ({type(error).__name__})") from None
        if done.returncode != 0:
            raise CatalogError(f"{step}: kcmd did not install (npm ci in semantics/kcmd/)")
    shim = workspace.parent / "bin"
    shim.mkdir(exist_ok=True)
    (shim / "gcloud").write_text(SHIM)
    (shim / "gcloud").chmod(0o700)
    env = os.environ | {
        "PATH": f"{shim}{os.pathsep}{os.environ.get('PATH', '')}",
        "KCMD_GCLOUD": shutil.which("gcloud") or "gcloud",
        "CLOUDSDK_CORE_PROJECT": project,
        "CLOUDSDK_COMPUTE_REGION": LOCATION,
        "NODE_USE_ENV_PROXY": "1",
        "NODE_NO_WARNINGS": "1",
    }
    for wait in (*BACKOFF, None):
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
        out = hidden(done.stdout + done.stderr, project)
        if done.returncode == 0:
            return out
        if wait is None or RATE_LIMITED not in out:
            raise CatalogError(f"{step} failed:\n{out.strip()}")
        time.sleep(wait)
        if args[0] == "init":
            for left in workspace.iterdir():
                shutil.rmtree(left) if left.is_dir() else left.unlink()
    raise AssertionError("unreachable")


def pulled(project: str, scratch: Path) -> Path:
    workspace = scratch / "workspace"
    workspace.mkdir()
    scope = f"{project}.{LOCATION}.{CONTEXT_SET}"
    kcmd(["init", "--entry-group", scope, "--format", "okf"], workspace, project, "pull")
    return workspace


def records(folder: Path, *, from_catalog: bool) -> dict[str, Record]:
    """Each concept's frontmatter, labels and body, by entry id."""
    found = {}
    for path in sorted(folder.rglob("*.md")):
        if any(part.startswith(".") for part in path.relative_to(folder).parts):
            continue
        head: Record
        head, body = bundle.front(path)
        entry = path.relative_to(folder).with_suffix("").as_posix()
        if entry == "index":
            entry, head = "agents", {"type": "knowledge-base"} | head
        if from_catalog:
            residue: Record = head.pop("x-kcmd", None) or {}
            labels = (residue.get("entrySource") or {}).get("labels") or {}
        else:
            labels = bundle.labels(head)
            head.pop("extra", None)
        found[entry] = head | {"labels": labels, "body": body}
    return found


def differences(ours: Mapping[str, Record], theirs: Mapping[str, Record]) -> list[str]:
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
    ours = records(repo / bundle.BUNDLE, from_catalog=False)
    return differences(ours, theirs) if ours else [f"{bundle.BUNDLE}: no concept to compare"]


def publish(project: str, repo: Path = REPO) -> str:
    if not records(repo / bundle.BUNDLE, from_catalog=False).keys() - {"agents"}:
        raise CatalogError(f"push: {bundle.BUNDLE} holds no concept, so nothing is pushed")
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
