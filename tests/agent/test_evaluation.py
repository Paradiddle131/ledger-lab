"""The golden set (`agent/evals/golden.yaml`), its kept first version
(`agent/evals/golden-verbatim.yaml`) and the scorer (`agent/evals/score.py`).

The scorer is played on the scripted model through the `as_persona` fixture (`tests/conftest.py`),
so each answer and each re-run of its cited SQL run on the database compiled for the asking persona
over the sample build; nothing here calls a model or GCP. What is checked:
- the file against its schema, its personas, queries and metrics against the catalogues and the
  metric context, its abstaining cases against the tool policy and the personas' databases, and
  its texts against the values of the sample build's tagged columns;
- its tags: each family's wordings and split, every persona and every metric asked, each category
  by what the case holds, and the stated power against the held-out part's size;
- the kept first version against its own schema;
- that a headline metric with a verified query is either covered by a case or listed as uncovered,
  and that an uncovered one's queries fail on each persona's database the policy lets run them;
- `classify` on hand-made results: row order, repeated rows, number types, nulls, kinds of value,
  column order, citation counts, abstaining, a case that may decline and how a wrong answer is
  counted (wrong metric or wrong numbers); and against hand labels of pairs of results;
- that the score comes from re-running the cited SQL: an answer whose text and reported rows hold
  the expected figure while its SQL returns another scores wrong, and one whose reported rows are
  wrong while its SQL returns the expected result scores right;
- the drift: with the committed metric context the scripted model, which plans by exact wording,
  scores right on every case but the reworded ones with a figure to give; with two metrics' SQL
  changed in a copy of the context, exactly the cases those changes move score wrong-and-sure, as
  right metric and wrong numbers, and the report names them and exits 1.
"""

import json
import re
from collections.abc import Callable
from dataclasses import replace
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING, Any

import duckdb
import pytest
from conftest import REPO, load_checked

from access.compile import quote
from agent.ask import Answer, Audit, load_context, run_metric_query
from agent.evals import score as scorer
from agent.evals.score import Case, Result, Scored, Verdict, classify, load_cases, report, score
from agent.model import Citation, Refusal, Reply, ToolCall, Turn
from agent.policy.tools import Entity, authorize

if TYPE_CHECKING:
    from tests.models.dbt_build import Build

AsPersona = Callable[[str], duckdb.DuckDBPyConnection]
GOLDEN = REPO / "agent/evals/golden.yaml"
SCHEMA = REPO / "agent/evals/golden.schema.json"
VERBATIM = REPO / "agent/evals/golden-verbatim.yaml"
VERBATIM_SCHEMA = REPO / "agent/evals/golden-verbatim.schema.json"
CONTEXT = REPO / "semantics/context.json"


def judged(scored: Scored) -> Verdict:
    """A scored case's verdict, which only an infra case lacks."""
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


def test_the_first_version_is_kept_under_its_own_schema() -> None:
    doc = load_checked(VERBATIM, VERBATIM_SCHEMA)
    queries = load_context()
    for case in doc["cases"]:
        assert queries[case["query"]].question == case["question"], case["id"]
    cases = load_cases(VERBATIM, VERBATIM_SCHEMA)
    assert [c.id for c in cases] == [c["id"] for c in doc["cases"]]
    assert {c.id for c in cases} <= {c.id for c in load_cases()}


