"""Checks the installed files against each distribution's `RECORD`, and restores missing ones.

Wheels share files (`dbt/__init__.py`), so removing one wheel deletes a file from under the others.
"""

import csv
import importlib.metadata
import os
import shutil
import subprocess
import sys
from collections.abc import Iterable


def recorded(dist: importlib.metadata.Distribution) -> list[str]:
    """The paths `RECORD` lists, read from the file: `Distribution.files` omits the missing ones."""
    text = dist.read_text("RECORD") or ""
    return [row[0] for row in csv.reader(text.splitlines()) if row and row[0]]


def missing(dists: Iterable[importlib.metadata.Distribution]) -> dict[str, list[str]]:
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
