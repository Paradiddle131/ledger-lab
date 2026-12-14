"""Anchor an eval run's audit log heads where the agent may only create and read.

`anchor` runs at each close of a run; `python -m agent.anchor <run folder>` checks the run against
each anchor. An anchor is named from the run and its record count, so a resume anchors anew.
A rewrite before the first anchor passes."""

import argparse
import contextlib
import json
import os
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from agent.audit import ChainBroken, canonical, read_log, verify_chain
from agent.evals import keep
from ingest.bucket import cloud_storage

Heads = dict[str, dict[str, Any]]


class AnchorError(Exception):
    """The message names the object, never the bucket, project or an API's words."""


def bucket(env: Mapping[str, str]) -> str | None:
    lab = keep.project(env)
    return None if lab is None else f"{lab}-audit-heads"


def heads(folder: Path) -> Heads:
    """Each non-empty log under `folder`, by its path there: its last seq and digest."""
    found: Heads = {}
    for log in sorted(folder.rglob("log.jsonl")):
        records = read_log(log.read_bytes())
        last = verify_chain(records)
        if records:
            found[log.relative_to(folder).as_posix()] = {"seq": len(records) - 1, "digest": last}
    return found


def check(folder: Path, anchored: Heads) -> None:
    """Refuse a log that is missing, broken, or whose anchored record no longer matches."""
    for path, head in anchored.items():
        log = folder / path
        if not log.is_file():
            raise ChainBroken(f"{path}: anchored, but no longer in the run")
        records = read_log(log.read_bytes())
        verify_chain(records)
        seq = head["seq"]
        if seq >= len(records) or records[seq]["digest"] != head["digest"]:
            raise ChainBroken(f"{path}: record {seq} does not match its anchored head")


def anchor(folder: Path, env: Mapping[str, str], fs: Any = None) -> str | None:
    root = bucket(env)
    found = heads(folder)
    if root is None or not found:
        return None
    count = sum(head["seq"] + 1 for head in found.values())
    name = f"{folder.name}/{count:09d}.json"
    data = canonical(found)
    try:
        fs = cloud_storage() if fs is None else fs
        fs.pipe_file(f"{root}/{name}", data)
    except Exception as error:
        # A resume that wrote no record names the same anchor, which the bucket refuses to replace.
        with contextlib.suppress(Exception):
            if fs is not None and fs.cat_file(f"{root}/{name}") == data:
                return name
        raise AnchorError(f"cannot anchor {name} ({keep.cause(error)})") from None
    return name


def _listed(env: Mapping[str, str], fs: Any, under: str, what: str) -> tuple[Any, list[str]]:
    root = bucket(env)
    if root is None:
        raise AnchorError("anchors are read only in the lab's own environment")
    try:
        fs = cloud_storage() if fs is None else fs
        try:
            return fs, sorted(fs.ls(f"{root}/{under}".rstrip("/"), detail=False))
        except FileNotFoundError:
            return fs, []
    except Exception as error:
        raise AnchorError(f"cannot read {what} ({keep.cause(error)})") from None


def runs(env: Mapping[str, str], fs: Any = None) -> list[str]:
    _, paths = _listed(env, fs, "", "the anchored runs")
    return sorted(path.rstrip("/").rsplit("/", 1)[-1] for path in paths)


def anchors(run: str, env: Mapping[str, str], fs: Any = None) -> dict[str, Heads]:
    fs, paths = _listed(env, fs, run, f"the anchors of {run}")
    try:
        found = {path.rsplit("/", 1)[-1]: json.loads(fs.cat_file(path)) for path in paths}
    except Exception as error:
        raise AnchorError(f"cannot read the anchors of {run} ({keep.cause(error)})") from None
    if not found:
        raise AnchorError(f"{run} has no anchor")
    return dict(sorted(found.items()))


def verify(folder: Path, env: Mapping[str, str], fs: Any = None) -> list[str]:
    """Check `folder` against every anchor of its run, and that the newest covers every record."""
    found = anchors(folder.name, env, fs)
    for anchored in found.values():
        check(folder, anchored)
    if heads(folder) != found[max(found)]:
        raise ChainBroken(f"{folder.name} holds records or logs after its newest anchor")
    return list(found)


def main(argv: Sequence[str]) -> int:
    parser = argparse.ArgumentParser(description="check an eval run's logs against its anchors")
    parser.add_argument("folder", type=Path)
    args = parser.parse_args(argv)
    try:
        names = verify(args.folder, os.environ)
    except (AnchorError, ChainBroken) as error:
        print(f"anchor: {error}", file=sys.stderr)
        return 1
    print(f"{args.folder.name}: matches its {len(names)} anchors")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
