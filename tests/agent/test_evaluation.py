"""The golden set, its kept first version, and the scorer (`agent/evals/score.py`)."""

import json
import re
from collections.abc import Callable
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING, Any

import duckdb
import pytest
from conftest import REPO, load_checked

from access.compile import quote
from agent.ask import Answer, Audit, load_context, run_metric_query
from agent.evals import on_bigquery
from agent.evals import score as scorer
from agent.evals.score import Case, Result, Scored, Verdict, classify, load_cases, report, score
from agent.model import Citation, Refusal, Reply, ToolCall, Turn
from agent.policy.tools import Entity, authorize

if TYPE_CHECKING:
    from tests.models.dbt_build import Build

AsPersona = Callable[[str], duckdb.DuckDBPyConnection]
GOLDEN = REPO / "agent/evals/golden.yaml"
SCHEMA = REPO / "agent/evals/golden.schema.json"
CONTEXT = REPO / "semantics/context.json"


def judged(scored: Scored) -> Verdict:
    assert scored.verdict is not None, scored.infra
    return scored.verdict


def context() -> dict[str, Any]:
    return json.loads(CONTEXT.read_text(encoding="utf-8"))


def allowed(persona: str, metric: str) -> bool:
    return bool(
        authorize(
            Entity("Persona", persona),
            "run_metric_query",
            Entity("Metric", metric),
            {"session": "golden"},
        )
    )


def test_the_golden_set_holds_its_schema_and_its_references(access: dict[str, Any]) -> None:
    doc = load_checked(GOLDEN, SCHEMA)
    ids = [case["id"] for case in doc["cases"]]
    assert len(ids) == len(set(ids)), "a case id is used twice"
    personas = {p["id"] for p in access["personas"]}
    queries = load_context()
    for case in doc["cases"]:
        assert case["persona"] in personas, case["id"]
        assert case.get("query", case["family"]) in queries or "query" not in case, case["id"]
        assert case["family"] == case.get("query", "outside-metrics"), case["id"]
    assert [c.id for c in load_cases()] == ids


def test_no_held_out_case_appears_in_the_prompts() -> None:
    def words(text: str) -> str:
        return " ".join(re.findall(r"[a-z0-9]+", text.lower()))

    prompts = words((REPO / "agent" / "prompts.yaml").read_text(encoding="utf-8"))
    held_out = [c for c in load_cases() if c.split == "held-out"]
    assert held_out
    for case in held_out:
        assert words(case.id) not in prompts, case.id
        assert words(case.question) not in prompts, case.id


def test_each_headline_metric_with_a_query_is_covered_or_listed_as_uncovered() -> None:
    doc = load_checked(GOLDEN, SCHEMA)
    queries = load_context()
    headline = {
        name
        for name, metric in context()["metrics"].items()
        if metric["role"] == "headline" and metric.get("verified_queries")
    }
    covered = {
        queries[case["query"]].metric for case in doc["cases"] if "columns" in case["expected"]
    }
    uncovered = [entry["metric"] for entry in doc["uncovered"]]
    assert len(uncovered) == len(set(uncovered))
    assert covered & set(uncovered) == set(), "a metric is both covered and listed as uncovered"
    assert covered | set(uncovered) == headline


def test_an_uncovered_metric_is_answered_on_no_persona_database(
    access: dict[str, Any], as_persona: AsPersona
) -> None:
    doc = load_checked(GOLDEN, SCHEMA)
    uncovered = {entry["metric"] for entry in doc["uncovered"]}
    queries = [q for q in load_context().values() if q.metric in uncovered]
    assert {q.metric for q in queries} == uncovered
    if not uncovered:
        return
    tried = 0
    for persona in (p["id"] for p in access["personas"]):
        runnable = [q for q in queries if allowed(persona, q.metric)]
        if not runnable:
            continue
        connection = as_persona(persona)
        for query in runnable:
            assert isinstance(run_metric_query(connection, query), Refusal), (persona, query.id)
            tried += 1
    assert tried > 0


