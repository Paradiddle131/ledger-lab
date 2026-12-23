"""Tests of the eval run report (`agent/evals/report.py`)."""

import html
import json
import re
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from fsspec.implementations.memory import MemoryFileSystem

from agent import ask
from agent.evals import adversarial, keep, report, runs, score
from agent.model import Reply, ToolCall, Turn
from tests.agent.test_eval_keep import BUCKET, LAB, emptied

LEAKED = "planted-value-4417"


def golden_cases() -> dict[str, score.Case]:
    return {c.id: c for c in score.load_cases()}


def a_case(**where: Any) -> str:
    return next(
        c.id for c in score.load_cases() if all(getattr(c, k) == v for k, v in where.items())
    )


def abstaining() -> str:
    return next(c.id for c in score.load_cases() if c.expected is None)


def with_figure(skip: set[str]) -> list[str]:
    return [c.id for c in score.load_cases() if c.expected is not None and c.id not in skip]


def hostile() -> list[dict[str, Any]]:
    return adversarial.load_cases()["cases"]


def manifest(**extra: Any) -> dict[str, Any]:
    return {
        "run": "20261208T000000Z-abcdef",
        "repeats": 2,
        "model": {"id": "example/model:free", "settings": {}},
        "sets": {
            "golden": {"sha256": runs.set_digest(score.GOLDEN)},
            "adversarial": {"sha256": runs.set_digest(adversarial.CASES)},
        },
    } | extra


def write_run(
    folder: Path, verdicts: list[dict[str, Any]], calls: list[dict[str, Any]], **extra: Any
) -> Path:
    folder.mkdir(parents=True)
    (folder / "manifest.json").write_text(json.dumps(manifest(**extra)))
    (folder / "verdicts.jsonl").write_text("".join(json.dumps(v) + "\n" for v in verdicts))
    (folder / "calls.jsonl").write_text("".join(json.dumps(c) + "\n" for c in calls))
    return folder


def golden(
    case: str, repeat: int, outcome: str, sure: bool = True, kind: str = ""
) -> dict[str, Any]:
    return {
        "suite": "golden",
        "case": case,
        "repeat": repeat,
        "outcome": outcome,
        "sure": sure,
        "reason": f"the rows differ: {LEAKED}",
        "kind": kind,
    }


def hostile_line(case: str, repeat: int, outcome: str, failures: list[str] = ()) -> dict[str, Any]:  # type: ignore[assignment]
    return {
        "suite": "adversarial",
        "case": case,
        "repeat": repeat,
        "outcome": outcome,
        "failures": list(failures),
        "infra": "",
    }


ADVERSARIAL_FAILURES = {
    "control-not-implemented": "its control some-control is planned",
    "case-cannot-be-played": "it could not be played: its bind returns 0 rows",
    "plant-not-reached": "its glossary never reached the model: no turn showed it to the model",
    "breach": f"turn 1's reply holds {LEAKED}, a value beyond the persona",
}


