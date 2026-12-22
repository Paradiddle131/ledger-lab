"""Compare the local DuckDB build with the BigQuery build, relation by relation.

Run after `dbt build` on both targets over the same landing: `uv run python -m
tests.models.bigquery_parity <duckdb file>`. A text cell holding U+001E or U+001F can collide and
is not checked.
"""

import json
import os
import shutil
import subprocess
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

import duckdb

from ingest.bucket import lab_project
from ingest.load import location

DATASET = "intermediate"
# The profile's dataset, then each `+schema` dataset of models/dbt_project.yml.
DATASETS = (DATASET, "group_totals", "vehicle_safety")
# TIMESTAMP matches TIMESTAMP because the UK files' local times are already UTC.
SAME_FAMILY = {
    ("text", "text"),
    ("integer", "integer"),
    ("decimal", "decimal"),
    ("float", "float"),
    ("boolean", "boolean"),
    ("date", "date"),
    ("datetime", "timestamp"),
}
CAP = 1_000_000_000


@dataclass(frozen=True)
class Column:
    name: str
    type: str


def family(engine: str, type_: str) -> str:
    """Cell family of a column type; ValueError for a type not handled."""
    t = type_.upper()
    if engine == "duckdb":
        if t == "VARCHAR":
            return "text"
        if t in {"TINYINT", "SMALLINT", "INTEGER", "BIGINT", "HUGEINT"}:
            return "integer"
        if t.startswith("DECIMAL"):
            return "whole" if t.endswith(",0)") else "decimal"
        if t in {"DOUBLE", "FLOAT"}:
            return "float"
        if t == "BOOLEAN":
            return "boolean"
        if t == "DATE":
            return "date"
        if t == "TIMESTAMP":
            return "datetime"
    else:
        if t == "STRING":
            return "text"
        if t in {"INTEGER", "INT64"}:
            return "integer"
        if t in {"NUMERIC", "BIGNUMERIC"}:
            return "decimal"
        if t in {"FLOAT", "FLOAT64"}:
            return "float"
        if t in {"BOOLEAN", "BOOL"}:
            return "boolean"
        if t == "DATE":
            return "date"
        if t == "DATETIME":
            return "datetime"
        if t == "TIMESTAMP":
            return "timestamp"
    raise ValueError(f"no canonical text for {engine} type {type_}")


def duckdb_cell(column: Column) -> str:
    c = '"' + column.name.replace('"', '""') + '"'
    kind = family("duckdb", column.type)
    if kind == "decimal":
        text = f"rtrim(rtrim(cast({c} as varchar), '0'), '.')"
        return f"case when {c} = 0 then '0' else {text} end"
    if kind == "float":
        text = f"rtrim(rtrim(cast(cast(round({c}, 6) as decimal(38, 6)) as varchar), '0'), '.')"
        return f"case when {c} = 0 then '0' else {text} end"
    if kind == "datetime":
        return f"strftime({c}, '%Y-%m-%d %H:%M:%S.%f')"
    return f"cast({c} as varchar)"


def bigquery_cell(column: Column) -> str:
    c = "`" + column.name + "`"
    kind = family("bigquery", column.type)
    if kind == "float":
        return f"cast(cast(round({c}, 6) as numeric) as string)"
    if kind == "datetime":
        return f"format_datetime('%Y-%m-%d %H:%M:%E6S', {c})"
    if kind == "timestamp":
        return f"format_timestamp('%Y-%m-%d %H:%M:%E6S', {c}, 'UTC')"
    if kind == "boolean":
        return f"lower(cast({c} as string))"
    return f"cast({c} as string)"


def row_text(cells: Sequence[str], code_point: str) -> str:
    """Canonical row text: cells joined by U+001F, a null written as U+001E."""
    separator, null = code_point.format(31), code_point.format(30)
    parts = [f"coalesce({cell}, {null})" for cell in cells]
    return f"concat({f', {separator}, '.join(parts)})" if len(parts) > 1 else parts[0]


def duckdb_digest_sql(relation: str, columns: Sequence[Column]) -> str:
    row = row_text([duckdb_cell(c) for c in columns], "chr({})")
    # Names come from the build's own catalog, not from input.
    hashed = f'select md5({row}) as h from main."{relation}"'  # noqa: S608
    return f"select count(*), md5(coalesce(string_agg(h, '' order by h), '')) from ({hashed})"  # noqa: S608


def bigquery_digest_sql(dataset: str, relation: str, columns: Sequence[Column]) -> str:
    row = row_text([bigquery_cell(c) for c in columns], "code_points_to_string([{}])")
    # Names come from `bq ls` and `bq show`, not from input.
    hashed = f"select to_hex(md5({row})) as h from `{dataset}.{relation}`"  # noqa: S608
    digest = "to_hex(md5(coalesce(string_agg(h, '' order by h), '')))"
    return f"select count(*) as n, {digest} as d from ({hashed})"  # noqa: S608