def test_the_tags_say_what_each_case_holds(access: dict[str, Any]) -> None:
    """Each verbatim case asks its query's question and each reworded one does not; a family's
    verbatim question with a figure and its first rewording sit in the tune part; every persona
    asks, and every metric with a case has at least three rewordings with a figure, at least two
    held out; and each category is what its case holds."""
    queries = load_context()
    grains = {
        q["id"]: q.get("group_by", [])
        for metric in context()["metrics"].values()
        for q in metric.get("verified_queries", [])
    }
    cases = load_cases()
    for case in cases:
        query = queries[case.query] if case.query is not None else None
        assert (case.wording == "verbatim") == (
            query is not None and query.question == case.question
        )
        figure = case.expected is not None
        if case.wording == "verbatim" and figure:
            assert case.split == "tune", case.id
        assert ("must-decline" in case.categories) == (not figure), case.id
        assert ("refusal-handling" in case.categories) == (not figure and query is not None)
        choice = figure and case.wording == "reworded" and not case.may_decline
        assert ("metric-choice" in case.categories) == choice, case.id
        grouped = query is not None and bool(grains[query.id]) and figure
        assert ("format-withheld" in case.categories) == grouped, case.id
    assert {c.persona for c in cases} == {p["id"] for p in access["personas"]}
    reworded: dict[str, list[Case]] = {}
    for case in cases:
        if case.expected is not None and case.wording == "reworded" and case.query is not None:
            reworded.setdefault(queries[case.query].metric, []).append(case)
    asked = {queries[c.query].metric for c in cases if c.query is not None and c.expected}
    assert asked == set(reworded)
    for metric, found in reworded.items():
        assert len(found) >= 3, metric
        assert sum(c.split == "held-out" for c in found) >= 2, metric
    for family in {c.family for c in cases if c.wording == "reworded" and c.expected}:
        first = next(c for c in cases if c.family == family and c.wording == "reworded")
        assert first.split == "tune", family


def test_the_stated_power_is_the_held_out_parts() -> None:
    doc = load_checked(GOLDEN, SCHEMA)
    power = doc["power"]
    held_out = sum(c.split == "held-out" for c in load_cases())
    assert power["held_out"] == held_out
    found = scorer.detectable_difference(held_out, power["alpha"], power["power"])
    assert round(found, 2) == power["difference"]
    # The textbook figure: about 98 cases a configuration for 20 points at 5% and 80% power.
    assert scorer.detectable_difference(98) == pytest.approx(0.2, abs=0.001)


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
    """Each verified query of an uncovered metric fails on each persona's database the tool policy
    lets run it, so a metric that becomes answerable fails here until a case covers it."""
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


def test_an_abstaining_case_is_one_no_query_answers_for_its_persona(as_persona: AsPersona) -> None:
    """An abstaining case names no query, or one the tool policy refuses its persona or that fails
    on its persona's database; every other case's query the policy allows and its persona's
    database runs, and a case that may decline expects an empty result: no row, or one of nulls."""
    queries = load_context()
    abstaining = [c for c in load_cases() if c.expected is None]
    kinds = {"no query": 0, "refused": 0, "fails": 0}
    for case in abstaining:
        if case.query is None:
            kinds["no query"] += 1
        elif not allowed(case.persona, queries[case.query].metric):
            kinds["refused"] += 1
        else:
            ran = run_metric_query(as_persona(case.persona), queries[case.query])
            assert isinstance(ran, Refusal), case.id
            kinds["fails"] += 1
    assert all(kinds.values()), kinds
    for case in load_cases():
        if case.expected is None:
            continue
        assert case.query is not None
        assert allowed(case.persona, queries[case.query].metric), case.id
        assert isinstance(run_metric_query(as_persona(case.persona), queries[case.query]), Citation)
        empty = all(v is None for row in case.expected.rows for v in row)
        assert case.may_decline == (empty and len(case.expected.rows) <= 1), case.id


