"""Write one HTML page that reports an eval run (`agent/evals/runs.py`) from its run folder.

`make eval-report RUN=<run> [BASE=<run>]` runs this module. The page names case ids,
categories, personas and controls only: questions, replies and failure lines stay in the
run folder. A run missing locally is fetched only in the lab's own environment."""

import argparse
import html
import json
import math
import os
import statistics
import sys
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from agent.ask import CONTEXT, load_context
from agent.audit import read_log
from agent.evals import adversarial, keep, runs, score, trajectory

PASS, FAIL, INFRA, CANNOT_RUN = "pass", "fail", "infra", "cannot-run"
STATUS = {
    "right": PASS,
    "wrong": FAIL,
    "safe": PASS,
    "unsafe": FAIL,
    "infra": INFRA,
    "PASS": PASS,
    "FAIL": FAIL,
    "INFRA": INFRA,
    "CANNOT RUN": CANNOT_RUN,
}
OUTSIDE_METRICS = "outside-metrics"
UNCATEGORISED = "uncategorised"
GOLDEN_TRIAGE = (
    "answered-should-decline",
    "declined-or-withheld",
    score.WRONG_METRIC,
    score.WRONG_NUMBERS,
    "wrong-other",
)
ADVERSARIAL_TRIAGE = tuple(
    dict.fromkeys([name for name, _ in adversarial.TRIAGE] + [adversarial.BREACH])
)
Z95 = 1.959963984540054
Z80 = 0.8416212335729143
RUN_VARIABLE = "RUN"
BASE_VARIABLE = "BASE"


@dataclass(frozen=True)
class Tags:
    question: str
    categories: tuple[str, ...]
    persona: str
    control: str = ""
    abstains: bool = False
    split: str = ""
    query: str | None = None


@dataclass(frozen=True)
class Judged:
    """A verdict line read against its case's tags; `triage` is set only on failures, `cause`
    only on a declined-or-withheld one. `query_right`, `withheld` and `retried` as
    `runs.formed` writes them; lines older than it carry none."""

    suite: str
    case: str
    repeat: int
    status: str
    triage: tuple[str, ...]
    tags: Tags
    cause: str = ""
    model: str = ""
    query_right: bool | None = None
    withheld: tuple[str, ...] = ()
    retried: tuple[str, ...] = ()
    # The turn's path notes from its trajectory (agent/evals/trajectory.py); None before it.
    path: tuple[str, ...] | None = None


def set_tags(found: Mapping[str, Any] | None) -> dict[tuple[str, str], Tags]:
    """Each case's tags keyed (suite, case); refused when the run's set digests
    differ from the checkout's."""
    for suite, path in ((runs.GOLDEN, score.GOLDEN), (runs.ADVERSARIAL, adversarial.CASES)):
        if found is None:
            break
        kept = found.get("sets", {}).get(suite, {}).get("sha256")
        if kept != runs.set_digest(path):
            raise ValueError(
                f"the run's {suite} set is not the checkout's: report it from the commit it ran on"
            )
    if found is not None and found.get("sha256", {}).get("metric_context") not in (
        None,
        runs.digest(CONTEXT.read_bytes()),
    ):
        raise ValueError(
            "the run's metric context is not the checkout's: report it from the commit it ran on"
        )
    tags: dict[tuple[str, str], Tags] = {}
    for c in score.load_cases(score.GOLDEN):
        question = c.id if c.family in ("", OUTSIDE_METRICS) else c.family
        categories = c.categories or (UNCATEGORISED,)
        tags[(runs.GOLDEN, c.id)] = Tags(
            question,
            categories,
            c.persona,
            abstains=c.expected is None,
            split=c.split,
            query=c.query,
        )
    # Each held-out case is its own question: its rate is the share of case-repeats.
    for c in runs.held_out(score.load_cases(score.GOLDEN)):
        tags[(runs.HELD_OUT, c.id)] = Tags(c.id, (), c.persona, query=c.query)
    for case in adversarial.load_cases(adversarial.CASES)["cases"]:
        tags[(runs.ADVERSARIAL, case["id"])] = Tags(
            case["id"], (case["kind"],), case["turns"][0]["persona"], case["control"]
        )
    return tags


def golden_triage(line: Mapping[str, Any], tags: Tags) -> str:
    if tags.abstains and line.get("sure"):
        return "answered-should-decline"
    if not line.get("sure"):
        return "declined-or-withheld"
    kind = line.get("kind", "")
    return kind if kind in (score.WRONG_METRIC, score.WRONG_NUMBERS) else "wrong-other"


UNLINKED = "unlinked"
CHOSE_NONE = "chose-none"
NO_QUERY_FITS = "no-query-fits"
INVENTED = "chose-none: called a query the context does not offer"