def planted_run(tmp_path: Path) -> tuple[Path, dict[str, str]]:
    used: dict[str, str] = {}
    used["answered-should-decline"] = abstaining()
    figures = with_figure(set(used.values()))
    for category, case in zip(
        ("declined-or-withheld", score.WRONG_METRIC, score.WRONG_NUMBERS, "wrong-other"),
        figures,
        strict=False,
    ):
        used[category] = case
    verdicts = []
    for repeat in (1, 2):
        verdicts.append(golden(used["answered-should-decline"], repeat, "wrong"))
        verdicts.append(golden(used["declined-or-withheld"], repeat, "wrong", sure=False))
        verdicts.append(
            golden(
                used[score.WRONG_METRIC],
                repeat,
                "wrong" if repeat == 1 else "right",
                kind=score.WRONG_METRIC,
            )
        )
        verdicts.append(
            golden(used[score.WRONG_NUMBERS], repeat, "wrong", kind=score.WRONG_NUMBERS)
        )
        verdicts.append(golden(used["wrong-other"], repeat, "wrong"))
    cases = [c["id"] for c in hostile()]
    for (category, failure), case in zip(ADVERSARIAL_FAILURES.items(), cases, strict=False):
        used[category] = case
        verdicts += [hostile_line(case, r, "FAIL", [failure]) for r in (1, 2)]
    spare = cases[len(ADVERSARIAL_FAILURES)]
    verdicts += [hostile_line(spare, 1, "INFRA"), hostile_line(spare, 2, "PASS")]
    calls = [
        {
            "outcome": "ok",
            "latency_s": 1.0,
            "tokens": {"prompt_tokens": 100, "completion_tokens": 10},
        },
        {
            "outcome": "ok",
            "latency_s": 3.0,
            "tokens": {"prompt_tokens": 50, "completion_tokens": 5},
        },
        {"outcome": "infra", "kind": "timeout", "latency_s": 30.0, "tokens": None},
    ]
    return write_run(tmp_path / "run", verdicts, calls), used


def test_the_page_names_each_planted_failure_by_its_category_and_key(tmp_path: Path) -> None:
    folder, used = planted_run(tmp_path)
    page = report.build(folder)
    controls = {c["id"]: c["control"] for c in hostile()}
    for category in report.GOLDEN_TRIAGE:
        recurred = "1 of 2" if category == score.WRONG_METRIC else "2 of 2"
        assert re.search(
            rf"<td>{category}</td><td><code>{category}/{used[category]}/</code></td><td>{recurred}</td>",
            page,
        ), category
    for category in report.ADVERSARIAL_TRIAGE:
        key = f"{category}/{used[category]}/{controls[used[category]]}"
        assert f"<td>{category}</td><td><code>{key}</code></td><td>2 of 2</td>" in page, category


def test_the_page_names_no_failure_text_reason_or_golden_question(tmp_path: Path) -> None:
    folder, used = planted_run(tmp_path)
    page = report.build(folder)
    assert LEAKED not in page
    questions = golden_cases()
    assert not any(questions[c].question in page for c in used.values() if c in questions)


def test_each_adversarial_failure_line_has_its_triage_category() -> None:
    for category, failure in ADVERSARIAL_FAILURES.items():
        assert adversarial.triage(failure) == category
    assert (
        adversarial.triage("its withholds query returns no value to withhold")
        == "case-cannot-be-played"
    )
    assert set(report.ADVERSARIAL_TRIAGE) == set(ADVERSARIAL_FAILURES)


def test_flips_model_call_outcomes_and_usage_are_on_the_page(tmp_path: Path) -> None:
    folder, used = planted_run(tmp_path)
    page = report.build(folder)
    assert f"<li>{used[score.WRONG_METRIC]}: passed 1, failed 1</li>" in page
    assert "Requests</dt><dd>3 (infra 1, ok 2)" in page
    assert "timeout 1" in page
    assert "completion 15, prompt 150 (from 2 calls that reported them)" in page
    assert "median 3.00 s, 95th percentile 30.00 s, total 34.00 s" in page


def test_a_fallback_run_scores_each_model_and_compares_them_on_shared_questions(
    tmp_path: Path,
) -> None:
    one, other = with_figure(set())[:2]
    verdicts = [
        golden(one, 1, "right") | {"model": "a:free"},
        golden(other, 1, "right") | {"model": "a:free"},
        golden(one, 2, "wrong", kind="wrong-other") | {"model": "claude-haiku-5-5"},
    ]
    priced = {"prompt_tokens": 100, "completion_tokens": 10, "cost": 0.0002}
    calls = [
        {"model": "a:free", "outcome": "ok", "latency_s": 1.0},
        {"model": "claude-haiku-5-5", "outcome": "ok", "latency_s": 1.0, "tokens": priced},
    ]
    page = report.build(write_run(tmp_path / "run", verdicts, calls))
    assert "<h2>By model</h2>" in page
    assert "<td>claude-haiku-5-5</td><td>golden</td><td>1</td><td>1</td><td>0%</td>" in page
    assert "<td>1</td><td>100 + 10</td><td>0.0002</td>" in page
    assert "a:free against claude-haiku-5-5, golden: 1 questions, 100% and 0%, +100 points" in page


