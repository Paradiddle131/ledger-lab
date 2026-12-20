"""Keep a run folder in the lab's eval runs bucket, so it outlives its session.

Only in the lab's own environment; the `kept/` files stay out, as they are purged after 30 days.
Reads back with `python -m agent.evals.keep`."""

import argparse
import importlib.util
import io
import json
import os
import shutil
import sys
import tarfile
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from inspect_ai.log import EvalLog, list_eval_logs, read_eval_log

from ingest.bucket import BucketError, cloud_storage

PROJECT_SEAM = Path(__file__).resolve().parents[2] / "platform" / "gcp_project.py"


VERDICT = "verdict"


def newest_log(folder: Path) -> EvalLog | None:
    """A run folder's newest Inspect log: a retry's holds the samples it kept."""
    found = list_eval_logs(str(folder), recursive=False)
    return read_eval_log(found[0]) if found else None


def verdicts(folder: Path) -> list[dict[str, Any]]:
    """A run folder's verdict lines in play order; older runs keep them in `verdicts.jsonl`."""
    if (log := newest_log(folder)) is None:
        old = folder / "verdicts.jsonl"
        lines = old.read_text(encoding="utf-8").splitlines() if old.exists() else []
        return [json.loads(line) for line in lines]
    order = {sid: n for n, sid in enumerate(log.eval.dataset.sample_ids or [])}
    played = sorted(log.samples or [], key=lambda s: (s.epoch, order.get(s.id, len(order))))
    return [
        dict(s.scores[VERDICT].metadata or {}) for s in played if s.scores and VERDICT in s.scores
    ]


class KeepError(Exception):
    """The message names the object, never the bucket, project or an API's words."""


def project(env: Mapping[str, str]) -> str | None:
    spec = importlib.util.spec_from_file_location("gcp_project", PROJECT_SEAM)
    if spec is None or spec.loader is None:
        raise KeepError(f"cannot load {PROJECT_SEAM.name}")
    seam = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(seam)
    return seam.lab_project_or_none(env)


def bucket(env: Mapping[str, str]) -> str | None:
    lab = project(env)
    return None if lab is None else f"{lab}-eval-runs"


def archive(folder: Path) -> bytes:
    data = io.BytesIO()
    with tarfile.open(fileobj=data, mode="w:gz") as tar:
        for path in sorted(folder.rglob("*")):
            inside = path.relative_to(folder)
            if path.is_file() and "kept" not in inside.parts[:-1]:
                tar.add(path, arcname=f"{folder.name}/{inside}")
    return data.getvalue()


def cause(error: Exception) -> str:
    return str(error) if isinstance(error, BucketError) else type(error).__name__


def keep(folder: Path, env: Mapping[str, str], fs: Any = None) -> str | None:
    root = bucket(env)
    if root is None:
        return None
    name = f"{folder.name}.tar.gz"
    try:
        fs = cloud_storage() if fs is None else fs
        fs.pipe_file(f"{root}/{name}", archive(folder))
    except Exception as error:
        raise KeepError(f"cannot upload {name} ({cause(error)})") from None
    return name


def fetch(run_id: str, into: Path, env: Mapping[str, str], fs: Any = None) -> Path:
    """Read a kept run back, whole or not at all."""
    root = bucket(env)
    if root is None:
        raise KeepError("a kept run is read only in the lab's own environment")
    target = into / run_id
    if target.exists():
        raise KeepError(f"{target} exists")
    name = f"{run_id}.tar.gz"
    try:
        fs = cloud_storage() if fs is None else fs
        data = fs.cat_file(f"{root}/{name}")
    except Exception as error:
        raise KeepError(f"cannot read {name} ({cause(error)})") from None
    into.mkdir(parents=True, exist_ok=True)
    scratch = Path(tempfile.mkdtemp(prefix=".keep-", dir=into))
    try:
        try:
            with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
                if any(
                    Path(os.path.normpath(m.name)).parts[:1] != (run_id,) for m in tar.getmembers()
                ):
                    raise KeepError(f"{name} holds files outside {run_id}/")
                tar.extractall(scratch, filter="data")
        except (tarfile.TarError, OSError, EOFError) as error:
            raise KeepError(f"cannot unpack {name} ({type(error).__name__})") from None
        unpacked = scratch / run_id
        for path in [unpacked, *unpacked.rglob("*")]:
            path.chmod(0o700 if path.is_dir() else 0o600)
        unpacked.rename(target)
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    return target


def main(argv: Sequence[str]) -> int:
    from agent.evals.runs import DEFAULT_RUNS, RUNS_VARIABLE

    parser = argparse.ArgumentParser(description="read a kept eval run back from its bucket")
    parser.add_argument("run_id")
    parser.add_argument("folder", nargs="?", type=Path)
    args = parser.parse_args(argv)
    into = args.folder or Path(os.environ.get(RUNS_VARIABLE) or DEFAULT_RUNS)
    try:
        print(fetch(args.run_id, into, os.environ))
    except KeepError as error:
        print(f"keep: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