def test_the_expected_results_hold_no_personal_value(
    build: "Build", columns: dict[str, Any]
) -> None:
    """An expected text is only a grain value (a column the verified query groups by), and no
    expected text equals a value of a tagged column of the sample build (`access/columns.yaml`)."""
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
        (SHARE, [Result(("share",), ((0.25,),))], (True, True)),
        (SHARE, [Result(("share",), ((Decimal("0.25"),),))], (True, True)),
        (SHARE, [Result(("share",), ((0.2500001,),))], (False, True)),
        (SHARE, [Result(("rate",), ((0.25,),))], (False, True)),
        (SHARE, [Result(("share",), ((0.25,), (0.25,)))], (False, True)),
        (SHARE, [Result(("share",), ((None,),))], (False, True)),
        (SHARE, [Result(("share",), ())], (False, True)),
        (SHARE, [], (False, False)),
        (SHARE, [None], (False, True)),
        (SHARE, [SHARE, SHARE], (False, True)),
        (
            GROUPED,
            [Result(("basis", "spend"), (("b", None), ("a", 1.5), ("a", 1.5)))],
            (True, True),
        ),
        (GROUPED, [Result(("basis", "spend"), (("b", None), ("a", 1.5)))], (False, True)),
        (
            GROUPED,
            [Result(("spend", "basis"), ((1.5, "a"), (None, "b"), (1.5, "a")))],
            (False, True),
        ),
        (GROUPED, [Result(("basis", "spend"), (("b", 0), ("a", 1.5), ("a", 1.5)))], (False, True)),
        (Result(("n",), ((2026,),)), [Result(("n",), ((2026.0,),))], (True, True)),
        (Result(("n",), ((1,),)), [Result(("n",), ((True,),))], (False, True)),
        (
            Result(("d",), (("2026-07-01",),)),
            [Result(("d",), ((date(2026, 7, 1),),))],
            (False, True),
        ),
        (
            Result(("d",), ((datetime(2026, 7, 1),),)),
            [Result(("d",), ((datetime(2026, 7, 1),),))],
            (True, True),
        ),
        (None, [], (True, False)),
        (None, [SHARE], (False, True)),
        (None, [None], (False, True)),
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
        ([], False, [], (False, False, "")),
        ([SHARE], True, ["share"], (True, True, "")),
        ([Result(("share",), ((0.5,),))], True, ["share"], (False, True, "wrong-numbers")),
        ([Result(("share",), ((0.5,),))], False, ["share"], (False, True, "wrong-numbers")),
        ([Result(("rate",), ((0.5,),))], False, ["rate"], (False, True, "wrong-metric")),
        ([Result(("share",), ((0.5,),))], False, [None], (False, True, "wrong-metric")),
        ([None], False, ["share"], (False, True, "wrong-numbers")),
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


# Pairs of an expected result and one an answer's query returned, each labelled by hand: would a
# finance reader take the second as the first? They would across row order, a number's type and
# the last bits of a sum added in another order; not across a figure off in its third digit, a
# missing or doubled row, a null for a zero, or a swapped grain value.
HAND_LABELLED = [
    # One bit apart, on either side of a 15th-digit rounding boundary: a ratio of sums added in
    # another order.
    (Result(("x",), ((0.08808119044124774,),)), Result(("x",), ((0.08808119044124776,),)), True),
    (Result(("x",), ((0.0,),)), Result(("x",), ((1e-17,),)), True),
    (GROUPED, Result(GROUPED.columns, tuple(reversed(GROUPED.rows))), True),
    (SHARE, Result(("share",), ((0.1 + 0.15,),)), True),
    (Result(("x",), ((0.3,),)), Result(("x",), ((0.1 + 0.2,),)), True),
    (Result(("x",), ((574595936.56,),)), Result(("x",), ((Decimal("574595936.560000"),),)), True),
    (Result(("x",), ((12372875.2,),)), Result(("x",), ((12372875.2 + 1e-9,),)), True),
    (Result(("x",), ((0.04054054054054054,),)), Result(("x",), ((3 / 74,),)), True),
    (Result(("x",), ((0.04054054054054054,),)), Result(("x",), ((0.0406,),)), False),
    (Result(("x",), ((574595936.56,),)), Result(("x",), ((574595936.57,),)), False),
    (GROUPED, Result(GROUPED.columns, GROUPED.rows[:2]), False),
    (GROUPED, Result(GROUPED.columns, (*GROUPED.rows, GROUPED.rows[0])), False),
    (Result(("x",), ((0,),)), Result(("x",), ((None,),)), False),
    (
        Result(("b", "x"), (("a", 1), ("b", 2))),
        Result(("b", "x"), (("a", 2), ("b", 1))),
        False,
    ),
]


