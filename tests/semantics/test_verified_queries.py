"""The verified queries (`semantics/verified_queries.yaml`): each query's metric, version and owner
checked against the semantic manifest, and its SQL checked against `mf query` over the sample build
and the invented contracts; planted wrong SQL must be refused.
"""

import datetime
from collections import Counter
from collections.abc import Callable
from decimal import Decimal
from pathlib import Path
from typing import Any

import duckdb
import pytest
from conftest import load_checked

from tests.models.dbt_build import Build
from tests.semantics.metric_cli import manifest, mf_query
from tests.semantics.test_metrics import PLANTED, invented_contracts, parsed_with

SEMANTICS = Path(__file__).resolve().parents[2] / "semantics"
Query = dict[str, Any]
Rows = list[dict[str, str]]


def load() -> list[Query]:
    return load_checked(
        SEMANTICS / "verified_queries.yaml", SEMANTICS / "verified_queries.schema.json"
    )["verified_queries"]


QUERIES = load()
BY_ID = {q["id"]: q for q in QUERIES}


def catalogue_problems(queries: list[Query], metrics: list[dict[str, Any]]) -> list[str]:
    """Every query whose metric the manifest lacks or holds as other than a headline, or whose
    version or owner is not the metric's `config.meta`; every headline metric with no query; every
    id listed twice."""
    metas = {m["name"]: (m.get("config") or {}).get("meta") or {} for m in metrics}
    found = [
        f"{i}: listed {n} times" for i, n in Counter(q["id"] for q in queries).items() if n > 1
    ]
    for query in queries:
        qid, name = query["id"], query["metric"]
        if name not in metas:
            found.append(f"{qid}: metric {name} is not in the semantic manifest")
            continue
        meta = metas[name]
        if meta.get("role") != "headline":
            found.append(f"{qid}: metric {name} is of role {meta.get('role')}, not headline")
        version = meta.get("version")
        if type(version) is not int or query["version"] != version:
            found.append(f"{qid}: version {query['version']}, but {name} is at version {version}")
        if query["owner"] != meta.get("owner"):
            found.append(
                f"{qid}: owner {query['owner']}, but {name} is owned by {meta.get('owner')}"
            )
    covered = {q["metric"] for q in queries}
    found += [
        f"{name}: a headline metric with no verified query"
        for name, meta in metas.items()
        if meta.get("role") == "headline" and name not in covered
    ]
    return found


def as_mf_writes(value: object) -> str:
    """A cell of the SQL's result as `mf query --csv` writes a cell it read: MetricFlow turns a
    decimal into a double and a date into a timestamp at midnight (its data table), and Python's
    CSV writer writes None as empty and anything else as `str`."""
    if value is None:
        return ""
    if isinstance(value, bool | int | float | str):
        return str(value)
    if isinstance(value, Decimal):
        return str(float(value))
    if isinstance(value, datetime.datetime):
        return str(value.replace(tzinfo=None))
    if isinstance(value, datetime.date):
        return str(datetime.datetime.combine(value, datetime.time.min))
    raise TypeError(f"a cell of type {type(value).__name__} has no form `mf` writes")


def same_figure(sql: str, mf: str) -> bool:
    """Two metric cells as written: both empty, or both figures equal as doubles, exactly."""
    if sql == "" or mf == "":
        return sql == mf
    return float(sql) == float(mf)


def result_problems(
    columns: list[str],
    sql_rows: list[tuple[Any, ...]],
    mf_rows: Rows,
    grain: list[str],
    metric: str,
) -> list[str]:
    """Every way the SQL's result differs from `mf`'s, as the module docstring lists."""
    expected = [*grain, metric]
    if Counter(columns) != Counter(expected):
        return [f"the SQL's columns are {columns}, not {expected}"]
    if mf_rows and Counter(list(mf_rows[0])) != Counter(expected):
        return [f"mf's columns are {list(mf_rows[0])}, not {expected}"]
    found: list[str] = []
    sql_written = [
        {c: as_mf_writes(v) for c, v in zip(columns, row, strict=True)} for row in sql_rows
    ]

    def by_grain(rows: Rows, side: str) -> dict[tuple[str, ...], str]:
        out: dict[tuple[str, ...], str] = {}
        for row in rows:
            key = tuple(row[g] for g in grain)
            if key in out:
                found.append(f"{side} holds two rows for {key}")
            out[key] = row[metric]
        return out

    sql, mf = by_grain(sql_written, "the SQL"), by_grain(mf_rows, "mf")
    found += [f"mf has {k}, the SQL does not" for k in sorted(mf.keys() - sql.keys())]
    found += [f"the SQL has {k}, mf does not" for k in sorted(sql.keys() - mf.keys())]
    found += [
        f"{k}: the SQL gives {sql[k]!r}, mf {mf[k]!r}"
        for k in sorted(sql.keys() & mf.keys())
        if not same_figure(sql[k], mf[k])
    ]
    return found