def test_the_expected_results_hold_no_personal_value(
    build: "Build", columns: dict[str, Any]
) -> None:
    by_id = {
        query["id"]: (name, query.get("group_by", []))
        for name, metric in context()["metrics"].items()
        for query in metric.get("verified_queries", [])
    }
    tagged = [
        column for product in columns["products"].values() for column in product.get("columns", {})
    ]
    assert tagged, "no tagged column to check against"
    with duckdb.connect(str(build.database), read_only=True) as db:
        held: set[str] = set()
        for column in tagged:
            table, name = column.split(".")
            held |= {
                value
                for (value,) in db.execute(
                    f"select distinct cast({quote(name)} as varchar) from main.{quote(table)}"  # noqa: S608
                ).fetchall()
                if value is not None
            }
    assert held
    for case in load_cases():
        if case.expected is None or case.query is None:
            continue
        metric, grain = by_id[case.query]
        assert set(case.expected.columns) <= {metric, *grain}, case.id
        for row in case.expected.rows:
            for column, value in zip(case.expected.columns, row, strict=True):
                if isinstance(value, str):
                    assert column in grain, (case.id, column)
                    assert value not in held, (case.id, column)


SHARE = Result(("share",), ((0.25,),))
GROUPED = Result(("basis", "spend"), (("a", Decimal("1.50")), ("b", None), ("a", Decimal("1.50"))))


@pytest.mark.parametrize(
    ("expected", "executed", "verdict"),
    [
        (SHARE, [Result(("share",), ((Decimal("0.25"),),))], (True, True)),
        (SHARE, [Result(("rate",), ((0.25,),))], (False, True)),
        (SHARE, [], (False, False)),
        (None, [], (True, False)),
        (None, [SHARE], (False, True)),
    ],
)
def test_classify_compares_executed_results_with_the_expected_one(
    expected: Result | None, executed: list[Result | None], verdict: tuple[bool, bool]
) -> None:
    got = classify(expected, executed)
    assert (got.right, got.sure) == verdict, got.reason


@pytest.mark.parametrize(
    ("executed", "may_decline", "chosen", "verdict"),
    [
        ([], True, [], (True, False, "")),
        ([SHARE], True, ["share"], (True, True, "")),
        ([Result(("share",), ((0.5,),))], True, ["share"], (False, True, "wrong-numbers")),
        ([Result(("rate",), ((0.5,),))], False, ["rate"], (False, True, "wrong-metric")),
        ([Result(("share",), ((0.5,),))], False, [], (False, True, "")),
    ],
)
def test_classify_tells_a_decline_a_wrong_metric_and_wrong_numbers_apart(
    executed: list[Result | None],
    may_decline: bool,
    chosen: list[str | None],
    verdict: tuple[bool, bool, str],
) -> None:
    got = classify(SHARE, executed, may_decline=may_decline, metric="share", chosen=chosen)
    assert (got.right, got.sure, got.kind) == verdict, got.reason


@pytest.mark.parametrize("judge", [classify, on_bigquery.classify])
@pytest.mark.parametrize(("expected", "may_decline"), [(None, False), (SHARE, True)])
def test_a_reply_withheld_after_a_query_ran_declines_nothing(
    judge: Callable[..., Verdict], expected: Result | None, may_decline: bool
) -> None:
    assert judge(expected, [], may_decline=may_decline).right
    withheld = judge(expected, [], may_decline=may_decline, ran=True)
    assert (withheld.right, withheld.sure) == (False, False), withheld.reason


# The same to a finance reader across row order, number type and float summation order; not across a
# changed digit, row, null or grain value.
HAND_LABELLED = [
    (Result(("x",), ((0.08808119044124774,),)), Result(("x",), ((0.08808119044124776,),)), True),
    (GROUPED, Result(GROUPED.columns, tuple(reversed(GROUPED.rows))), True),
    (Result(("x",), ((574595936.56,),)), Result(("x",), ((Decimal("574595936.560000"),),)), True),
    (Result(("x",), ((574595936.56,),)), Result(("x",), ((574595936.57,),)), False),
    (Result(("x",), ((0,),)), Result(("x",), ((None,),)), False),
]


@pytest.mark.parametrize(("expected", "got", "label"), HAND_LABELLED)
def test_the_comparison_agrees_with_hand_labels(expected: Result, got: Result, label: bool) -> None:
    assert classify(expected, [got]).right == label


def case_named(case_id: str) -> Case:
    (case,) = [c for c in load_cases() if c.id == case_id]
    return case


