"""What `make lint` reads: an untidy file under `.claude/` (an agent's worktree) is left out of
`ruff check` and `ruff format --check`, while one in the tree is reported."""

import shutil
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
RUFF = Path(sys.executable).with_name("ruff")
UNTIDY = "import os\nx=1\n"


def ruff(cwd: Path, *args: str, stdin: str | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(RUFF), *args], input=stdin, capture_output=True, text=True, check=False, cwd=cwd
    )


def test_lint_and_format_leave_an_agents_worktree_out(tmp_path: Path) -> None:
    shutil.copy(REPO / "pyproject.toml", tmp_path)
    worktree = tmp_path / ".claude" / "worktrees" / "half-edited" / "tests"
    worktree.mkdir(parents=True)
    (worktree / "test_half.py").write_text(UNTIDY)
    (tmp_path / "in_tree.py").write_text(UNTIDY)
    for command in (["check", "--no-cache", "."], ["format", "--check", "--no-cache", "."]):
        result = ruff(tmp_path, *command)
        out = result.stdout + result.stderr
        assert result.returncode == 1, out
        assert "in_tree.py" in out, out
        assert ".claude" not in out, out