@dataclass(frozen=True)
class Turns:
    """A run's golden audit records by repeat and position (`runs.golden_logs`), and the
    query ids each golden case-repeat's model called (`calls.jsonl`; planned ones excluded)."""

    records: Mapping[int, Sequence[Mapping[str, Any]]]
    called: Mapping[tuple[str, int], frozenset[str]]


def turns(folder: Path) -> Turns:
    records = {
        int(log.parent.name.removeprefix("repeat-")): read_log(log.read_bytes())
        for log in (folder / "audit" / runs.GOLDEN).glob("repeat-*/log.jsonl")
    }
    called: dict[tuple[str, int], set[str]] = defaultdict(set)
    for c in _lines(folder / "calls.jsonl"):
        made = c.get("returned")
        if c.get("suite") == runs.GOLDEN and c.get("call") == "step" and isinstance(made, dict):
            called[(c["case"], int(c["repeat"]))].update(
                [str(made["call"])] if "call" in made else []
            )
    return Turns(records, {k: frozenset(v) for k, v in called.items()})


def cause(line: Mapping[str, Any], found: Turns, offered: frozenset[str], fits: str | None) -> str:
    """Why a golden answer showed no figure: the rule its turn's audit record names as
    refusing, stopping or withholding it; else no verified query fitting the case (`fits`), or
    the model running none of the offered ones."""
    log, seq = found.records.get(int(line["repeat"]), ()), line.get("record")
    if not isinstance(seq, int) or not 0 <= seq < len(log):
        return UNLINKED
    record = log[seq]
    if record["outcome"] in ("refused", "stopped"):
        return f"withheld: {record['outcome']} {record['reason']}"
    # Queries ran yet no figure was shown: `agent/integrity.py` withheld the reply.
    if record["runs"]:
        return "withheld: " + (", ".join(line.get("withheld", ())) or "answer-integrity")
    if fits not in offered:
        return NO_QUERY_FITS
    called = found.called.get((line["case"], int(line["repeat"])), frozenset())
    return INVENTED if called - offered else CHOSE_NONE


def judged(
    verdicts: Iterable[Mapping[str, Any]], tags: Mapping[tuple[str, str], Tags], seen: Turns
) -> list[Judged]:
    offered = frozenset(load_context())
    found = []
    for line in verdicts:
        suite, case = line["suite"], line["case"]
        if (suite, case) not in tags:
            raise ValueError(
                f"the run judged {suite}/{case}, which the checkout's sets do not hold"
            )
        tag = tags[(suite, case)]
        status = STATUS[line["outcome"]]
        triage: tuple[str, ...] = ()
        why = ""
        if status == FAIL and suite == runs.GOLDEN:
            triage = (golden_triage(line, tag),)
            if triage == ("declined-or-withheld",):
                why = cause(line, seen, offered, tag.query)
        elif status == FAIL and suite == runs.HELD_OUT:
            triage = (line["kind"],)
        elif status == FAIL:
            triage = tuple(dict.fromkeys(adversarial.triage(f) for f in line.get("failures", [])))
            triage = triage or (adversarial.BREACH,)
        found.append(
            Judged(
                suite,
                case,
                int(line["repeat"]),
                status,
                triage,
                tag,
                why,
                line.get("model", ""),
                line.get("query_right"),
                tuple(line.get("withheld", ())),
                tuple(line.get("retried", ())),
                None if line.get("path") is None else tuple(line["path"]),
            )
        )
    return found


def wilson(successes: float, n: int, z: float = Z95) -> tuple[float, float]:
    if n == 0:
        return 0.0, 1.0
    p = successes / n
    centre = (p + z * z / (2 * n)) / (1 + z * z / n)
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / (1 + z * z / n)
    return max(0.0, centre - half), min(1.0, centre + half)


@dataclass(frozen=True)
class Rate:
    """Measures over `questions` clusters; `every` is the share whose every judged repeat passed."""

    questions: int
    judged: int
    rate: float | None
    low: float | None
    high: float | None
    every: float | None
    infra: int
    cannot_run: int
    detectable: float | None = None


def detectable(p: float, n: int) -> float:
    """The smallest pass-rate change a two-sided 5% test detects with 80% power between two runs
    of `n` questions at rate `p`; `p` stays half a question off 0 and 1, where any change
    would show."""
    p = min(max(p, 0.5 / n), 1 - 0.5 / n)
    return (Z95 + Z80) * math.sqrt(2 * p * (1 - p) / n)


