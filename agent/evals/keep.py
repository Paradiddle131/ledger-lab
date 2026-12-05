"""Keep a run folder in the lab's eval runs bucket, so a run outlives the session that made it.

In the lab's own environment (`platform/gcp_project.py` names its project) a run folder is copied
to `gs://<lab project>-eval-runs` as one object at the bucket's root, `<run id>.tar.gz`, holding
the folder as `<run id>/...`, less each audit log's `kept/` files (the sealed values and their
salts, which `agent/sessions.py` purges after 30 days, so they never reach the bucket, which keeps
objects until deleted; the logs' chains still verify without them): one upload, which Cloud Storage
makes visible only once it is complete, so the bucket holds the whole folder or none of it, and no
object name holds a slash, which this network's proxy decodes in Cloud Storage's JSON API paths. A
resumed run copies its whole folder again over the same name. Elsewhere, another lab's session
included, it makes no call. The client is the landing's (`ingest/bucket.py`): gcsfs's plain one,
sending no credential of its own behind a cloud session's proxy and the machine's application
default credentials elsewhere.

`python -m agent.evals.keep <run id> [<folder>]` reads a kept run back into `<folder>` (default
`LEDGER_LAB_EVAL_RUNS`, else `eval-runs/`), whole or not at all: it unpacks into a temporary folder
beside the target and renames it into place, owner-only, as a run folder is made.
"""

import argparse
import importlib.util
import io
import os
import shutil
import sys
import tarfile
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from ingest.bucket import BucketError, cloud_storage

PROJECT_SEAM = Path(__file__).resolve().parents[2] / "platform" / "gcp_project.py"


class KeepError(Exception):
    """The eval runs bucket refused a write or a read; the message names the object, never the
    bucket, the project or an API's words."""


def bucket(env: Mapping[str, str]) -> str | None:
    """The eval runs bucket of the lab's own project, or None in any other environment."""
    spec = importlib.util.spec_from_file_location("gcp_project", PROJECT_SEAM)
    if spec is None or spec.loader is None:
        raise KeepError(f"cannot load {PROJECT_SEAM.name}")
    seam = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(seam)
    project = seam.lab_project_or_none(env)
    return None if project is None else f"{project}-eval-runs"


def archive(folder: Path) -> bytes:
    """The folder as a gzipped tar of `<folder name>/...`, its files in sorted order, less every
    file under a `kept` folder."""
    data = io.BytesIO()
    with tarfile.open(fileobj=data, mode="w:gz") as tar:
        for path in sorted(folder.rglob("*")):
            inside = path.relative_to(folder)
            if path.is_file() and "kept" not in inside.parts[:-1]:
                tar.add(path, arcname=f"{folder.name}/{inside}")
    return data.getvalue()


def cause(error: Exception) -> str:
    """What a failed call names: a `BucketError`'s own words, which name no bucket or account,
    such as a client that cannot be made for want of credentials; else only the error's type."""
    return str(error) if isinstance(error, BucketError) else type(error).__name__


def keep(folder: Path, env: Mapping[str, str], fs: Any = None) -> str | None:
    """Copy the run folder to the eval runs bucket as one object and return its name; None, with
    no call made, outside the lab's own environment."""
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
    """Read a kept run back into `into/<run id>`, whole or not at all; refuses outside the lab's
    own environment and when that folder exists."""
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
