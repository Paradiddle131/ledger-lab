"""The note an answer carries while a landed file behind it has an open alarm."""

from collections.abc import Iterable, Mapping
from datetime import date
from itertools import groupby
from operator import itemgetter
from typing import Any

OPEN = (
    "select file, week_start, field, measure, usual, amount from feed_alarms"
    " where closed_because is null"
    " order by file, week_start desc, score desc, field, measure, watched"
)
Alarm = tuple[str, date, str, str, float, float]


def file_of(source: Mapping[str, Any]) -> str:
    return source["identifier"].replace("_", "-")


def files_behind(manifest: Mapping[str, Any]) -> dict[str, frozenset[str]]:
    def above(node: str) -> frozenset[str]:
        if node in manifest["sources"]:
            return frozenset({file_of(manifest["sources"][node])})
        return frozenset().union(*map(above, manifest["parent_map"].get(node, ())))

    models = {k: n for k, n in manifest["nodes"].items() if n["resource_type"] == "model"}
    return {node["alias"]: above(key) for key, node in models.items()}


def shown(amount: float) -> str:
    return f"{amount:,.0f}" if amount >= 100 else f"{round(amount, 4):.3g}"  # noqa: PLR2004


def note(alarms: list[Alarm]) -> str:
    """Quotes no value of the file: strangers wrote them."""
    file, week, field, measure, usual, amount = alarms[0]
    earlier = len({alarm[1] for alarm in alarms}) - 1
    also = f" and {earlier} earlier" if earlier else ""
    moved = " ".join(filter(None, (field, measure)))
    return (
        f"Data alarm: the {file} file behind this answer looks unlike itself in the week of"
        f" {week:%d %B %Y}{also} ({moved}: {shown(amount)}, usually {shown(usual)})."
        " Nobody has explained it yet, so check a figure before you rely on it."
    )


def notes(manifest: Mapping[str, Any], alarms: Iterable[Alarm]) -> dict[str, tuple[str, ...]]:
    """Each table's notes, by dbt lineage."""
    by_file = {file: note(list(found)) for file, found in groupby(alarms, key=itemgetter(0))}
    return {
        table: tuple(by_file[file] for file in sorted(files) if file in by_file)
        for table, files in files_behind(manifest).items()
    }