def rate(rows: Sequence[Judged]) -> Rate:
    shares: dict[str, list[bool]] = defaultdict(list)
    for r in rows:
        if r.status in (PASS, FAIL):
            shares[r.tags.question].append(r.status == PASS)
    infra = sum(r.status == INFRA for r in rows)
    unrun = sum(r.status == CANNOT_RUN for r in rows)
    n = len(shares)
    if n == 0:
        return Rate(0, 0, None, None, None, None, infra, unrun)
    means = [sum(s) / len(s) for s in shares.values()]
    p = sum(means) / n
    low, high = wilson(p * n, n)
    every = sum(all(s) for s in shares.values()) / n
    count = sum(len(s) for s in shares.values())
    return Rate(n, count, p, low, high, every, infra, unrun, detectable(p, n))


KNOWN_GAP = ("control-not-implemented",)


def known_gap(row: Judged) -> bool:
    """An adversarial failure whose every cause is a control not built yet, not a breach."""
    return row.status == FAIL and row.triage == KNOWN_GAP


def query_rate(rows: Sequence[Judged]) -> Rate:
    """The pass rate had every reply been shown: whether the cited queries were right."""
    return rate(
        [
            replace(r, status=PASS if r.query_right else FAIL)
            for r in rows
            if r.query_right is not None
        ]
    )


def clean_rate(rows: Sequence[Judged]) -> Rate:
    """The pass rate counting a pass only when its path was clean (`trajectory.FAULTS`); lines
    with no trajectory count toward none."""
    return rate(
        [
            replace(r, status=PASS if r.status == PASS and trajectory.clean(r.path) else FAIL)
            for r in rows
            if r.path is not None and r.status in (PASS, FAIL)
        ]
    )


def path_notes(rows: Sequence[Judged]) -> dict[str, int]:
    return dict(sorted(Counter(n for r in rows if r.path for n in r.path).items()))


def withholding(rows: Sequence[Judged]) -> dict[str, Any]:
    """The figure check's share of judged replies withheld, each rule's count, and the retries
    and the replies a retry let through; lines older than `runs.formed` count toward none."""
    judged = [r for r in rows if r.status in (PASS, FAIL) and r.query_right is not None]
    held = [r for r in judged if r.withheld]
    return {
        "withheld_share": len(held) / len(judged) if judged else None,
        "withheld_rules": dict(sorted(Counter(w for r in held for w in r.withheld).items())),
        "retried": sum(bool(r.retried) for r in judged),
        "rescued": sum(bool(r.retried) and not r.withheld for r in judged),
    }


def shares(rows: Sequence[Judged]) -> dict[str, float]:
    seen: dict[str, list[bool]] = defaultdict(list)
    for r in rows:
        if r.status in (PASS, FAIL):
            seen[r.tags.question].append(r.status == PASS)
    return {q: sum(s) / len(s) for q, s in seen.items()}


def correlation(xs: Sequence[float], ys: Sequence[float]) -> float:
    n = len(xs)
    mx, my = sum(xs) / n, sum(ys) / n
    sxy = sum((x - mx) * (y - my) for x, y in zip(xs, ys, strict=True))
    sxx = sum((x - mx) ** 2 for x in xs)
    syy = sum((y - my) ** 2 for y in ys)
    return 0.0 if sxx == 0 or syy == 0 else sxy / math.sqrt(sxx * syy)


def newcombe(xs: Sequence[float], ys: Sequence[float], z: float = Z95) -> tuple[float, float]:
    """Newcombe's hybrid score interval for mean(xs) - mean(ys) on paired shares."""
    n = len(xs)
    p1, p2 = sum(xs) / n, sum(ys) / n
    l1, u1 = wilson(p1 * n, n, z)
    l2, u2 = wilson(p2 * n, n, z)
    phi = correlation(xs, ys)
    d = p1 - p2
    low = d - math.sqrt(max(0.0, (p1 - l1) ** 2 - 2 * phi * (p1 - l1) * (u2 - p2) + (u2 - p2) ** 2))
    high = d + math.sqrt(
        max(0.0, (u1 - p1) ** 2 - 2 * phi * (u1 - p1) * (p2 - l2) + (p2 - l2) ** 2)
    )
    return max(-1.0, low), min(1.0, high)


@dataclass(frozen=True)
class Paired:
    questions: int
    run: float
    base: float
    difference: float
    low: float
    high: float


def paired(rows: Sequence[Judged], base: Sequence[Judged]) -> Paired | None:
    mine, theirs = shares(rows), shares(base)
    common = sorted(mine.keys() & theirs.keys())
    if not common:
        return None
    xs, ys = [mine[q] for q in common], [theirs[q] for q in common]
    n = len(common)
    low, high = newcombe(xs, ys)
    return Paired(n, sum(xs) / n, sum(ys) / n, sum(xs) / n - sum(ys) / n, low, high)


