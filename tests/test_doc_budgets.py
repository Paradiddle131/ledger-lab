"""Each prose document stays under its word budget, so history and restated code cannot pile up."""

from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
BUDGETS = {
    "ARCHITECTURE.md": 1000,
    "README.md": 700,
    "AGENTS.md": 650,
    "REVIEW.md": 400,
    "docs/agents/autopilot.md": 450,
}


@pytest.mark.parametrize("path", BUDGETS)
def test_the_document_is_within_its_budget(path: str) -> None:
    words = len((REPO / path).read_text().split())
    assert words <= BUDGETS[path], f"{path} has {words} words, over its {BUDGETS[path]}: cut first"