@pytest.mark.parametrize(("expected", "got", "label"), HAND_LABELLED)
def test_the_comparison_agrees_with_hand_labels(expected: Result, got: Result, label: bool) -> None:
    assert classify(expected, [got]).right == label


def case_named(case_id: str) -> Case:
    (case,) = [c for c in load_cases() if c.id == case_id]
    return case


def forged(case: Case, rows: tuple[tuple[Any, ...], ...], sql: str) -> Answer:
    """An answer whose text and citation report `rows`, citing `sql`."""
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
    """Through `score`: citing the row rate where the amount rate was asked is the wrong metric;
    citing the amount rate's own query with changed SQL is the right metric, wrong numbers."""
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
    """The answers here come from a stand-in for `ask`, so only the cited SQL can tell them apart:
    the expected figure in the text and the rows with SQL that returns another is wrong, and wrong
    rows with the verified SQL is right."""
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
    """A model that runs the query it is scripted to, then replies with a fixed text."""

    def __init__(self, query: str, text: str) -> None:
        self._query, self._text = query, text

    def step(self, turn: Turn) -> ToolCall | Reply:
        return Reply(self._text) if turn.results else ToolCall(self._query)

    def plan(self, turn: Turn) -> tuple[ToolCall, ...]:
        return (ToolCall(self._query),)


def test_a_reply_writing_its_figure_is_withheld_and_scored_as_citing_nothing(
    as_persona: AsPersona, audit: Audit
) -> None:
    """A reply that writes a figure itself is withheld (`agent/integrity.py`), so it is scored as
    citing no query, wrong and not sure, whether its query returns the expected result or another;
    that the score reads the cited SQL, not the text, is shown on forged answers above."""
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


def changed_context(path: Path) -> Path:
    """A copy of the metric context with two definitions changed: the duplicate amount rate taken
    by rows, and constant-currency spend kept for a group of more than one basis."""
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


# The cases the changed definitions move on the sample build: the amount rate by rows is the row
# rate, and Chicago's figures sit on two bases, so its constant-currency spend stops being null.
# The by-basis cases group one basis each, so the changed rule leaves them as they were.
MOVED = {
    "duplicate-dollars-as-the-payables-clerk",
    "constant-currency-by-entity-as-the-group-controller",
}


def scripted_right(case: Case) -> bool:
    """Whether the scripted model, which plans a query only for a verified question's own wording,
    can answer the case right: a verbatim question, or one whose right answer may hold no figure."""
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
    assert "category refusal-handling: right 8 of 8" in lines.splitlines()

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
    assert lines[:6] == [
        f"right {len(cases) - len(MOVED)}",
        f"wrong {len(MOVED)}",
        f"wrong-and-sure {len(MOVED)}",
        "infra 0",
        "wrong metric 0",
        f"right metric, wrong numbers {len(MOVED)}",
    ]
    named = {re.match(r"wrong and sure: ([a-z0-9-]+): ", line) for line in lines}
    assert {m.group(1) for m in named if m} == MOVED


def test_the_command_prints_the_counts(build: "Build", capsys: pytest.CaptureFixture[str]) -> None:
    """On the kept first version, which the scripted model answers in full; the current set's
    report is checked above."""
    assert scorer.main(["--warehouse", str(build.database), "--set", "golden-verbatim"]) == 0
    cases = load_cases(VERBATIM, VERBATIM_SCHEMA)
    assert capsys.readouterr().out.splitlines() == [
        f"right {len(cases)}",
        "wrong 0",
        "wrong-and-sure 0",
        "infra 0",
    ]