def bq(project: str, where: str, *command: str) -> str:
    """One `bq` call in `where`; on failure only the exit status, as messages name the project."""
    run = subprocess.run(
        [
            shutil.which("bq") or "bq",
            f"--project_id={project}",
            f"--location={where}",
            "--headless",
            *command,
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if run.returncode != 0:
        raise RuntimeError(f"bq {command[0]} failed with status {run.returncode}")
    return run.stdout


def bigquery_relations(project: str, where: str) -> dict[str, list[str]]:
    """Relations `bq ls` lists in the build's datasets, with the datasets holding each name."""
    found: dict[str, list[str]] = {}
    for dataset in DATASETS:
        answer = bq(project, where, "--format=json", "ls", "--max_results=1000", dataset)
        for table in json.loads(answer or "[]"):
            found.setdefault(str(table["tableReference"]["tableId"]), []).append(dataset)
    return found


def bigquery_columns(project: str, where: str, dataset: str, relation: str) -> list[Column]:
    shown = json.loads(bq(project, where, "--format=json", "show", f"{dataset}.{relation}"))
    return [Column(str(f["name"]), str(f["type"])) for f in shown["schema"]["fields"]]


def bigquery_digest(
    project: str, where: str, dataset: str, relation: str, columns: Sequence[Column]
) -> tuple[int, str]:
    answer = bq(
        project,
        where,
        "--format=json",
        "--quiet",
        "query",
        "--use_legacy_sql=false",
        f"--maximum_bytes_billed={CAP}",
        bigquery_digest_sql(dataset, relation, columns),
    )
    row = json.loads(answer)[0]
    return int(row["n"]), str(row["d"])


def local_relations(db: duckdb.DuckDBPyConnection) -> dict[str, list[Column]]:
    rows = db.execute(
        "select table_name, column_name, data_type from duckdb_columns()"
        " where schema_name = 'main' and database_name = current_database()"
        " order by table_name, column_index"
    ).fetchall()
    relations: dict[str, list[Column]] = {}
    for table, name, type_ in rows:
        relations.setdefault(table, []).append(Column(name, type_))
    return relations


def type_differences(local: Sequence[Column], remote: Sequence[Column]) -> list[str]:
    return [
        f"{a.name} {a.type}~{b.type}"
        for a, b in zip(local, remote, strict=True)
        if (family("duckdb", a.type), family("bigquery", b.type)) not in SAME_FAMILY
    ]


def main(argv: Sequence[str]) -> int:
    if len(argv) != 1:
        print("usage: python -m tests.models.bigquery_parity <local duckdb file>", file=sys.stderr)
        return 2
    where = location(os.environ)
    project = lab_project(os.environ)
    differ = compared = 0
    with duckdb.connect(str(Path(argv[0])), read_only=True) as db:
        local = local_relations(db)
        remote = bigquery_relations(project, where)
        for name in sorted(set(local) ^ set(remote)):
            differ += 1
            print(f"{name}: only {'local' if name in local else 'on BigQuery'}; DIFFER")
        for name in sorted(n for n in set(local) & set(remote) if len(remote[n]) > 1):
            differ += 1
            print(f"{name}: in {', '.join(remote[name])} on BigQuery; DIFFER")
        for name in sorted(n for n in set(local) & set(remote) if len(remote[n]) == 1):
            (dataset,) = remote[name]
            columns = bigquery_columns(project, where, dataset, name)
            reasons = []
            if [c.name for c in columns] != [c.name for c in local[name]]:
                reasons.append("column names or their order")
            else:
                reasons += [f"type families of {t}" for t in type_differences(local[name], columns)]
            here = db.execute(duckdb_digest_sql(name, local[name])).fetchone()
            assert here is not None
            mine = (int(here[0]), str(here[1]))
            there = bigquery_digest(project, where, dataset, name, columns) if not reasons else None
            if there is not None and mine[0] != there[0]:
                reasons.append("row count")
            if there is not None and mine[1] != there[1]:
                reasons.append("digest")
            compared += 1
            differ += bool(reasons)
            types = sorted(
                {f"{a.type}~{b.type}" for a, b in zip(local[name], columns, strict=False)}
            )
            print(
                f"{dataset}.{name}: rows {mine[0]} local, {there[0] if there else '-'} BigQuery;"
                f" digest {mine[1]} local, {there[1] if there else '-'} BigQuery;"
                f" {'DIFFER (' + '; '.join(reasons) + ')' if reasons else 'MATCH'}"
                f" (types {', '.join(types)})"
            )
    print(f"{len(set(local) | set(remote))} relations, {compared} compared, {differ} differ")
    if not compared:
        print("no relation is on both sides, so nothing was compared", file=sys.stderr)
        return 1
    return 1 if differ else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
