"""The project environment's installed files, checked against what each distribution recorded,
and restored from the lock when one is missing.

Wheels may ship the same file: `dbt/__init__.py`, the `dbt` namespace's, is in `dbt-core`,
`dbt-duckdb` and the `bigquery` group's `dbt-bigquery`. Removing a wheel removes every file its
`RECORD` lists, so `uv sync --locked` after `uv sync --locked --group bigquery` deletes that file
from under the wheels that keep it, and `import dbt` then finds a namespace with no `__file__`.

`python platform/installed_files.py` lists each distribution of the running environment with a
file its `RECORD` names and the disk lacks, and fails when there is one. With `--repair`
(`make sync`, after `uv sync --locked`), it has uv reinstall those distributions from the lock
(`uv sync --locked --reinstall-package <name>`), which writes their files back, then checks again
and fails, naming what is still missing, when the reinstall did not restore it.
"""

import csv
import importlib.metadata
import os
import shutil
import subprocess
import sys
from collections.abc import Iterable


def recorded(dist: importlib.metadata.Distribution) -> list[str]:
    """The paths `dist`'s `RECORD` lists. Read from the file itself: `Distribution.files` leaves out
    the paths that are not on disk, which are the ones looked for here."""
    text = dist.read_text("RECORD") or ""
    return [row[0] for row in csv.reader(text.splitlines()) if row and row[0]]


def missing(dists: Iterable[importlib.metadata.Distribution]) -> dict[str, list[str]]:
    """Each distribution's name with the files its `RECORD` lists that are not on disk."""
    lacking: dict[str, list[str]] = {}
    for dist in dists:
        gone = [path for path in recorded(dist) if not os.path.lexists(str(dist.locate_file(path)))]
        if gone:
            lacking[dist.metadata["Name"]] = sorted(gone)
    return dict(sorted(lacking.items()))


def describe(lacking: dict[str, list[str]]) -> str:
    return "\n".join(f"  {name}: {', '.join(files)}" for name, files in lacking.items())


def uv() -> str:
    return os.environ.get("UV") or shutil.which("uv") or "uv"


def repair(names: Iterable[str]) -> int:
    """uv's reinstall of `names` from the lock into the project environment; its exit status."""
    reinstall = [arg for name in names for arg in ("--reinstall-package", name)]
    return subprocess.run([uv(), "sync", "--locked", *reinstall], check=False).returncode  # noqa: S603


def main(argv: list[str]) -> int:
    if argv not in ([], ["--repair"]):
        print("usage: installed_files.py [--repair]", file=sys.stderr)
        return 2
    lacking = missing(importlib.metadata.distributions())
    if not lacking:
        return 0
    print(f"installed files missing:\n{describe(lacking)}", file=sys.stderr)
    if not argv:
        return 1
    print(f"reinstalling {', '.join(lacking)} from the lock", file=sys.stderr)
    status = repair(lacking)
    # Read again from disk, as the reinstall left it.
    still = missing(importlib.metadata.distributions())
    if status != 0 or still:
        detail = describe(still) if still else "  (uv failed before checking)"
        print(
            f"the reinstall (exit status {status}) left files missing:\n{detail}", file=sys.stderr
        )
        return 1
    print("installed files restored", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
