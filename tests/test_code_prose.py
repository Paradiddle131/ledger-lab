"""Docstrings and comments stay short, so history and restated code cannot pile up in them."""

import ast
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
MODULE_WORDS, DEF_WORDS, COMMENT_LINES = 60, 40, 3
COMMENTED = {".sql": "--"} | dict.fromkeys((".py", ".yml", ".yaml", ".tf", ".toml", ".sh"), "#")
GIT = shutil.which("git") or "git"


def tracked() -> list[Path]:
    listed = subprocess.run(
        [GIT, "ls-files", "-z"], cwd=REPO, capture_output=True, text=True, check=True
    )
    files = [REPO / p for p in listed.stdout.split("\0") if p and (REPO / p).is_file()]
    assert files, "git ls-files lists no file, so nothing would be checked"
    return files


def test_docstrings_are_within_their_budget() -> None:
    over = []
    for path in (p for p in tracked() if p.suffix == ".py"):
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Module | ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
                words = len((ast.get_docstring(node) or "").split())
                limit = MODULE_WORDS if isinstance(node, ast.Module) else DEF_WORDS
                if words > limit:
                    name = getattr(node, "name", "module")
                    over.append(f"{path.relative_to(REPO)} {name}: {words} > {limit} words")
    assert over == [], "cut to what the code cannot say:\n" + "\n".join(over)


def test_no_comment_runs_past_its_budget() -> None:
    over = []
    for path in tracked():
        marker = "#" if path.name == "Makefile" else COMMENTED.get(path.suffix)
        if marker is None:
            continue
        run = 0
        for number, line in enumerate(path.read_text().splitlines(), 1):
            run = run + 1 if line.strip().startswith(marker) and not line.startswith("#!") else 0
            if run == COMMENT_LINES + 1:
                over.append(f"{path.relative_to(REPO)}:{number}")
    assert over == [], f"comment runs over {COMMENT_LINES} lines:\n" + "\n".join(over)


def test_a_failed_or_empty_listing_fails(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setitem(globals(), "REPO", tmp_path)
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.parent))
    with pytest.raises(subprocess.CalledProcessError):
        tracked()
    subprocess.run([GIT, "init", "-q"], cwd=tmp_path, check=True)
    with pytest.raises(AssertionError, match="lists no file"):
        tracked()
