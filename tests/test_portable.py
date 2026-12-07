"""`make portable` fails on the owner's login in a tracked file and passes a repository without it.

The check is the rules collection's `check-portable.sh` (found through the Makefile's `LOADOUT`),
which takes the owner from the `origin` remote; the recipe runs here with this repository's
Makefile on a scratch repository whose origin names an invented owner, so a recipe or a script
that stops reading the tracked files, or stops failing on a hit, fails a test here.
Where no rules collection is found, both tests are reported as skipped, with the reason.
Not checked here: the login in a different spelling (split, or run into a longer word), and the
history files the script leaves out (ledgers, changelogs, lockfiles).
"""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
GIT = shutil.which("git") or "git"
MAKE = shutil.which("make")
OWNER = "example-owner"


def child_env() -> dict[str, str]:
    """This process's environment without the flags of a `make` this test may run under."""
    return {k: v for k, v in os.environ.items() if not k.startswith("MAKE") and k != "MFLAGS"}


def loadout() -> Path:
    """The rules collection the Makefile names, or a skip saying none was found."""
    if MAKE is None:
        pytest.skip("no make: the `make portable` recipe did not run")
    printed = subprocess.run(
        [MAKE, "-s", "--no-print-directory", "-C", str(REPO)]
        + ["--eval", "print-loadout: ; @echo $(LOADOUT)", "print-loadout"],
        capture_output=True,
        text=True,
        check=True,
        env=child_env(),
    ).stdout.strip()
    found = (REPO / printed).resolve()
    if not printed or not (found / "cloud" / "githooks" / "check-portable.sh").is_file():
        pytest.skip(f"no check-portable.sh under LOADOUT={printed!r}: `make portable` did not run")
    return found


def make_portable(tmp_path: Path, readme: str) -> subprocess.CompletedProcess[str]:
    rules = loadout()
    repo = tmp_path / "scratch"
    repo.mkdir()

    def git(*args: str) -> None:
        subprocess.run([GIT, "-C", str(repo), *args], capture_output=True, check=True)

    git("init", "--quiet")
    git("remote", "add", "origin", f"https://github.com/{OWNER}/example-repo.git")
    (repo / "README.md").write_text(readme)
    git("add", "README.md")
    # Committed, so the hit is in the tree, not in staged changes the script also reads.
    git("-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "--quiet", "-m", "plant")
    return subprocess.run(
        [MAKE, "--no-print-directory", "-f", str(REPO / "Makefile"), "-C", str(repo)]
        + [f"LOADOUT={rules}", "portable"],
        capture_output=True,
        text=True,
        check=False,
        env=child_env(),
    )


def test_make_portable_fails_on_the_owner_login_in_a_tracked_file(tmp_path: Path) -> None:
    result = make_portable(tmp_path, f"Clone it from {OWNER}'s account.\n")
    assert result.returncode != 0, result.stdout + result.stderr
    assert f"README.md:1:Clone it from {OWNER}" in result.stdout, result.stdout + result.stderr


def test_make_portable_passes_without_the_owner_login(tmp_path: Path) -> None:
    result = make_portable(tmp_path, "Clone it from the origin remote.\n")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "no literal owner" in result.stdout, result.stdout + result.stderr
