"""Docstrings, comments and data descriptions stay short, so history and restated code cannot pile
up in them."""

import ast
import shutil
import subprocess
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import yaml

from access.descriptions import DOC, DOC_BLOCK

REPO = Path(__file__).resolve().parents[1]
MODULE_WORDS, DEF_WORDS, COMMENT_LINES = 60, 40, 3
TABLE_WORDS, COLUMN_WORDS = 60, 30
# What dbt and MetricFlow describe: whole things, then the parts of one.
WHOLES = ("models", "seeds", "sources", "tables", "semantic_models", "metrics")
PARTS = ("columns", "dimensions", "measures", "entities")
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


def descriptions(
    text: str, blocks: dict[str, str], where: str = ""
) -> Iterator[tuple[str, int, int]]:
    """Each description's place, its words with dbt `doc()` blocks expanded, and its limit."""

    def walk(node: dict[str, Any], where: str) -> Iterator[tuple[str, int, int]]:
        for key in (*WHOLES, *PARTS):
            for each in node.get(key) or []:
                place = f"{where} {each['name']}"
                written = DOC.sub(lambda m: blocks[m[1]], each.get("description") or "")
                limit = TABLE_WORDS if key in WHOLES else COLUMN_WORDS
                yield place, len(written.split()), limit
                yield from walk(each, place)

    yield from walk(yaml.safe_load(text) or {}, where)


def test_data_descriptions_are_within_their_budget() -> None:
    paths = [p for p in tracked() if p.is_relative_to(REPO / "models" / "models")]
    blocks = dict(
        found for p in paths if p.suffix == ".md" for found in DOC_BLOCK.findall(p.read_text())
    )
    paths += [p for p in tracked() if p.is_relative_to(REPO / "semantics" / "metricflow")]
    found = [
        each
        for p in paths
        if p.suffix == ".yml"
        for each in descriptions(p.read_text(), blocks, str(p.relative_to(REPO)))
    ]
    assert found, "no description read, so nothing would be checked"
    over = [f"{where}: {words} > {limit} words" for where, words, limit in found if words > limit]
    assert over == [], "keep only what stops a wrong query; evidence goes on the PR:\n" + "\n".join(
        over
    )


def test_a_long_text_is_over_its_limit_written_out_or_through_a_doc_block() -> None:
    long = "word " * (TABLE_WORDS + 1)
    model = f"""
      models:
        - name: planted
          description: {long}
          columns:
            - {{name: single, description: "{{{{ doc('long') }}}}"}}
            - {{name: double, description: '{{{{ doc("long") }}}}'}}
            - {{name: short, description: Two words}}
    """
    found = {
        place.split()[-1]: (n, limit) for place, n, limit in descriptions(model, {"long": long})
    }
    assert found == {
        "planted": (TABLE_WORDS + 1, TABLE_WORDS),
        "single": (TABLE_WORDS + 1, COLUMN_WORDS),
        "double": (TABLE_WORDS + 1, COLUMN_WORDS),
        "short": (2, COLUMN_WORDS),
    }


def test_a_failed_or_empty_listing_fails(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setitem(globals(), "REPO", tmp_path)
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.parent))
    with pytest.raises(subprocess.CalledProcessError):
        tracked()
    subprocess.run([GIT, "init", "-q"], cwd=tmp_path, check=True)
    with pytest.raises(AssertionError, match="lists no file"):
        tracked()