def run_sql(build: Build, sql: str) -> tuple[list[str], list[tuple[Any, ...]]]:
    with duckdb.connect(str(build.database), read_only=True) as db:
        cursor = db.execute(sql)
        columns = [d[0] for d in cursor.description or []]
        return columns, cursor.fetchall()


def ask_mf(build: Build, query: Query, *, filtered: bool = True) -> Rows:
    where = query.get("where") if filtered else None
    return mf_query(build, [query["metric"]], query["group_by"] or None, where)


@pytest.fixture(scope="module")
def answers(build: Build) -> dict[str, Rows]:
    """`mf query`'s answer to each verified query over the sample build, asked once."""
    return {q["id"]: ask_mf(build, q) for q in QUERIES}


# The queries that read the contract reconciliation, also run over the invented contracts.
CONTRACT_QUERIES = [q["id"] for q in QUERIES if "chicago_contract_reconciliation" in q["sql"]]


@pytest.fixture(scope="module")
def invented(build: Build, tmp_path_factory: pytest.TempPathFactory) -> Build:
    """A build holding only the invented contracts of `tests/semantics/test_metrics.py` as the
    contract reconciliation: a contract paid over its award, one held to an award other than its
    award after revisions, a negative award, which the samples lack."""
    return invented_contracts(build, tmp_path_factory.mktemp("invented"))


@pytest.fixture(scope="module")
def invented_answers(invented: Build) -> dict[str, Rows]:
    """`mf query`'s answer to each contract query over the invented contracts, asked once."""
    return {qid: ask_mf(invented, BY_ID[qid]) for qid in CONTRACT_QUERIES}


def verify(build: Build, query: Query, mf_rows: Rows, sql: str | None = None) -> list[str]:
    columns, rows = run_sql(build, query["sql"] if sql is None else sql)
    return result_problems(columns, rows, mf_rows, query["group_by"], query["metric"])


def test_the_verified_queries_name_their_metrics_as_dbt_parses_them(build: Build) -> None:
    assert catalogue_problems(QUERIES, manifest(build)["metrics"]) == []


def changed(**edits: Any) -> Callable[[list[Query]], list[Query]]:
    def edit(queries: list[Query]) -> list[Query]:
        return [q | edits if q["id"] == "spend-against-award" else q for q in queries]

    return edit


@pytest.mark.parametrize(
    ("edit", "expected"),
    [
        (
            changed(version=2),
            ["spend-against-award: version 2, but spend_against_award is at version 1"],
        ),
        (
            changed(owner="group-controller"),
            [
                "spend-against-award: owner group-controller, but spend_against_award is owned by"
                " payables-clerk"
            ],
        ),
        (
            changed(metric="fixed_award"),
            ["spend-against-award: metric fixed_award is of role input, not headline"],
        ),
        (
            lambda qs: [q for q in qs if q["metric"] != "paid_over_award"],
            ["paid_over_award: a headline metric with no verified query"],
        ),
    ],
    ids=["version", "owner", "input-metric", "headline-uncovered"],
)
def test_a_query_that_disagrees_with_the_manifest_is_refused(
    build: Build, edit: Callable[[list[Query]], list[Query]], expected: list[str]
) -> None:
    assert catalogue_problems(edit(QUERIES), manifest(build)["metrics"]) == expected


@pytest.mark.parametrize(
    ("meta", "expected"),
    [
        (
            "{owner: payables-clerk, term: spend-against-award, role: headline, version: 2}",
            "version 1, but spend_against_award is at version 2",
        ),
        (
            "{owner: group-controller, term: spend-against-award, role: headline, version: 1}",
            "owner payables-clerk, but spend_against_award is owned by group-controller",
        ),
    ],
    ids=["version", "owner"],
)
def test_a_metric_changed_in_its_yaml_refuses_the_queries_that_still_state_the_old(
    tmp_path: Path, meta: str, expected: str
) -> None:
    """The metric's meta is changed in a copy of its YAML and read back through dbt's parse; the
    verified queries, unchanged, now disagree with it."""
    assert "version: 1}" in PLANTED, "spend_against_award's meta moved: update the cases"
    metrics = parsed_with(tmp_path, meta)["metrics"]
    on_it = [q["id"] for q in QUERIES if q["metric"] == "spend_against_award"]
    assert catalogue_problems(QUERIES, metrics) == [f"{i}: {expected}" for i in on_it]


