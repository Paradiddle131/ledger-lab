"""A fresh clone of HEAD holds no secret, identifier or data, and the check catches each kind.

Planted values are built from pieces so this file's own lines never match what it plants.
"""

import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path

import fresh_clone
import pytest
from fresh_clone import check_clone

REPO = Path(__file__).resolve().parents[1]
GIT = shutil.which("git") or "git"


def git(repo: Path, *args: str) -> None:
    subprocess.run(
        [GIT, "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        capture_output=True,
        check=True,
    )


def repo_with(
    tmp_path: Path,
    name: str,
    content: str | bytes,
    *,
    force: bool = False,
    rules: Callable[[str], str] = lambda text: text,
) -> Path:
    """A repo holding this repo's .gitignore (edited by `rules`), a README, and one planted file."""
    repo = tmp_path / "planted"
    repo.mkdir()
    git(repo, "init", "--quiet")
    (repo / ".gitignore").write_text(rules((REPO / ".gitignore").read_text()))
    (repo / "README.md").write_text("A clean file.\n")
    target = repo / name
    target.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(content, bytes):
        target.write_bytes(content)
    else:
        target.write_text(content, encoding="utf-8")
    git(repo, "add", ".gitignore", "README.md")
    git(repo, "add", *(["-f"] if force else []), name)
    git(repo, "commit", "--quiet", "-m", "plant")
    return repo


def test_a_fresh_clone_of_head_is_clean() -> None:
    assert check_clone(REPO) == []


AT = "@"
PROJECT = "GCP project id"
PLANTS: dict[str, tuple[str, str | bytes, bool, str]] = {
    "data file": ("data/payments.csv", "vendor,amount\nA,1\n", True, "data file"),
    "ignored file": (".env", "DEBUG=1\n", True, "tracked although .gitignore excludes it"),
    "email": ("notes.md", "Ask person" + AT + "lab-mail.net.\n", False, "email address"),
    "project flag": ("run.sh", "bq --project_id=" + "acme-ledger-prod query\n", False, PROJECT),
    "UTF-7 email": ("notes7.txt", "Ask person+AE" + "A-lab-mail.net.\n", False, "email address"),
    "Windows-1252 text": (
        "notes.txt",
        ("Café supplier: ask person" + AT + "lab-mail.net.\n").encode("cp1252"),
        False,
        "not valid UTF-8",
    ),
    # ASCII plus NUL bytes, which is valid UTF-8 the patterns never match.
    "UTF-16-LE text, no byte-order mark": (
        "notes16.txt",
        ("project: '" + "acme-ledger-prod'\n").encode("utf-16-le"),
        False,
        "holds a NUL byte",
    ),
}


@pytest.mark.parametrize("kind", PLANTS)
def test_each_planted_kind_fails_the_check(tmp_path: Path, kind: str) -> None:
    name, content, force, expected = PLANTS[kind]
    found = check_clone(repo_with(tmp_path, name, content, force=force))
    assert any(expected in line and name in line for line in found), found


def test_a_silent_secret_scan_failure_fails_the_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    failing = tmp_path / "scan"
    failing.write_text("#!/bin/sh\nexit 2\n")
    failing.chmod(0o755)
    monkeypatch.setattr(fresh_clone, "DETECT_SECRETS", failing)
    repo = repo_with(tmp_path, "doc.md", "clean\n")
    assert check_clone(repo) == ["secret scan: failed with exit code 2 and no finding"]


@pytest.mark.parametrize(
    "content",
    [
        "Write to someone" + AT + "example.com.\n",
        'project: "${LEDGER_LAB_GCP_PROJECT}"\n',
    ],
)
def test_placeholders_pass(tmp_path: Path, content: str) -> None:
    assert check_clone(repo_with(tmp_path, "doc.md", content)) == []


def test_a_listed_seed_passes(tmp_path: Path) -> None:
    seed = "models/seeds/calendars/period_status.csv"
    assert check_clone(repo_with(tmp_path, seed, "entity_id,status\nchicago,open\n")) == []


def test_a_data_file_fails_whatever_the_ignore_rules_say(tmp_path: Path) -> None:
    def deleted(text: str) -> str:
        return text.replace("\n*.csv\n", "\n")

    assert "\n*.csv\n" not in deleted((REPO / ".gitignore").read_text())
    found = check_clone(repo_with(tmp_path, "payees.csv", "name\nA\n", rules=deleted))
    assert any("payees.csv" in line and "data file" in line for line in found), found


def test_widening_the_root_ignore_rules_fails_the_check(tmp_path: Path) -> None:
    repo = repo_with(tmp_path, "doc.md", "clean\n")
    with (repo / ".gitignore").open("a") as rules:
        rules.write("!/data/**/*.csv\n")
    git(repo, "commit", "--quiet", "-am", "widen")
    found = check_clone(repo)
    assert any(".gitignore" in line and "exception" in line for line in found), found


def test_only_committed_files_are_checked(tmp_path: Path) -> None:
    repo = repo_with(tmp_path, "doc.md", "clean\n")
    (repo / "loose.md").write_text("Ask person" + AT + "lab-mail.net.\n")
    assert check_clone(repo) == []


def test_a_working_tree_encoding_hides_nothing_committed(tmp_path: Path) -> None:
    """A tracked `.gitattributes` re-encodes the checkout; the check reads the committed blob."""
    repo = repo_with(tmp_path, "notes.txt", "Ask person" + AT + "lab-mail.net.\n")
    (repo / ".gitattributes").write_text("notes.txt working-tree-encoding=UTF-7\n")
    git(repo, "add", ".gitattributes")
    git(repo, "commit", "--quiet", "-m", "encode the checkout")
    found = check_clone(repo)
    assert any("notes.txt" in line and "email address" in line for line in found), found


def files_under(folder: Path) -> dict[str, bytes]:
    return {str(path): path.read_bytes() for path in folder.rglob("*") if path.is_file()}


def test_a_symlinked_gitignore_is_refused_and_never_written_through(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / ".gitignore").write_text("left alone\n")
    before = files_under(outside)
    repo = repo_with(tmp_path, "doc.md", "clean\n")
    (repo / "sub").mkdir()
    (repo / "sub" / ".gitignore").symlink_to(outside / ".gitignore")
    git(repo, "add", "sub/.gitignore")
    git(repo, "commit", "--quiet", "-m", "a linked rules file")
    found = check_clone(repo)
    assert "sub/.gitignore: a .gitignore that is not a regular file" in found, found
    assert files_under(outside) == before