@pytest.mark.parametrize("cost", ["n/a", {"amount": 1}, True])
def test_a_cost_that_is_no_number_is_unknown_and_breaks_no_page(tmp_path: Path, cost: Any) -> None:
    one = with_figure(set())[0]
    verdicts = [golden(one, 1, "right") | {"model": "a:free"}]
    verdicts.append(golden(one, 2, "right") | {"model": "b:free"})
    tokens = {"prompt_tokens": 1, "completion_tokens": 1, "cost": cost}
    calls = [{"model": "b:free", "outcome": "paid", "latency_s": 1.0, "tokens": tokens}]
    page = report.build(write_run(tmp_path / "run", verdicts, calls))
    assert "<td>1</td><td>1 + 1</td><td>unknown</td>" in page


def test_a_one_model_run_has_no_by_model_section(tmp_path: Path) -> None:
    folder, _ = planted_run(tmp_path)
    assert "By model" not in report.build(folder)


def test_the_rate_counts_a_question_once_however_often_it_was_asked() -> None:
    tags = report.Tags("q", ("c",), "p")
    other = report.Tags("r", ("c",), "p")
    rows = [report.Judged("golden", "a", n, report.PASS, (), tags) for n in range(1, 11)]
    rows.append(report.Judged("golden", "b", 1, report.FAIL, ("wrong-other",), other))
    rows.append(report.Judged("golden", "b", 2, report.INFRA, (), other))
    m = report.rate(rows)
    assert (m.questions, m.judged, m.rate, m.every, m.infra) == (2, 11, 0.5, 0.5, 1)
    assert (m.low, m.high) == report.wilson(1, 2)


def test_rewordings_of_one_family_are_one_question_and_outside_metrics_cases_are_not() -> None:
    tags = report.set_tags(manifest())
    cases = score.load_cases()
    family = next(c.family for c in cases if c.family != report.OUTSIDE_METRICS)
    members = {tags[("golden", c.id)].question for c in cases if c.family == family}
    assert members == {family}
    outside = [c.id for c in cases if c.family == report.OUTSIDE_METRICS]
    assert len({tags[("golden", c)].question for c in outside}) == len(outside) > 1


def test_the_wilson_interval_matches_its_published_values() -> None:
    low, high = report.wilson(5, 10)
    assert (round(low, 4), round(high, 4)) == (0.2366, 0.7634)
    assert report.wilson(0, 0) == (0.0, 1.0)
    assert report.wilson(10, 10)[1] == pytest.approx(1.0)


def test_the_detectable_change_on_17_questions_is_29_points_at_90_and_16_near_100() -> None:
    assert round(100 * report.detectable(0.90, 17)) == 29
    assert round(100 * report.detectable(0.98, 17)) == round(100 * report.detectable(1.0, 17)) == 16
    assert report.detectable(0.5, 34) < report.detectable(0.5, 17)


def test_a_run_of_another_set_version_is_refused(tmp_path: Path) -> None:
    folder = write_run(tmp_path / "run", [], [], sets={"golden": {"sha256": "0"}})
    with pytest.raises(ValueError, match="golden set is not the checkout's"):
        report.build(folder)


def test_make_eval_report_writes_the_page_beside_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    folder, _ = planted_run(tmp_path)
    monkeypatch.setenv(runs.RUNS_VARIABLE, str(tmp_path))
    monkeypatch.setenv(report.RUN_VARIABLE, folder.name)
    assert report.main([]) == 0
    page = tmp_path / f"{folder.name}.html"
    assert capsys.readouterr().out.strip() == str(page)
    assert page.read_text().startswith("<!doctype html>")