@pytest.mark.parametrize("qid", list(BY_ID))
def test_the_verified_query_equals_mf_query(
    build: Build, answers: dict[str, Rows], qid: str
) -> None:
    query = BY_ID[qid]
    mf_rows = answers[qid]
    # Not vacuous: mf answers with a figure.
    assert any(r[query["metric"]] for r in mf_rows), mf_rows
    assert verify(build, query, mf_rows) == []


@pytest.mark.parametrize("qid", CONTRACT_QUERIES)
def test_the_contract_query_equals_mf_query_over_invented_contracts(
    invented: Build, invented_answers: dict[str, Rows], qid: str
) -> None:
    query = BY_ID[qid]
    mf_rows = invented_answers[qid]
    # Not vacuous: mf answers with a figure.
    assert any(r[query["metric"]] for r in mf_rows), mf_rows
    assert verify(invented, query, mf_rows) == []


@pytest.mark.parametrize("qid", [q["id"] for q in QUERIES if "where" in q])
def test_a_stated_filter_changes_the_answer_over_the_samples(
    build: Build, answers: dict[str, Rows], qid: str
) -> None:
    assert ask_mf(build, BY_ID[qid], filtered=False) != answers[qid]


@pytest.mark.parametrize("qid", [q for q in CONTRACT_QUERIES if "where" in BY_ID[q]])
def test_a_stated_filter_changes_the_answer_over_invented_contracts(
    invented: Build, invented_answers: dict[str, Rows], qid: str
) -> None:
    assert ask_mf(invented, BY_ID[qid], filtered=False) != invented_answers[qid]


def test_row_order_is_not_compared(build: Build, answers: dict[str, Rows]) -> None:
    query = BY_ID["duplicate-payment-rate-by-month"]
    for order in ("asc", "desc"):
        sql = f"select * from ({query['sql']}) order by 1 {order} nulls first"  # noqa: S608
        assert verify(build, query, answers[query["id"]], sql) == []


def a_row_left_out(sql: str, _: Query) -> str:
    return f"select * from ({sql}) offset 1"  # noqa: S608


def a_row_twice(sql: str, _: Query) -> str:
    return f"select * from ({sql}) union all (select * from ({sql}) limit 1)"  # noqa: S608


def a_cent_off(sql: str, query: Query) -> str:
    metric = query["metric"]
    return f"select * replace ({metric} + 0.01 as {metric}) from ({sql})"  # noqa: S608


def a_grain_value_rewritten(sql: str, query: Query) -> str:
    dim = query["group_by"][0]
    return f"select * replace (cast({dim} as varchar) || '-' as {dim}) from ({sql})"  # noqa: S608


GENERIC = {
    "a-row-left-out": a_row_left_out,
    "a-row-twice": a_row_twice,
    "a-cent-off": a_cent_off,
    "a-grain-value-rewritten": a_grain_value_rewritten,
}


@pytest.mark.parametrize(
    ("qid", "plant"),
    [
        (q["id"], p)
        for q in QUERIES
        for p in GENERIC
        if q["group_by"] or p != "a-grain-value-rewritten"
    ],
)
def test_a_wrong_result_is_refused(
    build: Build, answers: dict[str, Rows], qid: str, plant: str
) -> None:
    query = BY_ID[qid]
    assert verify(build, query, answers[qid], GENERIC[plant](query["sql"], query)) != []


