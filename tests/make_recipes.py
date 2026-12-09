"""What a make target runs, read from `make -n` rather than the Makefile's text."""

import shlex
import shutil
import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]


def make(
    *args: str, check: bool = True, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    """`make` in the repo with `sync` taken as done, so nothing is installed."""
    tool = shutil.which("make")
    assert tool is not None
    return subprocess.run(  # noqa: S603
        [tool, "--no-print-directory", "-o", "sync", *args],
        capture_output=True,
        text=True,
        cwd=REPO,
        env=env,
        check=check,
        timeout=60,
    )


def dry_run(target: str, *overrides: str, env: dict[str, str] | None = None) -> str:
    """The shell lines `make <target>` would run, continuations joined."""
    return make("-n", target, *overrides, env=env).stdout.replace("\\\n", " ")


def live_pytest_arguments(target: str) -> list[str]:
    """The arguments of the one `uv run pytest` the target runs."""
    words = shlex.split(dry_run(target))
    starts = [i for i in range(len(words) - 2) if words[i : i + 3] == ["uv", "run", "pytest"]]
    assert len(starts) == 1, words
    arguments = []
    for word in words[starts[0] + 3 :]:
        if word in ("||", "&&", ";"):
            break
        arguments.append(word.removesuffix(";"))
    return arguments