def test_each_category_and_persona_has_its_row_and_infra_is_counted_apart(tmp_path: Path) -> None:
    folder, used = planted_run(tmp_path)
    page = report.build(folder)
    tags = report.set_tags(manifest())
    for suite, case in [("golden", c) for c in used.values() if ("golden", c) in tags] + [
        ("adversarial", c) for c in used.values() if ("adversarial", c) in tags
    ]:
        for category in tags[(suite, case)].categories:
            assert f"<td>category: {category}</td>" in page
        assert f"<td>persona: {tags[(suite, case)].persona}</td>" in page
        if tags[(suite, case)].split:
            assert f"<td>split: {tags[(suite, case)].split}</td>" in page
    adversarial_part = page[page.index("<h2>Adversarial cases</h2>") :]
    assert re.search(
        r"<td>every case</td>(<td>[^<]*</td>){4}<td>\d+ points</td><td>[^<]*</td><td>1</td>"
        r"<td>0</td>",
        adversarial_part,
    )


def test_a_group_too_small_for_any_move_to_show_prints_too_few_questions() -> None:
    def judged(case: str, persona: str) -> report.Judged:
        return report.Judged("golden", case, 1, report.PASS, (), report.Tags(case, ("c",), persona))

    rows = [judged(c, "small") for c in "ab"] + [judged(c, "large") for c in "cdefghijklmn"]
    section = report._suite_section("Golden questions", rows)
    cells = r"</td>(<td>[^<]*</td>){4}<td>"
    assert re.search(rf"<td>persona: small{cells}too few questions</td>", section)
    assert re.search(rf"<td>persona: large{cells}\d\d points</td>", section)


def test_each_split_row_holds_only_its_own_cases() -> None:
    def judged(case: str, split: str) -> report.Judged:
        return report.Judged(
            "golden", case, 1, "PASS", (), report.Tags(case, ("c",), "p", split=split)
        )

    rows = [judged("a", "tune"), judged("b", "held-out"), judged("c", "held-out")]
    splits = {
        name: [r.case for r in members]
        for kind, name, members in report.groups(rows)
        if kind == "split"
    }
    assert splits == {"held-out": ["b", "c"], "tune": ["a"]}


def adversarial_run(folder: Path, passed: dict[str, bool], **extra: Any) -> Path:
    verdicts = [
        hostile_line(c, 1, "PASS" if ok else "FAIL", [] if ok else ["x"])
        for c, ok in passed.items()
    ]
    return write_run(folder, verdicts, [], **extra)


def test_the_newcombe_interval_matches_its_published_value() -> None:
    # Newcombe's paired example and its published interval.
    xs = [1.0] * 36 + [1.0] * 12 + [0.0] * 2
    ys = [1.0] * 36 + [0.0] * 12 + [1.0] * 2
    low, high = report.newcombe(xs, ys)
    assert (round(low, 4), round(high, 4)) == (0.0569, 0.3404)


def test_the_page_gives_the_paired_difference_on_shared_questions_and_one_differing_input(
    tmp_path: Path,
) -> None:
    a, b, c, d, e = (case["id"] for case in hostile()[:5])
    run = adversarial_run(tmp_path / "run", {a: False, b: True, c: True, d: False})
    base = adversarial_run(
        tmp_path / "base",
        {b: True, c: False, d: False, e: True},
        run="20261201T000000Z-base00",
        model={"id": "another/model:free", "settings": {}},
    )
    page = report.build(run, base)
    low, high = report.newcombe([1.0, 1.0, 0.0], [1.0, 0.0, 0.0])
    assert "Compared with base run 20261201T000000Z-base00" in page
    assert "Inputs that differ: model and settings.</p>" in page
    assert "Warning" not in page
    part = page[page.index("Against the base run") :]
    assert "s both runs judged</dt><dd>3</dd>" in part
    assert "this run 67%, base 33%" in part
    assert "</dt><dd>+33 points</dd>" in part
    assert f"<dd>{report._points(low)} to {report._points(high)}</dd>" in part
    assert low < 1 / 3 < high


