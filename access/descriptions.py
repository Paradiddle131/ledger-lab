"""dbt's descriptions on the governed copies and views personas read.

`python -m access.descriptions plan|apply|check`, by the owner's login. It runs last: applying
`access.purpose_views` or `access.thresholds` again clears the views' texts.
"""

import json
import re
import subprocess
import sys
from collections.abc import Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from access import purpose_views, thresholds
from access.row_policies import RowPolicyError, bq, copies, load, path, query, run_tool

MODELS = Path(__file__).resolve().parents[1] / "models" / "models"
DOC = re.compile(r"\{\{\s*doc\([\"'](\w+)[\"']\)\s*\}\}")
DOC_BLOCK = re.compile(r"\{% docs (\w+) %\}(.*?)\{% enddocs %\}", re.S)

Run = purpose_views.Run


class DescriptionError(ValueError):
    """A text is missing in dbt, or cannot be read back."""


@dataclass(frozen=True)
class Text:
    table: str
    columns: Mapping[str, str]


@dataclass(frozen=True)
class Described:
    """A table or view with the text it should show."""

    kind: str
    dataset: str
    name: str
    text: Text

    def sql(self, project: str) -> list[str]:
        target = f"alter {self.kind} {path(project, self.dataset, self.name)}"
        columns = ", ".join(
            f"alter column {name} set options (description = {literal(text)})"
            for name, text in self.text.columns.items()
        )
        return [
            f"{target} set options (description = {literal(self.text.table)})",
            f"{target} {columns}",
        ]


def literal(text: str) -> str:
    """A GoogleSQL string: JSON's escapes are all GoogleSQL's too."""
    return json.dumps(text, ensure_ascii=False)


def dbt_texts(models: Path = MODELS) -> dict[str, Text]:
    """Each model's texts, `doc()` blocks expanded."""
    blocks = {
        name: text for p in models.rglob("*.md") for name, text in DOC_BLOCK.findall(p.read_text())
    }

    def written(node: Mapping[str, Any]) -> str:
        return DOC.sub(lambda m: blocks[m[1]], node.get("description") or "").strip()

    return {
        model["name"]: Text(
            written(model), {c["name"]: written(c) for c in model.get("columns") or []}
        )
        for p in models.rglob("*.yml")
        for model in (yaml.safe_load(p.read_text()) or {}).get("models") or []
    }


def _text(texts: Mapping[str, Text], table: str, columns: Sequence[str] | None = None) -> Text:
    whole = texts.get(table, Text("", {}))
    kept = {c: whole.columns.get(c, "") for c in columns or whole.columns}
    blank = [c for c, text in kept.items() if not text]
    if not whole.table or blank:
        raise DescriptionError(f"dbt describes no {', '.join(blank) or 'text'} of {table}")
    return Text(whole.table, kept)


def _aggregate(view: thresholds.View, texts: Mapping[str, Text]) -> Text:
    source = _text(texts, view.source, (*view.group_by, *view.sums))
    units, least = view.units, view.minimum
    if view.count == "max":  # the source's rows each carry a count, which cannot be added up
        left_out = f"A group with no source row of {least} or more {units} is left out."
        counted = f"The most {units} on any one source row of the group, not the group's total."
    else:
        left_out = f"A group under {least} {units} is left out."
        counted = f"How many {units} the group holds, {least} or more."
    table = f"`{view.source}` summed by {', '.join(view.group_by)}. {left_out}"
    if view.one_count_over is not None:
        table += f" A series over {view.one_count_over} shows only at its most frequent headcount."
    summed = {c: f"Summed over the group. {source.columns[c]}" for c in view.sums}
    return Text(table, {**source.columns, **summed, units: counted})


def described(texts: Mapping[str, Text] | None = None) -> list[Described]:
    """Every governed copy, purpose view and aggregate view."""
    texts = dbt_texts() if texts is None else texts
    catalogue, columns = load(), load(purpose_views.COLUMNS)
    aggregates = load(purpose_views.AGGREGATES)
    purposes = purpose_views.views(catalogue, columns, load(purpose_views.PURPOSES), aggregates)
    governed = {(c.dataset, c.table) for c in copies(catalogue, columns)}
    return [
        *(Described("table", d, t, _text(texts, t)) for d, t in sorted(governed)),
        *(
            Described("view", v.dataset, v.name, _text(texts, v.source, v.columns))
            for v in purposes
        ),
        *(
            Described("view", v.dataset, v.name, _aggregate(v, texts))
            for v in thresholds.views(catalogue, aggregates)
        ),
    ]


def shown(project: str, where: str, each: Described, run: Run) -> Text:
    """What BigQuery holds; reading metadata bills nothing."""
    target = f"{project}:{each.dataset}.{each.name}"
    try:
        found = json.loads(run(bq(project, where, "--format=json", "show", target)))
        fields = found["schema"]["fields"]
        return Text(
            found.get("description", ""), {f["name"]: f.get("description", "") for f in fields}
        )
    except (json.JSONDecodeError, KeyError, TypeError) as error:
        raise DescriptionError(
            f"{each.dataset}.{each.name} cannot be read back ({type(error).__name__})"
        ) from None


def differences(project: str, where: str, wanted: Sequence[Described], run: Run) -> list[str]:
    """Each place whose text is not dbt's."""
    with ThreadPoolExecutor(8) as pool:
        held = list(pool.map(lambda each: shown(project, where, each, run), wanted))
    found: list[str] = []
    for each, text in zip(wanted, held, strict=True):
        name = f"{each.dataset}.{each.name}"
        if text.table != each.text.table:
            found.append(name)
        columns = each.text.columns
        differing = [
            c for c in {**columns, **text.columns} if text.columns.get(c) != columns.get(c)
        ]
        found += [f"{name}.{c}" for c in differing]
    return found


def main(argv: Sequence[str], env: Mapping[str, str]) -> int:
    from ingest.load import LoadError, lab

    command = argv[0] if argv else ""
    if command not in ("plan", "apply", "check"):
        print("usage: python -m access.descriptions plan|apply|check", file=sys.stderr)
        return 2
    try:
        project, where = lab(env)
        wanted = described()
        if command == "check":
            wrong = differences(project, where, wanted, run_tool)
            print("\n".join(f"descriptions: {name} differs from dbt's" for name in wrong))
            print(f"descriptions: {len(wanted)} tables and views read, {len(wrong)} texts differ")
            return 1 if wrong else 0
        statements = [sql for each in wanted for sql in each.sql(project)]
        for statement in statements:
            if command == "plan":
                print(f"{statement};")
            else:
                run_tool(query(project, where, statement))
    except (ValueError, RowPolicyError, LoadError) as error:
        print(f"descriptions: {error}", file=sys.stderr)
        return 1
    except subprocess.CalledProcessError as error:
        # bq's message names the project and the accounts: only its exit status is reported.
        print(f"descriptions: bq failed with exit status {error.returncode}", file=sys.stderr)
        return 1
    if command == "apply":
        print(f"descriptions: {len(statements)} statements applied")
    return 0


if __name__ == "__main__":
    import os

    sys.exit(main(sys.argv[1:], os.environ))
