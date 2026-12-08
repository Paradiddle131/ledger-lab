"""The pytest step of a live make target's recipe, read from the Makefile."""

import re
import shlex
from itertools import takewhile
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
PYTEST_STEP = re.compile(
    r"status=0; env -u PYTEST_ADDOPTS -u PYTEST_PLUGINS (uv run pytest .*?) \|\| status=\$\$\?;"
)


def live_pytest_arguments(target: str) -> list[str]:
    lines = (REPO / "Makefile").read_text().splitlines()
    start = lines.index(f"{target}: sync")
    recipe = " ".join(
        line.strip().removesuffix("\\").strip()
        for line in takewhile(lambda line: line.startswith("\t"), lines[start + 1 :])
    )
    (command,) = PYTEST_STEP.findall(recipe)
    uv, run, *arguments = shlex.split(command)
    assert [uv, run, arguments[0]] == ["uv", "run", "pytest"], command
    return arguments[1:]