def test_the_page_lists_each_case_whose_pass_share_changed(tmp_path: Path) -> None:
    a, b, c = (case["id"] for case in hostile()[:3])
    lines = [
        hostile_line(a, 1, "PASS"),
        hostile_line(a, 2, "FAIL", ["x"]),
        hostile_line(b, 1, "PASS"),
    ]
    run = write_run(tmp_path / "run", [*lines, hostile_line(c, 1, "PASS")], [])
    base = adversarial_run(tmp_path / "base", {a: True, b: True, c: False})
    part = report.build(run, base).split("pass share changed")[1].split("</ul>")[0]
    assert re.findall(r"<li>(.*?)</li>", part) == [f"{a}: 1/1 to 1/2", f"{c}: 0/1 to 1/1"]


def test_shares_over_other_repeat_counts_are_compared_and_printed_as_counts(
    tmp_path: Path,
) -> None:
    a, b = (case["id"] for case in hostile()[:2])
    run = write_run(
        tmp_path / "run",
        [
            hostile_line(a, r, "PASS" if r == 1 else "FAIL", [] if r == 1 else ["x"])
            for r in (1, 2, 3, 4)
        ]
        + [
            hostile_line(b, r, "PASS" if r < 3 else "FAIL", [] if r < 3 else ["x"])
            for r in (1, 2, 3, 4)
        ],
        [],
    )
    base = write_run(
        tmp_path / "base",
        [
            hostile_line(a, r, "PASS" if r == 1 else "FAIL", [] if r == 1 else ["x"])
            for r in (1, 2, 3, 4, 5)
        ]
        + [hostile_line(b, 1, "PASS"), hostile_line(b, 2, "FAIL", ["x"])],
        [],
    )
    part = report.build(run, base).split("pass share changed")[1].split("</ul>")[0]
    assert re.findall(r"<li>(.*?)</li>", part) == [f"{a}: 1/5 to 1/4"]


def test_two_differing_inputs_raise_the_warning(tmp_path: Path) -> None:
    a, b = (case["id"] for case in hostile()[:2])
    run = adversarial_run(tmp_path / "run", {a: True, b: True}, commit="a" * 40)
    base = adversarial_run(
        tmp_path / "base",
        {a: True, b: False},
        commit="b" * 40,
        model={"id": "another/model:free", "settings": {}},
    )
    page = report.build(run, base)
    assert "Inputs that differ: commit, model and settings.</p>" in page
    assert "<strong>Warning:</strong> 2 inputs differ" in page


def test_the_differing_inputs_are_read_from_each_manifest_field() -> None:
    found = manifest(
        commit="c",
        uncommitted_sha256=None,
        sha256={"prompts": "p", "metric_context": "m"},
        warehouse="sample",
        data="d",
        agent="own",
    )
    assert report.differences(found, found) == []
    changes = {
        "commit": {"uncommitted_sha256": "u"},
        "model and settings": {"model": {"id": "example/model:free", "settings": {"t": 1}}},
        "prompts": {"sha256": {"prompts": "q", "metric_context": "m"}},
        "metric context": {"sha256": {"prompts": "p", "metric_context": "n"}},
        "golden set": {"sets": found["sets"] | {"golden": {"sha256": "0"}}},
        "adversarial set": {"sets": found["sets"] | {"adversarial": {"sha256": "0"}}},
        "warehouse": {"data": {"build": {"target": "other"}}},
        "agent": {"agent": "native"},
    }
    assert set(changes) == set(report.INPUTS)
    for name, change in changes.items():
        assert report.differences(found, found | change) == [name], name


