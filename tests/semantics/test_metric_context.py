"""The metric context (`semantics/context.json`, from `python -m semantics.export`): the committed
file is the fresh export, one changed definition changes that metric's entry alone, and the export
refuses what is out of step."""

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from semantics import export
from tests.semantics.test_metric_versions import git_repo, replaced, tracked

Block = dict[str, Any]
CHANGED = "duplicate_payment_amount_rate"
PAYMENTS = "semantics/metricflow/payments.yml"
VERIFIED = "semantics/verified_queries.yaml"
# The tree a fresh export reads: the dbt project, the definitions, the export and the gate it uses,
# with the files that name the gate's BigQuery environment, so the copy shares that environment.
TREE = tracked(
    "models", "semantics", "platform/group_env.py", "pyproject.toml", "uv.lock", ".python-version"
)
RATIO = (
    "      denominator: chicago_payment_amount\n"
    "    config:\n"
    "      meta: {owner: payables-clerk, term: duplicate-payment-rate, role: headline,"
    " version: 1}\n"
)
FILTER = "{{ Dimension('payment__entity_id') }} = 'chicago'"
RATIO_CHANGED = (
    "      denominator: chicago_payment_amount\n"
    f'    filter: "{FILTER}"\n'
    "    config:\n"
    "      meta: {owner: payables-clerk, term: duplicate-payment-rate, role: headline,"
    " version: 2}\n"
)
QUERY = "    metric: duplicate_payment_amount_rate\n    version: 1\n"
QUERY_CHANGED = "    metric: duplicate_payment_amount_rate\n    version: 2\n"


@pytest.fixture(scope="module")
def fresh() -> Block:
    """A fresh export of the working tree."""
    return export.context()


def committed_text() -> str:
    return (export.REPO / export.CONTEXT).read_text()


def test_the_committed_export_is_current(fresh: Block) -> None:
    found = export.differences(committed_text(), fresh)
    assert found == [], (
        f"{export.CONTEXT} is stale ({'; '.join(found)}): "
        "run `uv run python -m semantics.export` and commit the result"
    )


def edited(fresh: Block, change: Any) -> str:
    """The fresh export's text with `change` applied to a copy of its content."""
    copy = json.loads(export.render(fresh))
    change(copy)
    return export.render(copy)


def changed_label(c: Block) -> None:
    c["metrics"]["remaining_commitment"]["label"] += " (edited)"


def added(c: Block) -> None:
    c["metrics"]["invented_metric"] = {"version": 1}


@pytest.mark.parametrize(
    ("change", "said"),
    [
        (changed_label, "metrics.remaining_commitment: differs from a fresh export"),
        (added, "metrics.invented_metric: in the committed file, not in a fresh export"),
    ],
)
def test_a_stale_entry_is_named(fresh: Block, change: Any, said: str) -> None:
    assert export.differences(edited(fresh, change), fresh) == [said]


def changed_tree(tmp_path: Path, *edits: Any) -> Path:
    files = dict(TREE)
    for edit in edits:
        edit(files)
    return git_repo(tmp_path, files)


def test_one_definition_changed_changes_that_metric_alone(fresh: Block, tmp_path: Path) -> None:
    before = fresh["metrics"][CHANGED]
    assert before["version"] == 1 and "filter" not in before
    repo = changed_tree(
        tmp_path,
        replaced(PAYMENTS, RATIO, RATIO_CHANGED),
        replaced(VERIFIED, QUERY, QUERY_CHANGED),
    )
    after = export.context(repo)
    assert export.differences(export.render(fresh), after) == [
        f"metrics.{CHANGED}: differs from a fresh export"
    ]
    entry = after["metrics"][CHANGED]
    assert entry["version"] == 2
    assert entry["filter"] == {"where_filters": [{"where_sql_template": FILTER}]}
    assert {k: v for k, v in entry.items() if k not in ("version", "filter")} == {
        k: v for k, v in before.items() if k != "version"
    }
    others = {k: v for k, v in after["metrics"].items() if k != CHANGED}
    assert others == {k: v for k, v in fresh["metrics"].items() if k != CHANGED}
    assert after["glossary"] == fresh["glossary"]
    text = export.render(after)
    assert str(tmp_path) not in text and str(export.REPO) not in text

    # The committed export in the copy is now stale: the command says so, then rewrites it.
    command = [sys.executable, "-m", "semantics.export"]
    stale = subprocess.run([*command, "--check"], cwd=repo, capture_output=True, text=True)
    assert stale.returncode == 1, stale.stdout + stale.stderr
    written = subprocess.run(command, cwd=repo, capture_output=True, text=True)
    assert written.returncode == 0, written.stdout + written.stderr
    assert (repo / export.CONTEXT).read_text() == text


def test_a_query_or_term_out_of_step_with_the_metrics_is_refused(fresh: Block) -> None:
    metrics = [
        {"name": name, "config": {"meta": {k: entry.get(k) for k in export.META}}}
        for name, entry in fresh["metrics"].items()
    ]
    glossary = export.checked(export.REPO, export.GLOSSARY)
    verified = export.checked(export.REPO, export.VERIFIED)
    export.build(metrics, glossary, verified)

    old = json.loads(json.dumps(verified))
    (query,) = [q for q in old["verified_queries"] if q["metric"] == CHANGED]
    query["version"] = 2
    with pytest.raises(export.ExportError):
        export.build(metrics, glossary, old)

    query["version"], query["metric"] = 1, "invented_metric"
    with pytest.raises(export.ExportError):
        export.build(metrics, glossary, old)

    without = {"terms": [t for t in glossary["terms"] if t["id"] != "constant-currency"]}
    with pytest.raises(export.ExportError):
        export.build(metrics, without, verified)
