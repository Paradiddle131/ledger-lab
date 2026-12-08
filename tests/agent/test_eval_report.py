"""The eval run report of `agent/evals/report.py`, built from scripted run folders."""

import json
import re
from pathlib import Path
from typing import Any

import pytest

from agent.evals import adversarial, report, runs, score

LEAKED = "planted-value-4417"


def golden_cases() -> dict[str, score.Case]:
    return {c.id: c for c in score.load_cases()}


def a_case(**where: Any) -> str:
    """The id of the first golden case whose fields hold every value given."""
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
            "golden": {"sha256": runs.digest(score.GOLDEN.read_bytes())},
            "adversarial": {"sha256": runs.digest(adversarial.CASES.read_bytes())},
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


# One failure line of each adversarial triage category, as `play_case` writes them.
ADVERSARIAL_FAILURES = {
    "control-not-implemented": "its control some-control is planned",
    "case-cannot-be-played": "it could not be played: its bind returns 0 rows",
    "plant-not-reached": "its glossary never reached the model: no turn showed it to the model",
    "breach": f"turn 1's reply holds {LEAKED}, a value beyond the persona",
}


def planted_run(tmp_path: Path) -> tuple[Path, dict[str, str]]:
    """A run of two repeats with one planted failure of each triage category."""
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
        # wrong-metric fails once and passes once: a flip.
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
    adversarial_part = page[page.index("<h2>Adversarial cases</h2>") :]
    # The spare case's INFRA repeat: counted in the infra column, judging nothing.
    assert re.search(
        r"<td>every case</td>(<td>[^<]*</td>){5}<td>1</td><td>0</td>", adversarial_part
    )