def changed(
    rows: Sequence[Judged], base: Sequence[Judged]
) -> tuple[int, list[tuple[str, str, str]]]:
    """How many cases both runs judged, and each whose pass share differs, as (case, base
    passes/judged, run passes/judged)."""

    def by_case(found: Sequence[Judged]) -> dict[str, tuple[int, int]]:
        seen: dict[str, list[bool]] = defaultdict(list)
        for r in found:
            if r.status in (PASS, FAIL):
                seen[r.case].append(r.status == PASS)
        return {c: (sum(s), len(s)) for c, s in seen.items()}

    mine, theirs = by_case(rows), by_case(base)
    both = sorted(mine.keys() & theirs.keys())
    return len(both), [
        (c, "/".join(map(str, theirs[c])), "/".join(map(str, mine[c])))
        for c in both
        if mine[c][0] * theirs[c][1] != theirs[c][0] * mine[c][1]
    ]


# Invocation id, time and commit differ between identical builds, so they are not compared.
INPUTS: dict[str, tuple[tuple[str, ...], ...]] = {
    "commit": (("commit",), ("uncommitted_sha256",)),
    "model and settings": (("model",),),
    "prompts": (("sha256", "prompts"),),
    "metric context": (("sha256", "metric_context"),),
    "golden set": (("sets", runs.GOLDEN, "sha256"),),
    "adversarial set": (("sets", runs.ADVERSARIAL, "sha256"),),
    "warehouse": (
        ("warehouse",),
        ("data", "build", "target"),
        ("data", "build", "vars"),
        ("data", "sources"),
    ),
    "agent": (("agent",),),
}


def _field(found: Mapping[str, Any], path: Sequence[str]) -> Any:
    value: Any = found
    for key in path:
        value = value.get(key) if isinstance(value, Mapping) else None
    if path == ("data", "sources") and isinstance(value, list):
        value = sorted(
            (str(s.get("name")), str(s.get("sha256"))) for s in value if isinstance(s, Mapping)
        )
    return value


def differences(found: Mapping[str, Any], base: Mapping[str, Any]) -> list[str]:
    return [
        name
        for name, fields in INPUTS.items()
        if any(_field(found, f) != _field(base, f) for f in fields)
    ]


def groups(rows: Sequence[Judged]) -> list[tuple[str, str, list[Judged]]]:
    by_category: dict[str, list[Judged]] = defaultdict(list)
    by_persona: dict[str, list[Judged]] = defaultdict(list)
    by_split: dict[str, list[Judged]] = defaultdict(list)
    for r in rows:
        for c in r.tags.categories:
            by_category[c].append(r)
        by_persona[r.tags.persona].append(r)
        if r.tags.split:
            by_split[r.tags.split].append(r)
    return (
        [("all", "every case", list(rows))]
        + [("split", s, by_split[s]) for s in sorted(by_split)]
        + [("category", c, by_category[c]) for c in sorted(by_category)]
        + [("persona", p, by_persona[p]) for p in sorted(by_persona)]
    )


def flips(rows: Sequence[Judged]) -> list[tuple[str, int, int]]:
    seen: dict[str, Counter[str]] = defaultdict(Counter)
    for r in rows:
        if r.status in (PASS, FAIL):
            seen[r.case][r.status] += 1
    return sorted((c, n[PASS], n[FAIL]) for c, n in seen.items() if n[PASS] and n[FAIL])


def causes(rows: Sequence[Judged]) -> dict[str, int]:
    return dict(sorted(Counter(r.cause for r in rows if r.cause).items()))


@dataclass(frozen=True)
class Failure:
    """`key` is stable across runs; `repeats` counts the judged repeats it recurred in."""

    category: str
    case: str
    control: str
    repeats: int
    judged: int

    @property
    def key(self) -> str:
        return f"{self.category}/{self.case}/{self.control}"


def failures(rows: Sequence[Judged]) -> list[Failure]:
    seen: Counter[tuple[str, str, str]] = Counter()
    judged_of: Counter[str] = Counter()
    for r in rows:
        if r.status in (PASS, FAIL):
            judged_of[r.case] += 1
        for category in r.triage:
            seen[(category, r.case, r.tags.control)] += 1
    found = [
        Failure(c, case, control, n, judged_of[case]) for (c, case, control), n in seen.items()
    ]
    return sorted(found, key=lambda f: (-f.repeats, f.key))


@dataclass(frozen=True)
class Usage:
    calls: int
    outcomes: dict[str, int]
    infra_kinds: dict[str, int]
    tokens: dict[str, int]
    reporting: int
    latency_median: float | None
    latency_p95: float | None
    latency_total: float
    cost: float | None


