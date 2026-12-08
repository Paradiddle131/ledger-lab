"""The `make scan` secret scan catches a planted key and fails a recipe that scans no file.

A false positive takes `# pragma: allowlist secret` on its line."""

import os
import shutil
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

import pytest

HOOK = Path(sys.executable).with_name("detect-secrets-hook")
REPO = Path(__file__).resolve().parents[1]
GIT = shutil.which("git") or "git"
MAKE = shutil.which("make")


def key() -> str:
    # Built from pieces so this file's own lines never match the key pattern.
    return "AK" + "IA" + "Z7Q3M9XK2PL8V4RT"


def scan(*files: Path) -> subprocess.CompletedProcess[str]:
    assert HOOK.is_file(), "detect-secrets is missing: run `uv sync`"
    return subprocess.run(
        [str(HOOK), *map(str, files)], capture_output=True, text=True, check=False
    )


def test_a_planted_key_fails_the_scan(tmp_path: Path) -> None:
    planted = tmp_path / "settings.py"
    planted.write_text(f'aws_key = "{key()}"\n')
    result = scan(planted)
    assert result.returncode == 1
    assert "AWS Access Key" in result.stdout


def test_a_clean_file_passes_the_scan(tmp_path: Path) -> None:
    clean = tmp_path / "notes.md"
    clean.write_text("Figures are public records.\n")
    assert scan(clean).returncode == 0


def make_scan(
    tmp_path: Path,
    files: dict[str, str],
    *,
    repository: bool = True,
    track: bool = True,
    then: Callable[[Path], object] | None = None,
) -> subprocess.CompletedProcess[str]:
    if MAKE is None:
        pytest.skip("no make: the `make scan` recipe did not run")
    repo = tmp_path / "scratch"
    repo.mkdir()
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("MAKE", "GIT_")) and k not in ("MFLAGS", "GNUMAKEFLAGS")
    }
    env |= {"UV_PROJECT": str(REPO), "UV_NO_SYNC": "1"}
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


def test_make_scan_fails_on_a_key_in_a_tracked_file(tmp_path: Path) -> None:
    # A folder name with a space: the recipe must pass each tracked path whole.
    result = make_scan(
        tmp_path,
        {"README.md": "Public records.\n", "conf dir/settings.py": f'aws_key = "{key()}"\n'},
    )
    assert result.returncode != 0, result.stdout + result.stderr
    assert "AWS Access Key" in result.stdout, result.stdout + result.stderr
    assert "conf dir/settings.py:1" in result.stdout, result.stdout


def test_make_scan_passes_tracked_files_with_no_key(tmp_path: Path) -> None:
    result = make_scan(
        tmp_path, {"README.md": "Public records.\n", "conf dir/settings.py": "debug = True\n"}
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "scan: 2 tracked files, no secret" in result.stdout, result.stdout


def test_make_scan_fails_outside_a_repository(tmp_path: Path) -> None:
    result = make_scan(tmp_path, {"settings.py": f'aws_key = "{key()}"\n'}, repository=False)
    assert result.returncode != 0, result.stdout + result.stderr
    assert "git ls-files failed or lists no file" in result.stderr, result.stderr
    assert "no secret" not in result.stdout, result.stdout


def test_make_scan_fails_on_a_repository_that_tracks_no_file(tmp_path: Path) -> None:
    result = make_scan(tmp_path, {"settings.py": f'aws_key = "{key()}"\n'}, track=False)
    assert result.returncode != 0, result.stdout + result.stderr
    assert "git ls-files failed or lists no file" in result.stderr, result.stderr
    assert "no secret" not in result.stdout, result.stdout


KEYED = {"README.md": "Public records.\n", "settings.py": f'aws_key = "{key()}"\n'}


def sparse(repo: Path) -> object:
    command = [GIT, "-C", str(repo), "sparse-checkout", "set", "--no-cone", "/README.md"]
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    return subprocess.run(command, check=True, capture_output=True, env=env)


def folder(repo: Path) -> None:
    (repo / "settings.py").unlink()
    (repo / "settings.py").mkdir()


MISSING: dict[str, Callable[[Path], object]] = {
    "deleted": lambda repo: (repo / "settings.py").unlink(),
    "left out by a sparse checkout": sparse,
    "replaced by a folder": folder,
}


@pytest.mark.parametrize("how", MISSING)
def test_make_scan_fails_when_a_tracked_file_is_missing(tmp_path: Path, how: str) -> None:
    result = make_scan(tmp_path, KEYED, then=MISSING[how])
    assert result.returncode != 0, result.stdout + result.stderr
    assert "missing from the working tree" in result.stderr, result.stderr
    assert "no secret" not in result.stdout, result.stdout


def test_make_scan_reads_a_tracked_file_named_like_an_option(tmp_path: Path) -> None:
    # Without `--`, a tracked file named like an option would silence the scan.
    files = {"--exclude-lines=.": "x\n", "settings.py": f'aws_key = "{key()}"\n'}
    result = make_scan(tmp_path, files)
    assert result.returncode != 0, result.stdout + result.stderr
    assert "AWS Access Key" in result.stdout, result.stdout + result.stderr