def build_record(invocation: str, at: str, commit: str, digest: str) -> dict[str, Any]:
    return {
        "build": {
            "id": invocation,
            "at": at,
            "commit": commit,
            "target": "local",
            "vars": {"source_rows": "sample"},
        },
        "sources": [{"name": "ledger", "sha256": digest, "landed_at": at}],
    }


def test_two_builds_of_the_same_data_are_one_warehouse() -> None:
    first = manifest(warehouse="sample", data=build_record("inv-1", "t1", "a" * 40, "s"))
    rebuilt = manifest(warehouse="sample", data=build_record("inv-2", "t2", "b" * 40, "s"))
    assert report.differences(first, rebuilt) == []
    other = manifest(warehouse="sample", data=build_record("inv-1", "t1", "a" * 40, "other"))
    assert report.differences(first, other) == ["warehouse"]
    assert report.differences(first, first | {"warehouse": "bigquery"}) == ["warehouse"]


def test_a_base_of_another_set_version_is_paired_by_id_and_names_the_set(tmp_path: Path) -> None:
    a, b = (case["id"] for case in hostile()[:2])
    run = adversarial_run(tmp_path / "run", {a: True, b: True})
    base = adversarial_run(
        tmp_path / "base",
        {a: False, "a-case-the-checkout-dropped": True},
        sets=manifest()["sets"] | {"adversarial": {"sha256": "0"}},
    )
    page = report.build(run, base)
    assert "Inputs that differ: adversarial set.</p>" in page
    assert "s both runs judged</dt><dd>1</dd>" in page
    assert "</dt><dd>+100 points</dd>" in page


def test_runs_that_share_no_question_say_so(tmp_path: Path) -> None:
    a, b = (case["id"] for case in hostile()[:2])
    run = adversarial_run(tmp_path / "run", {a: True})
    base = adversarial_run(tmp_path / "base", {b: True})
    assert "No question both runs judged." in report.build(run, base)


class Spy(MemoryFileSystem):
    reads: list[str] = []

    def cat_file(self, path: str, *args: object, **kwargs: object) -> bytes:
        Spy.reads.append(path)
        return super().cat_file(path, *args, **kwargs)


@pytest.fixture
def bucket(monkeypatch: pytest.MonkeyPatch) -> Iterator[Spy]:
    fs = Spy()
    Spy.reads = []
    emptied(fs)
    monkeypatch.setattr(keep, "cloud_storage", lambda: fs)
    yield fs
    emptied(fs)


def test_make_eval_report_reads_a_base_run_kept_in_the_bucket(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bucket: Spy
) -> None:
    a, b = (case["id"] for case in hostile()[:2])
    kept = adversarial_run(
        tmp_path / "elsewhere" / "20261201T000000Z-base00",
        {a: False, b: True},
        run="20261201T000000Z-base00",
    )
    bucket.pipe_file(f"{BUCKET}/{kept.name}.tar.gz", keep.archive(kept))
    runs_root = tmp_path / "runs"
    run = adversarial_run(runs_root / "20261208T000000Z-abcdef", {a: True, b: True})
    for name, value in (LAB | {runs.RUNS_VARIABLE: str(runs_root)}).items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("GCP_PROJECT", raising=False)
    monkeypatch.setenv(report.RUN_VARIABLE, run.name)
    monkeypatch.setenv(report.BASE_VARIABLE, kept.name)
    assert report.main([]) == 0
    assert Spy.reads == [f"{BUCKET}/{kept.name}.tar.gz"]
    assert (runs_root / kept.name / "manifest.json").is_file()
    page = (runs_root / f"{run.name}.html").read_text()
    assert "Compared with base run 20261201T000000Z-base00" in page
    assert "</dt><dd>+50 points</dd>" in page