# Wrong SQL, as replacements in a query's text, over the samples for the queries named, each
# where the samples tell it apart: {plant: (queries, [(text, replacement), ...])}.
PLANTED_OVER_SAMPLES: dict[str, tuple[list[str], list[tuple[str, str]]]] = {
    "the-chicago-condition-left-out": (
        ["duplicate-payment-rate", "duplicate-payment-rate-by-month"],
        [("where entity_id = 'chicago'\n", "")],
    ),
    "payments-with-no-date-left-out": (
        ["duplicate-payment-rate-by-month"],
        [
            (
                "where entity_id = 'chicago'\n",
                "where entity_id = 'chicago' and payment_date is not null\n",
            )
        ],
    ),
    "the-stated-filter-left-out": (
        ["remaining-commitment-on-running-contracts"],
        [("where last_ends_on >= date '2026-10-31'\n", "")],
    ),
    "a-month-for-a-year": (
        ["spend-against-award-by-approval-year"],
        [("date_trunc('year', first_approved_on)", "date_trunc('month', first_approved_on)")],
    ),
    "a-null-made-0": (
        ["paid-over-award-by-break-class"],
        [("sum(\n", "coalesce(sum(\n"), (") as paid_over_award", "), 0) as paid_over_award")],
    ),
    "the-amount-rate-by-rows": (
        ["duplicate-payment-amount-rate"],
        [("case when is_repeat then amount else 0 end", "case when is_repeat then 1 else 0 end")],
    ),
    "unlike-bases-added": (
        ["constant-currency-spend-by-entity"],
        [("= 1\n", ">= 1\n")],
    ),
}
# Wrong SQL over the invented contracts, planted in every contract query whose text holds each
# text it replaces: {plant: [(text, replacement), ...]}.
PLANTED_OVER_INVENTED: dict[str, list[tuple[str, str]]] = {
    "the-unpaid-part-netted": [
        (
            "case when paid < award_held_to then award_held_to - paid else 0 end",
            "award_held_to - paid",
        )
    ],
    "awards-not-above-0-kept": [("case when award_held_to > 0 then\n", "case when true then\n")],
    "the-award-after-revisions-for-the-award-held-to": [("award_held_to", "award_after_revisions")],
    "the-end-date-edge-left-out": [("last_ends_on >= ", "last_ends_on > ")],
}
PLANTS = [
    (plant, qid, "samples") for plant, (qids, _) in PLANTED_OVER_SAMPLES.items() for qid in qids
] + [
    (plant, qid, "invented")
    for plant, edits in PLANTED_OVER_INVENTED.items()
    for qid in CONTRACT_QUERIES
    if all(text in BY_ID[qid]["sql"] for text, _ in edits)
]


@pytest.mark.parametrize(("plant", "qid", "over"), PLANTS)
def test_a_planted_wrong_sql_is_refused(
    build: Build,
    answers: dict[str, Rows],
    invented: Build,
    invented_answers: dict[str, Rows],
    plant: str,
    qid: str,
    over: str,
) -> None:
    query = BY_ID[qid]
    edits = PLANTED_OVER_INVENTED[plant] if over == "invented" else PLANTED_OVER_SAMPLES[plant][1]
    wrong = query["sql"]
    for text, replacement in edits:
        assert text in wrong, f"{qid}'s SQL moved: update {plant}"
        wrong = wrong.replace(text, replacement)
    if over == "invented":
        assert verify(invented, query, invented_answers[qid], wrong) != []
    else:
        assert verify(build, query, answers[qid], wrong) != []


# Group totals the samples do not hold: a basis spanning two fiscal years, and an entity whose one
# basis mixes period and whole-year figures.
SPANNING = """
    create table group_totals as select * from (values
      ('a', 'direct-vouchers', 2025, 3, 10.0),
      ('a', 'direct-vouchers', 2026, 1, 5.0),
      ('b', 'cash-outturn', 2025, 1, 7.0),
      ('b', 'cash-outturn', 2025, null, 70.0)
    ) as t(entity_id, basis, fiscal_year, fiscal_period, amount_at_constant_rates)
"""


@pytest.mark.parametrize(
    ("qid", "expected"),
    [
        ("constant-currency-spend-by-basis", {("direct-vouchers", 15.0), ("cash-outturn", None)}),
        (
            "constant-currency-spend-by-basis-and-fiscal-year",
            {
                ("direct-vouchers", 2025, 10.0),
                ("direct-vouchers", 2026, 5.0),
                ("cash-outturn", 2025, None),
            },
        ),
        ("constant-currency-spend-by-entity", {("a", 15.0), ("b", None)}),
    ],
)
def test_a_constant_currency_query_over_years_and_mixed_spans(
    qid: str, expected: set[tuple[Any, ...]]
) -> None:
    """A basis spanning two fiscal years sums over both, or splits by year where the grain has one;
    a basis or entity whose figures mix period and whole-year rows is null."""
    with duckdb.connect() as db:
        db.execute(SPANNING)
        rows = db.execute(BY_ID[qid]["sql"]).fetchall()
    assert {tuple(float(v) if isinstance(v, Decimal) else v for v in r) for r in rows} == expected
