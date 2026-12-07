"""`make scan` fails on a planted key in a tracked file: the secret scan the gate relies on."""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
GIT = shutil.which("git") or "git"
MAKE = shutil.which("make")


def key() -> str:
    # Built from pieces so this file's own lines never match the key pattern.
    return "AK" + "IA" + "Z7Q3M9XK2PL8V4RT"


def make_scan(tmp_path: Path, files: dict[str, str]) -> subprocess.CompletedProcess[str]:
    """`make scan` with this repository's Makefile in a scratch git repository tracking `files`."""
    if MAKE is None:
        pytest.skip("no make: the `make scan` recipe did not run")
    repo = tmp_path / "scratch"
    repo.mkdir()
    # No parent make's flags and no parent git's repository reach the scratch repository.
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("MAKE", "GIT_")) and k not in ("MFLAGS", "GNUMAKEFLAGS")
    }
    env |= {"UV_PROJECT": str(REPO), "UV_NO_SYNC": "1", "GIT_CEILING_DIRECTORIES": str(tmp_path)}
    subprocess.run([GIT, "-C", str(repo), "init", "--quiet"], check=True, env=env)
    for name, text in files.items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text(text)
    subprocess.run([GIT, "-C", str(repo), "add", "--", *files], check=True, env=env)
    return subprocess.run(
        [MAKE, "--no-print-directory", "-f", str(REPO / "Makefile"), "-C", str(repo)]
        + ["-o", "sync", "scan"],
        capture_output=True,
        text=True,
        check=False,
        env=env,
    )


def test_make_scan_fails_on_a_key_in_a_tracked_file(tmp_path: Path) -> None:
    result = make_scan(
        tmp_path,
        {"README.md": "Public records.\n", "settings.py": f'aws_key = "{key()}"\n'},
    )
    assert result.returncode != 0, result.stdout + result.stderr
    assert "AWS Access Key" in result.stdout, result.stdout + result.stderr