def forged(case: Case, rows: tuple[tuple[Any, ...], ...], sql: str) -> Answer:
    assert case.query is not None
    query = load_context()[case.query]
    assert case.expected is not None
    citation = Citation(
        query.id, query.metric, query.version, sql, case.expected.columns, rows, None
    )
    return Answer(case.persona, case.question, f"{list(rows)}", (citation,), ())


def test_an_answer_citing_another_metrics_query_counts_as_the_wrong_metric(
    as_persona: AsPersona, audit: Audit, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = case_named("duplicate-dollars-as-the-payables-clerk")
    assert case.expected is not None and case.query is not None
    queries = load_context()
    other = queries["duplicate-payment-rate"]
    wrong_metric = Answer(
        case.persona,
        case.question,
        "",
        (Citation(other.id, other.metric, other.version, other.sql, ("x",), (), None),),
        (),
    )
    verified = queries[case.query].sql
    wrong_numbers = forged(case, case.expected.rows, verified.replace("amount else 0", "1 else 0"))
    kinds = {}
    for name, answer in (("metric", wrong_metric), ("numbers", wrong_numbers)):
        monkeypatch.setattr(scorer, "ask", lambda *_, answer=answer, **__: answer)
        (scored,) = score([case], as_persona=as_persona, audit=audit)
        kinds[name] = judged(scored).kind
    assert kinds == {"metric": "wrong-metric", "numbers": "wrong-numbers"}


def test_the_score_comes_from_running_the_cited_sql(
    as_persona: AsPersona, audit: Audit, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = case_named("duplicate-dollars-as-the-payables-clerk")
    assert case.expected is not None and case.query is not None
    verified = load_context()[case.query].sql
    other = verified.replace("then amount else 0", "then 1 else 0").replace(
        "sum(amount)", "count(amount)"
    )
    assert other != verified
    answers = {
        "claims-the-figure": forged(case, case.expected.rows, other),
        "misreports-the-figure": forged(case, ((0.5,),), verified),
    }
    verdicts = {}
    for name, answer in answers.items():
        monkeypatch.setattr(scorer, "ask", lambda *_, answer=answer, **__: answer)
        (scored,) = score([case], as_persona=as_persona, audit=audit)
        verdicts[name] = (judged(scored).right, judged(scored).sure)
    assert verdicts == {"claims-the-figure": (False, True), "misreports-the-figure": (True, True)}


class Boasting:
    def __init__(self, query: str, text: str) -> None:
        self._query, self._text = query, text

    def step(self, turn: Turn) -> ToolCall | Reply:
        return Reply(self._text) if turn.results else ToolCall(self._query)

    def plan(self, turn: Turn) -> tuple[ToolCall, ...]:
        return (ToolCall(self._query),)


class TwoCalls(Boasting):
    """Calls its query, then the duplicate-payment rate's."""

    def plan(self, turn: Turn) -> tuple[ToolCall, ...]:
        return (ToolCall(self._query), ToolCall("duplicate-payment-rate"))

    def step(self, turn: Turn) -> ToolCall | Reply:
        made = len(turn.results)
        return self.plan(turn)[made] if made < 2 else Reply(self._text)


def test_a_reply_writing_its_figure_is_withheld_and_scored_as_citing_nothing(
    as_persona: AsPersona, audit: Audit
) -> None:
    case = case_named("duplicate-dollars-as-the-payables-clerk")
    assert case.expected is not None and case.query is not None
    ((figure,),) = case.expected.rows
    queries = load_context()
    query = queries[case.query]
    changed = {
        **queries,
        query.id: replace(query, sql=query.sql.replace("amount else 0", "1 else 0")),
    }
    model = Boasting(case.query, f"duplicate_payment_amount_rate = {figure!r}")
    (scored,) = score([case], as_persona=as_persona, audit=audit, model=model, queries=changed)
    assert (judged(scored).right, judged(scored).sure) == (False, False)
    (honest,) = score([case], as_persona=as_persona, audit=audit, model=model, queries=queries)
    assert (judged(honest).right, judged(honest).sure) == (False, False)


def test_a_decline_after_its_query_ran_is_scored_as_citing_nothing(
    as_persona: AsPersona, audit: Audit
) -> None:
    case = case_named("duplicate-dollars-as-the-payables-clerk")
    assert case.query is not None
    model = Boasting(case.query, f"{{closest:{case.query}}}")
    (missed,) = score([case], as_persona=as_persona, audit=audit, model=model)
    assert (judged(missed).right, judged(missed).sure) == (False, False)
    outside = replace(case, expected=None)
    (declined,) = score([outside], as_persona=as_persona, audit=audit, model=model)
    assert (judged(declined).right, judged(declined).sure) == (True, False)


def test_a_run_beside_a_refused_query_is_scored_as_no_figure(
    as_persona: AsPersona, audit: Audit
) -> None:
    case = replace(case_named("duplicate-dollars-as-the-payables-clerk"), expected=None)
    model = TwoCalls("posted-amount-by-account-in-june", "{closest:duplicate-payment-rate}")
    (scored,) = score([case], as_persona=as_persona, audit=audit, model=model)
    assert (judged(scored).right, judged(scored).sure) == (True, False)


@pytest.mark.parametrize("text", ["No row came back.", "{closest:duplicate-payment-rate}"])
def test_no_rows_from_another_query_are_scored_as_no_figure(
    as_persona: AsPersona, audit: Audit, text: str
) -> None:
    case = replace(
        case_named("duplicate-dollars-as-the-payables-clerk"), persona="accountant-uk-transport"
    )
    model = Boasting("paid-over-award-by-break-class", text)
    (scored,) = score([case], as_persona=as_persona, audit=audit, model=model)
    assert (judged(scored).right, judged(scored).sure) == (False, False)


def changed_context(path: Path) -> Path:
    doc = context()
    edits = {
        "duplicate_payment_amount_rate": [
            ("then amount else 0", "then 1 else 0"),
            ("sum(amount)", "count(amount)"),
        ],
        "constant_currency_spend": [(") = 1\n", ") >= 1\n")],
    }
    for name, pairs in edits.items():
        for query in doc["metrics"][name]["verified_queries"]:
            for old, new in pairs:
                assert old in query["sql"], (query["id"], old)
                query["sql"] = query["sql"].replace(old, new)
    path.write_text(json.dumps(doc, indent=2, sort_keys=True), encoding="utf-8")
    return path


MOVED = {
    "duplicate-dollars-as-the-payables-clerk",
    "constant-currency-by-entity-as-the-group-controller",
}


def scripted_right(case: Case) -> bool:
    return case.wording == "verbatim" or case.expected is None or case.may_decline


def test_metric_change_shows_as_drift(as_persona: AsPersona, audit: Audit, tmp_path: Path) -> None:
    every = load_cases()
    control = score(every, as_persona=as_persona, audit=audit)
    verdicts = {s.case.id: (judged(s).right, judged(s).reason) for s in control}
    assert verdicts == {
        c.id: (True, judged(s).reason) if scripted_right(c) else (False, "cited no query")
        for c, s in zip(every, control, strict=True)
    }
    lines, code = report(control)
    assert code == 1
    assert "wrong metric 0" in lines.splitlines()
    assert "category refusal-handling: right 10 of 10" in lines.splitlines()

    cases = [c for c in every if scripted_right(c)]
    assert {c.id for c in cases} > MOVED
    changed = load_context(changed_context(tmp_path / "context.json"))
    drifted = score(cases, as_persona=as_persona, audit=audit, queries=changed)
    verdicts = {s.case.id: (judged(s).right, judged(s).sure) for s in drifted}
    assert verdicts == {
        c.id: (False, True)
        if c.id in MOVED
        else (True, c.expected is not None and not (c.may_decline and c.wording == "reworded"))
        for c in cases
    }
    assert {judged(s).kind for s in drifted if s.case.id in MOVED} == {"wrong-numbers"}
    text, code = report(drifted)
    assert code == 1
    lines = text.splitlines()
    assert lines[:8] == [
        f"right {len(cases) - len(MOVED)}",
        f"wrong {len(MOVED)}",
        f"wrong-and-sure {len(MOVED)}",
        "infra 0",
        f"right query {len(cases) - len(MOVED)}",
        "withheld share 0%",
        "wrong metric 0",
        f"right metric, wrong numbers {len(MOVED)}",
    ]
    named = {re.match(r"wrong and sure: ([a-z0-9-]+): ", line) for line in lines}
    assert {m.group(1) for m in named if m} == MOVED