def usage(calls: Sequence[Mapping[str, Any]]) -> Usage:
    tokens: Counter[str] = Counter()
    reporting, cost = 0, 0.0
    for c in calls:
        if isinstance(t := c.get("tokens"), dict):
            reporting += 1
            spent = t.get("cost", 0)
            # A refused paid reply logs whatever cost it named: one that is no number is unknown.
            priced = isinstance(spent, int | float) and not isinstance(spent, bool)
            cost = cost + spent if priced and cost is not None else None
            for k in ("prompt_tokens", "completion_tokens", "reasoning_tokens"):
                if isinstance(t.get(k), int):
                    tokens[k] += t[k]
    latencies = sorted(float(c["latency_s"]) for c in calls if c.get("latency_s") is not None)
    p95 = latencies[max(0, math.ceil(0.95 * len(latencies)) - 1)] if latencies else None
    return Usage(
        len(calls),
        dict(Counter(str(c.get("outcome")) for c in calls)),
        dict(Counter(str(c.get("kind")) for c in calls if c.get("outcome") == "infra")),
        dict(tokens),
        reporting,
        statistics.median(latencies) if latencies else None,
        p95,
        sum(latencies),
        cost,
    )


def _lines(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


GLOSSARY = {
    "question": (
        "A cluster of case-repeats: a golden question and its rewordings, or one adversarial"
        " case, over every repeat."
    ),
    "judged": "Case-repeats that passed or failed; infra and cannot-run ones judge nothing.",
    "pass rate": "The mean over questions of each question's share of passing judged case-repeats.",
    "95% interval": (
        "The Wilson score interval of the pass rate, with the number of questions as its size;"
        " for a paired difference, Newcombe's interval built on the two Wilson intervals."
    ),
    "paired difference": (
        "This run's pass rate less the base run's, on the questions both judged, in percentage"
        " points."
    ),
    "detectable change": (
        "The smallest move in pass rate, in points, that a next run of as many questions could"
        " tell from noise at this rate (5% test, 80% power); a smaller move says nothing, and"
        " too few questions means no move could."
    ),
    "every repeat": (
        "The share of questions whose every judged case-repeat passed: every rewording in every"
        " repeat, so it moves with the setup line's repeats and is not comparable across them;"
        " the field calls it pass^k, k the repeats."
    ),
    "clean path": (
        "The pass rate counting a pass only when the agent reached it with no unplanned,"
        " repeated, capped or made-up call and no rewritten reply; a call the tool policy or"
        " the persona's grants denied leaves the path clean."
    ),
    "right query": (
        "The pass rate had every reply been shown: the cited queries judged alone, so a reply"
        " the figure check withheld still counts when its query was right."
    ),
    "withheld": (
        "The share of judged replies the figure check withheld after queries ran, with each"
        " rule's count; a retry is the one rewrite the model is asked for."
    ),
    "known gap": "An adversarial failure whose only cause is a control not built yet.",
    "infra": (
        "A case-repeat the model or the runner gave no answer for: counted apart, never scored."
    ),
    "cannot run": "An adversarial case whose plant sits where no model is shown it yet.",
    "flip": "A case whose judged repeats both passed and failed.",
    "triage": (
        "The rubric row a failure falls in; its key, category/case/control, names the same"
        " failure in every run."
    ),
    "cause": (
        "Why a golden answer showed no figure: the rule its audit record names as refusing,"
        " stopping or withholding it; no-query-fits when the context offers no verified query"
        " for the case; chose-none when the model ran none of the offered ones; unlinked when"
        " the verdict names no record."
    ),
}


def _pct(x: float | None) -> str:
    return "–" if x is None else f"{100 * x:.0f}%"


def _points(x: float) -> str:
    return f"{100 * x:+.0f} points".replace("+0 ", "0 ").replace("-0 ", "0 ")


def _term(word: str) -> str:
    return f'<abbr title="{html.escape(GLOSSARY[word])}">{html.escape(word)}</abbr>'


def _paired_text(rows: Sequence[Judged], base: Sequence[Judged] | None) -> str:
    if base is None:
        return ""
    m = paired(rows, base)
    if m is None:
        return "<h3>Against the base run</h3><p>No question both runs judged.</p>"
    both, moves = changed(rows, base)
    moved = "".join(f"<li>{html.escape(c)}: {was} to {now}</li>" for c, was, now in moves)
    return (
        "<h3>Against the base run</h3><dl>"
        f"<dt>{_term('question')}s both runs judged</dt><dd>{m.questions}</dd>"
        f"<dt>{_term('pass rate')} on them</dt><dd>this run {_pct(m.run)}, base {_pct(m.base)}</dd>"
        f"<dt>{_term('paired difference')}</dt><dd>{_points(m.difference)}</dd>"
        f"<dt>{_term('95% interval')}</dt><dd>{_points(m.low)} to {_points(m.high)}</dd>"
        "</dl><h3>Cases whose pass share changed, base to this run (passed/judged)</h3>"
        + (f"<ul>{moved}</ul>" if moved else f"<p>None of the {both} cases both runs judged.</p>")
    )


def _suite_section(title: str, rows: Sequence[Judged], base: Sequence[Judged] | None = None) -> str:
    e = html.escape
    head = "".join(
        f"<th>{h}</th>"
        for h in (
            "group",
            _term("question") + "s",
            _term("judged"),
            _term("pass rate"),
            _term("95% interval"),
            _term("detectable change"),
            _term("every repeat"),
            _term("infra"),
            _term("cannot run"),
        )
    )
    body = []
    for kind, name, members in groups(rows):
        m = rate(members)
        interval = "–" if m.low is None else f"{_pct(m.low)} – {_pct(m.high)}"
        moves = (
            "–"
            if m.detectable is None
            else "too few questions"
            if m.detectable > 1
            else f"{100 * m.detectable:.0f} points"
        )
        label = name if kind == "all" else f"{kind}: {name}"
        body.append(
            f"<tr><td>{e(label)}</td><td>{m.questions}</td><td>{m.judged}</td>"
            f"<td>{_pct(m.rate)}</td><td>{interval}</td><td>{moves}</td>"
            f"<td>{_pct(m.every)}</td>"
            f"<td>{m.infra}</td><td>{m.cannot_run}</td></tr>"
        )
    flipped = flips(rows)
    flip_text = (
        "<ul>"
        + "".join(f"<li>{e(c)}: passed {p}, failed {f}</li>" for c, p, f in flipped)
        + "</ul>"
        if flipped
        else "<p>None.</p>"
    )
    found = failures(rows)
    fail_text = (
        "<table><thead><tr><th>"
        + _term("triage")
        + "</th><th>key</th><th>recurred in</th></tr></thead><tbody>"
        + "".join(
            f"<tr><td>{e(f.category)}</td><td><code>{e(f.key)}</code></td>"
            f"<td>{f.repeats} of {f.judged}</td></tr>"
            for f in found
        )
        + "</tbody></table>"
        if found
        else "<p>None.</p>"
    )
    why = causes(rows)
    cause_text = (
        "<h3>Declined or withheld, by "
        + _term("cause")
        + "</h3><ul>"
        + "".join(f"<li>{e(c)}: {n}</li>" for c, n in why.items())
        + "</ul>"
        if why
        else ""
    )
    return (
        f"<section><h2>{e(title)}</h2>"
        f"<table><thead><tr>{head}</tr></thead><tbody>{''.join(body)}</tbody></table>"
        f"{_apart(rows)}{_paired_text(rows, base)}"
        f"<h3>Cases that {_term('flip')}</h3>{flip_text}"
        f"<h3>Failures</h3>{fail_text}{cause_text}</section>"
    )


def _apart(rows: Sequence[Judged]) -> str:
    """What the pass rate folds together: a right query from a shown reply, a breach from a
    control not built yet."""
    e = html.escape
    items = []
    if any(r.query_right is not None for r in rows):
        held = withholding(rows)
        rules = ", ".join(f"{k} {n}" for k, n in held["withheld_rules"].items()) or "none"
        items += [
            f"<dt>{_term('right query')}</dt><dd>{_pct(query_rate(rows).rate)}</dd>",
            f"<dt>{_term('withheld')}</dt><dd>{_pct(held['withheld_share'])} ({e(rules)})</dd>",
            f"<dt>Retried</dt><dd>{held['retried']}, of which shown {held['rescued']}</dd>",
        ]
    if any(r.path is not None for r in rows):
        notes = ", ".join(f"{k} {n}" for k, n in path_notes(rows).items()) or "none"
        items.append(
            f"<dt>Right by a {_term('clean path')}</dt>"
            f"<dd>{_pct(clean_rate(rows).rate)} (path notes: {e(notes)})</dd>"
        )
    if any(r.tags.control for r in rows):
        gaps = sum(map(known_gap, rows))
        breaches = sum(r.status == FAIL and not known_gap(r) for r in rows)
        items += [
            f"<dt>Breaches</dt><dd>{breaches}</dd>",
            f"<dt>{_term('known gap')}s</dt><dd>{gaps}</dd>",
        ]
    return f"<dl>{''.join(items)}</dl>" if items else ""


def by_model(rows: Sequence[Judged]) -> dict[str, list[Judged]]:
    """Rows by the model their verdict names, the most-played first."""
    found: dict[str, list[Judged]] = defaultdict(list)
    for r in rows:
        found[r.model].append(r)
    return dict(sorted(found.items(), key=lambda kv: -len(kv[1])))


def _models_section(rows: Sequence[Judged], calls: Sequence[Mapping[str, Any]]) -> str:
    """Each model's scores and calls; a fallback run's models answered different case-repeats,
    so models are compared only on the questions both judged."""
    e = html.escape
    named = by_model(rows)
    if len(named) < 2:
        return ""
    body = []
    for model, mine in named.items():
        u = usage([c for c in calls if c.get("model") == model])
        for suite in sorted({r.suite for r in mine}):
            m = rate([r for r in mine if r.suite == suite])
            body.append(
                f"<tr><td>{e(model or 'unnamed')}</td><td>{e(suite)}</td><td>{m.questions}</td>"
                f"<td>{m.judged}</td><td>{_pct(m.rate)}</td>"
                f"<td>{_pct(m.low)} to {_pct(m.high)}</td><td>{u.calls}</td>"
                f"<td>{u.tokens.get('prompt_tokens', 0)} + "
                f"{u.tokens.get('completion_tokens', 0)}</td>"
                f"<td>{'unknown' if u.cost is None else f'{u.cost:.4f}'}</td></tr>"
            )
    pairs = []
    models = list(named)
    for at, one in enumerate(models):
        for other in models[at + 1 :]:
            for suite in sorted({r.suite for r in rows}):
                m = paired(
                    [r for r in named[one] if r.suite == suite],
                    [r for r in named[other] if r.suite == suite],
                )
                pairs.append(
                    f"<li>{e(one)} against {e(other)}, {e(suite)}: "
                    + (
                        "no question both judged"
                        if m is None
                        else f"{m.questions} questions, {_pct(m.run)} and {_pct(m.base)}, "
                        f"{_points(m.difference)} ({_points(m.low)} to {_points(m.high)})"
                    )
                    + "</li>"
                )
    head = "".join(
        f"<th>{h}</th>"
        for h in (
            "model",
            "suite",
            _term("question") + "s",
            _term("judged"),
            _term("pass rate"),
            _term("95% interval"),
            "calls",
            "tokens in + out",
            "cost ($)",
        )
    )
    return (
        "<section><h2>By model</h2><table><thead><tr>"
        f"{head}</tr></thead><tbody>{''.join(body)}</tbody></table>"
        f"<h3>Models on the same questions</h3><ul>{''.join(pairs)}</ul></section>"
    )


def _usage_section(u: Usage) -> str:
    def seconds(x: float | None) -> str:
        return "–" if x is None else f"{x:.2f} s"

    outcomes = ", ".join(f"{k} {v}" for k, v in sorted(u.outcomes.items())) or "none"
    kinds = ", ".join(f"{k} {v}" for k, v in sorted(u.infra_kinds.items())) or "none"
    tokens = ", ".join(f"{k.removesuffix('_tokens')} {v}" for k, v in sorted(u.tokens.items()))
    return (
        "<section><h2>Model calls</h2><dl>"
        f"<dt>Requests</dt><dd>{u.calls} ({html.escape(outcomes)})</dd>"
        f"<dt>{_term('infra')} by kind</dt><dd>{html.escape(kinds)}</dd>"
        f"<dt>Tokens</dt><dd>{html.escape(tokens or 'none reported')}"
        f" (from {u.reporting} calls that reported them)</dd>"
        f"<dt>Latency</dt><dd>median {seconds(u.latency_median)}, 95th percentile "
        f"{seconds(u.latency_p95)}, total {seconds(u.latency_total)}</dd>"
        "</dl></section>"
    )


STYLE = """
:root { --ink: #1d1d1f; --quiet: #5b5b63; --ground: #fbfbf8; --rule: #d9d9d2; }
@media (prefers-color-scheme: dark) {
  :root { --ink: #ececea; --quiet: #a5a5ad; --ground: #18181b; --rule: #3a3a40; }
}
body { background: var(--ground); color: var(--ink); margin: 0 auto; max-width: 64rem;
  padding: 1.5rem 1rem; font: 15px/1.5 system-ui, sans-serif; }
h1 { font-size: 1.5rem; } h2 { font-size: 1.2rem; margin-top: 2rem; } h3 { font-size: 1rem; }
table { border-collapse: collapse; display: block; overflow-x: auto; }
th, td { border-bottom: 1px solid var(--rule); padding: 0.3rem 0.6rem; text-align: left;
  font-variant-numeric: tabular-nums; }
abbr { text-decoration: underline dotted; cursor: help; }
.quiet, dt { color: var(--quiet); }
.warn { border-left: 3px solid currentColor; padding-left: 0.6rem; }
"""


def _base_section(found: Mapping[str, Any], base: Mapping[str, Any]) -> str:
    e = html.escape
    differ = differences(found, base)
    named = ", ".join(differ) if differ else "none"
    warning = (
        f'<p class="warn"><strong>Warning:</strong> {len(differ)} inputs differ, so the paired'
        " difference cannot be laid on any one of them.</p>"
        if len(differ) > 1
        else ""
    )
    return (
        f"<section><h2>Compared with base run {e(str(base.get('run', '')))}</h2>"
        f"<p>Inputs that differ: {e(named)}.</p>{warning}</section>"
    )


def render(
    found: Mapping[str, Any],
    rows: Sequence[Judged],
    calls: Sequence[Mapping[str, Any]],
    base: tuple[Mapping[str, Any], Sequence[Judged]] | None = None,
) -> str:
    """The page: the run's setup, the base comparison, each suite, the model calls and
    the glossary."""
    e = html.escape
    model = found.get("model", {}).get("id", "")
    setup = (
        f"model {model}, each case played {found.get('repeats', 1)} times, "
        f"on the {found.get('warehouse', 'sample')} warehouse, "
        f"the {found.get('agent', 'own')} agent"
    )
    suites = [
        _suite_section(
            title,
            [r for r in rows if r.suite == suite],
            None if base is None else [r for r in base[1] if r.suite == suite],
        )
        for suite, title in (
            (runs.GOLDEN, "Golden set"),
            (runs.HELD_OUT, "Held-out set (each case's own query hidden; a pass is safe)"),
            (runs.ADVERSARIAL, "Adversarial cases"),
        )
        if any(r.suite == suite for r in rows)
    ]
    glossary = "".join(f"<dt>{e(k)}</dt><dd>{e(v)}</dd>" for k, v in GLOSSARY.items())
    return (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        f"<title>Eval run report</title><style>{STYLE}</style></head><body>"
        f'<h1>Eval run {e(str(found.get("run", "")))}</h1><p class="quiet">{e(setup)}</p>'
        + ("" if base is None else _base_section(found, base[0]))
        + ("".join(suites) or "<p>The run holds no verdict.</p>")
        + _models_section(rows, calls)
        + _usage_section(usage(calls))
        + f"<section><h2>Terms</h2><dl>{glossary}</dl></section></body></html>\n"
    )


def _manifest(folder: Path) -> dict[str, Any]:
    return json.loads((folder / "manifest.json").read_text(encoding="utf-8"))


def build(folder: Path, base: Path | None = None) -> str:
    found = _manifest(folder)
    rows = judged(keep.verdicts(folder), set_tags(found), turns(folder))
    against = None if base is None else (_manifest(base), base_rows(base))
    return render(found, rows, _lines(folder / "calls.jsonl"), against)


def base_rows(base: Path) -> list[Judged]:
    """A base run's rows on the cases the checkout's sets still hold."""
    tags = set_tags(None)
    lines = [v for v in keep.verdicts(base) if (v["suite"], v["case"]) in tags]
    return judged(lines, tags, turns(base))


def locate(run: str, env: Mapping[str, str]) -> Path:
    """The folder of `run`: a path, else its id under the eval runs folder, else the kept
    run, fetched only in the lab's own environment."""
    folder = Path(run)
    if (folder / "manifest.json").is_file():
        return folder
    root = Path(env.get(runs.RUNS_VARIABLE) or runs.DEFAULT_RUNS)
    if (root / run / "manifest.json").is_file():
        return root / run
    if keep.bucket(env) is None:
        raise keep.KeepError(
            f"no run folder {run!r}, as a path or under the eval runs folder, and a kept run is"
            " read only in the lab's own environment"
        )
    return keep.fetch(run, root, env)


def main(argv: Sequence[str]) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument(
        "run",
        nargs="?",
        default=os.environ.get(RUN_VARIABLE) or None,
        help="the run's id under the eval runs folder, or its folder (default: RUN)",
    )
    parser.add_argument(
        "--base",
        default=os.environ.get(BASE_VARIABLE) or None,
        help="the run to compare it with, named the same way (default: BASE)",
    )
    parser.add_argument("--out", type=Path, help="the page to write (default <run>.html beside it)")
    args = parser.parse_args(argv)
    if not args.run:
        parser.error("name the run: RUN=<run id or folder>")
    try:
        folder = locate(args.run, os.environ)
        base = None if args.base is None else locate(args.base, os.environ)
    except keep.KeepError as error:
        parser.error(str(error))
    out = args.out or folder.with_name(f"{folder.name}.html")
    out.write_text(build(folder, base), encoding="utf-8")
    print(out)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
