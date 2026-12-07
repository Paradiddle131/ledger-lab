"""`make scan` fails on a planted key in a tracked file: the secret scan the gate relies on."""

import os
import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
GIT = shutil.which("git") or "git"
MAKE = shutil.which("make")


def key() -> str:
    # Built from pieces so this file's own lines never match the key pattern.
    return "AK" + "IA" + "Z7Q3M9XK2PL8V4RT"


def make_scan(
    tmp_path: Path,
    files: dict[str, str],
    *,
    repository: bool = True,
    track: bool = True,
    then: Callable[[Path], object] | None = None,
) -> subprocess.CompletedProcess[str]:
    """`make scan` with this repository's Makefile in a scratch folder holding `files`: a git
    repository tracking them, unless `repository` or `track` is false; `then` is called on it after
    they are tracked."""
    if MAKE is None:
        pytest.skip("no make: the `make scan` recipe did not run")
    repo = tmp_path / "scratch"
    repo.mkdir()
    # The recipe's `uv run` finds this repository's environment, already synced for this run.
    # No parent make's flags and no parent git's repository, index or object store reach the
    # scratch repository's own git calls or the make under test.
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("MAKE", "GIT_")) and k not in ("MFLAGS", "GNUMAKEFLAGS")
    }
    env |= {"UV_PROJECT": str(REPO), "UV_NO_SYNC": "1"}
    # git looks for a repository no higher than the scratch folder, whatever holds tmp_path.
    env |= {"GIT_CEILING_DIRECTORIES": str(tmp_path)}
    if repository:
        subprocess.run([GIT, "-C", str(repo), "init", "--quiet"], check=True, env=env)
    for name, text in files.items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text(text)
    if repository and track and files:
        subprocess.run([GIT, "-C", str(repo), "add", "--", *files], check=True, env=env)
    if then is not None:
        then(repo)
    return subprocess.run(
        [MAKE, "--no-print-directory", "-f", str(REPO / "Makefile"), "-C", str(repo)]
        + ["-o", "sync", "scan"],
        capture_output=True,
        text=True,
        check=False,
        env=env,
    )


KEYED = {"README.md": "Public records.\n", "settings.py": f'aws_key = "{key()}"\n'}


def folder(repo: Path) -> None:
    (repo / "settings.py").unlink()
    (repo / "settings.py").mkdir()


def sparse(repo: Path) -> object:
    command = [GIT, "-C", str(repo), "sparse-checkout", "set", "--no-cone", "/README.md"]
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    return subprocess.run(command, check=True, capture_output=True, env=env)


# Each leaves settings.py, which holds a key, tracked but not a file in the working tree.
MISSING: dict[str, Callable[[Path], object]] = {
    "deleted": lambda repo: (repo / "settings.py").unlink(),
    "left out by a sparse checkout": sparse,
    "replaced by a folder": folder,
}


def test_make_scan_fails_on_a_key_in_a_tracked_file(tmp_path: Path) -> None:
    result = make_scan(
        tmp_path,
        {"README.md": "Public records.\n", "settings.py": f'aws_key = "{key()}"\n'},
    )
    assert result.returncode != 0, result.stdout + result.stderr
    assert "AWS Access Key" in result.stdout, result.stdout + result.stderr


@pytest.mark.parametrize("how", MISSING)
def test_make_scan_fails_when_a_tracked_file_is_missing(tmp_path: Path, how: str) -> None:
    result = make_scan(tmp_path, KEYED, then=MISSING[how])
    assert result.returncode != 0, result.stdout + result.stderr
    assert "missing from the working tree" in result.stderr, result.stderr
    assert "no secret" not in result.stdout, result.stdout


def test_make_scan_reads_a_tracked_file_named_like_an_option(tmp_path: Path) -> None:
    # A tracked file named like detect-secrets' own option would silence every finding if the
    # recipe passed the paths without `--` before them.
    files = {"--exclude-lines=.": "x\n", "settings.py": f'aws_key = "{key()}"\n'}
    result = make_scan(tmp_path, files)
    assert result.returncode != 0, result.stdout + result.stderr
    assert "AWS Access Key" in result.stdout, result.stdout + result.stderr