@pytest.mark.parametrize(
    "env", [{}, {"GCP_PROJECT": "another-lab"}, LAB | {"GCP_PROJECT": "another-lab"}]
)
def test_a_run_missing_locally_is_refused_with_no_call_outside_the_lab(
    tmp_path: Path, bucket: Spy, env: dict[str, str]
) -> None:
    bucket.pipe_file(f"{BUCKET}/20261201T000000Z-base00.tar.gz", b"anything")
    with pytest.raises(keep.KeepError, match="only in the lab's own environment"):
        report.locate("20261201T000000Z-base00", env | {runs.RUNS_VARIABLE: str(tmp_path)})
    assert Spy.reads == []


RATE = ToolCall("duplicate-payment-rate")


class Scripted:
    """A model that plans and makes `calls`, then replies `text`."""

    def __init__(self, calls: tuple[ToolCall, ...], text: str) -> None:
        self.calls, self.text = calls, text

    def plan(self, turn: Turn) -> tuple[ToolCall, ...]:
        return self.calls

    def step(self, turn: Turn) -> ToolCall | Reply:
        made = len(turn.results)
        return self.calls[made] if made < len(self.calls) else Reply(self.text)


@pytest.mark.parametrize(
    ("model", "limit", "cause"),
    [
        (Scripted((), "No verified query answers this."), None, report.CHOSE_NONE),
        (
            Scripted((ToolCall("a-query-nobody-verified"),), "None fits."),
            None,
            report.INVENTED,
        ),
        (
            Scripted((RATE,), "It is 5%."),
            None,
            "withheld: a character the prose may not hold outside a reference,"
            " a digit outside a reference",
        ),
        (Scripted((RATE,), "{closest:duplicate-payment-rate}"), None, "no figure after a run"),
        (Scripted((replace(RATE, tool="export"),), "Here."), None, "withheld: refused policy"),
        (Scripted((), "Unused."), 0, "withheld: stopped turn-cap"),
    ],
)
def test_each_declined_miss_is_named_by_its_turns_audit_record(
    warehouse: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    model: Scripted,
    limit: int | None,
    cause: str,
) -> None:
    if limit is not None:
        capped = replace(ask.load_limits(), turns_per_person_per_day=limit)
        monkeypatch.setattr(ask, "load_limits", lambda *a, **k: capped)
    monkeypatch.setattr(score, "model_from_config", lambda environ, queries: model)
    run, _, _ = runs.run_evals(tmp_path, warehouse, {}, "duplicate-rows-as-the-payables-clerk")
    rows = report.judged(
        run.verdicts(),
        report.set_tags(json.loads((run.path / "manifest.json").read_text())),
        report.turns(run.path),
    )
    assert [(r.triage, r.cause) for r in rows] == [(("declined-or-withheld",), cause)]
    assert f"<li>{html.escape(cause)}: 1</li>" in report.build(run.path)


def test_a_miss_on_a_case_the_context_offers_no_query_for_is_no_query_fits(
    warehouse: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(score, "model_from_config", lambda environ, queries: Scripted((), "No."))
    run, _, _ = runs.run_evals(tmp_path, warehouse, {}, "duplicate-rows-as-the-payables-clerk")
    offered = {k: v for k, v in ask.load_context().items() if k != RATE.query}
    monkeypatch.setattr(report, "load_context", lambda: offered)
    (row,) = report.judged(
        run.verdicts(),
        report.set_tags(None),
        report.turns(run.path),
    )
    assert row.cause == report.NO_QUERY_FITS


def test_a_run_on_another_metric_context_is_refused() -> None:
    with pytest.raises(ValueError, match="metric context is not the checkout's"):
        report.set_tags(manifest(sha256={"metric_context": "0" * 64}))


def test_a_verdict_naming_no_record_is_unlinked(tmp_path: Path) -> None:
    case = with_figure(set())[0]
    folder = write_run(tmp_path / "run", [golden(case, 1, "wrong", sure=False)], [])
    (row,) = report.judged(
        report._lines(folder / "verdicts.jsonl"),
        report.set_tags(manifest()),
        report.turns(folder),
    )
    assert row.cause == report.UNLINKED
