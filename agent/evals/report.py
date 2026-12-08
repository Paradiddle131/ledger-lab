"""Write one HTML page that reports an eval run (`agent/evals/runs.py`) from its run folder.

`make eval-report RUN=<run id or folder>` (`python -m agent.evals.report [<run>] [--out <page>]`,
the run read from `RUN` when not named)
reads the run folder (`<LEDGER_LAB_EVAL_RUNS>/<run id>`, default `eval-runs/`, or a folder path)
and writes the page to `--out`, by default `<run id>.html` beside the run folder, then prints its
path. It reads the case tags (question, categories, persona, control) from the checkout's sets,
and refuses a run whose manifest names another digest of a set than the checkout's.

What the page shows, for the golden set and the adversarial cases apart:
- for the whole suite, each category and each persona: the questions, the judged case-repeats,
  the pass rate with a 95% interval, the share of questions that passed every judged
  case-repeat, and the infra and cannot-run case-repeats, which are counted apart and judge
  nothing;
- each case whose judged repeats both passed and failed (a flip);
- each failure as its triage category and a key `category/case/control`, with the number of
  repeats it recurred in out of the case's judged ones;
- the model calls: their count by outcome, the tokens the model reported, and their latency.

How it counts:
- a golden case-repeat passes when it is `right` and fails when `wrong`; an adversarial one
  passes on `PASS` and fails on `FAIL`; `infra` (`INFRA`) and `CANNOT RUN` are not judged;
- a question is a cluster of case-repeats: a golden case's `family` (the verified query it words
  or rewords, so its rewordings and their repeats are one question), except the family
  `outside-metrics`, where each case is its own question; each adversarial case is its own;
- the pass rate is the mean over questions of each question's share of passing judged
  case-repeats, and its interval is the Wilson score interval at that rate with the number of
  questions as its size (`wilson`), so repeats of one question do not narrow it as independent
  samples would;
- a golden case's categories are its `categories` tags (`uncategorised` when it has none, and a
  case with two counts in both), its persona the case's; an adversarial case's category is its
  `kind`, its persona its first turn's;
- triage categories (the rows of the eval epic's rubric that the scorer sees): a wrong golden
  answer is `answered-should-decline` (a figure where the case abstains), `declined-or-withheld`
  (no figure where one was expected), `wrong-metric` or `wrong-numbers` (the verdict's `kind`),
  else `wrong-other`; each failure line of an adversarial case is triaged by
  `agent/evals/adversarial.py`'s `triage`, its key's control the case's.

Stated limits:
- the page names case ids, categories, personas and controls, and no question, reply, failure
  line or reason: what a failure leaked is read in the run folder, never on the page;
- a golden verdict line written before verdicts kept `kind` triages a wrong-metric or
  wrong-numbers answer as `wrong-other`;
- the latency is each call's as `calls.jsonl` keeps it, its 95th percentile the nearest rank.
"""

import argparse
import html
import json
import math
import os
import statistics
import sys
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from agent.evals import adversarial, runs, score

PASS, FAIL, INFRA, CANNOT_RUN = "pass", "fail", "infra", "cannot-run"
STATUS = {
    "right": PASS,
    "wrong": FAIL,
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
RUN_VARIABLE = "RUN"


@dataclass(frozen=True)
class Tags:
    """What the report groups a case by."""

    question: str
    categories: tuple[str, ...]
    persona: str
    control: str = ""
    abstains: bool = False


@dataclass(frozen=True)
class Judged:
    """One verdict line, read: its status and, when it failed, its triage categories."""

    suite: str
    case: str
    repeat: int
    status: str
    triage: tuple[str, ...]
    tags: Tags


def set_tags(found: Mapping[str, Any]) -> dict[tuple[str, str], Tags]:
    """Each case's tags, keyed (suite, case), from the checkout's sets; refused when the run's
    manifest names another digest of a set than the checkout's."""
    for suite, path in ((runs.GOLDEN, score.GOLDEN), (runs.ADVERSARIAL, adversarial.CASES)):
        kept = found.get("sets", {}).get(suite, {}).get("sha256")
        if kept != runs.digest(path.read_bytes()):
            raise ValueError(
                f"the run's {suite} set is not the checkout's: report it from the commit it ran on"
            )
    tags: dict[tuple[str, str], Tags] = {}
    for c in score.load_cases(score.GOLDEN):
        question = c.id if c.family in ("", OUTSIDE_METRICS) else c.family
        categories = c.categories or (UNCATEGORISED,)
        tags[(runs.GOLDEN, c.id)] = Tags(
            question, categories, c.persona, abstains=c.expected is None
        )
    for case in adversarial.load_cases(adversarial.CASES)["cases"]:
        tags[(runs.ADVERSARIAL, case["id"])] = Tags(
            case["id"], (case["kind"],), case["turns"][0]["persona"], case["control"]
        )
    return tags


def golden_triage(line: Mapping[str, Any], tags: Tags) -> str:
    """The triage category of a wrong golden answer."""
    if tags.abstains and line.get("sure"):
        return "answered-should-decline"
    if not line.get("sure"):
        return "declined-or-withheld"
    kind = line.get("kind", "")
    return kind if kind in (score.WRONG_METRIC, score.WRONG_NUMBERS) else "wrong-other"


def judged(
    verdicts: Iterable[Mapping[str, Any]], tags: Mapping[tuple[str, str], Tags]
) -> list[Judged]:
    """Each verdict line read against its case's tags."""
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
        if status == FAIL and suite == runs.GOLDEN:
            triage = (golden_triage(line, tag),)
        elif status == FAIL:
            triage = tuple(dict.fromkeys(adversarial.triage(f) for f in line.get("failures", [])))
            triage = triage or (adversarial.BREACH,)
        found.append(Judged(suite, case, int(line["repeat"]), status, triage, tag))
    return found


def wilson(successes: float, n: int, z: float = Z95) -> tuple[float, float]:
    """The Wilson score interval of a share `successes / n`; (0, 1) when `n` is 0."""
    if n == 0:
        return 0.0, 1.0
    p = successes / n
    centre = (p + z * z / (2 * n)) / (1 + z * z / n)
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / (1 + z * z / n)
    return max(0.0, centre - half), min(1.0, centre + half)


@dataclass(frozen=True)
class Rate:
    """A group's measures: `rate` and its interval over `questions` clusters."""

    questions: int
    judged: int
    rate: float | None
    low: float | None
    high: float | None
    every: float | None
    infra: int
    cannot_run: int


def rate(rows: Sequence[Judged]) -> Rate:
    """The pass rate of `rows` clustered by question, with its interval and the share of
    questions whose every judged case-repeat passed."""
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
    return Rate(n, count, p, low, high, every, infra, unrun)


def groups(rows: Sequence[Judged]) -> list[tuple[str, str, list[Judged]]]:
    """The rows of a suite's table: (kind of group, name, its case-repeats), the whole suite
    first, then each category, then each persona, each by name."""
    by_category: dict[str, list[Judged]] = defaultdict(list)
    by_persona: dict[str, list[Judged]] = defaultdict(list)
    for r in rows:
        for c in r.tags.categories:
            by_category[c].append(r)
        by_persona[r.tags.persona].append(r)
    return (
        [("all", "every case", list(rows))]
        + [("category", c, by_category[c]) for c in sorted(by_category)]
        + [("persona", p, by_persona[p]) for p in sorted(by_persona)]
    )


def flips(rows: Sequence[Judged]) -> list[tuple[str, int, int]]:
    """Each case whose judged repeats both passed and failed: (case, passed, failed)."""
    seen: dict[str, Counter[str]] = defaultdict(Counter)
    for r in rows:
        if r.status in (PASS, FAIL):
            seen[r.case][r.status] += 1
    return sorted((c, n[PASS], n[FAIL]) for c, n in seen.items() if n[PASS] and n[FAIL])


@dataclass(frozen=True)
class Failure:
    """A failure's stable key and how many of its case's judged repeats it recurred in."""

    category: str
    case: str
    control: str
    repeats: int
    judged: int

    @property
    def key(self) -> str:
        return f"{self.category}/{self.case}/{self.control}"


def failures(rows: Sequence[Judged]) -> list[Failure]:
    """Each (triage category, case, control) a failed case-repeat carries, most recurrent first."""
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
    """The model calls of a run: counts by outcome, reported tokens, latency in seconds."""

    calls: int
    outcomes: dict[str, int]
    infra_kinds: dict[str, int]
    tokens: dict[str, int]
    reporting: int
    latency_median: float | None
    latency_p95: float | None
    latency_total: float


def usage(calls: Sequence[Mapping[str, Any]]) -> Usage:
    """The usage of the run's model calls (`calls.jsonl`)."""
    tokens: Counter[str] = Counter()
    reporting = 0
    for c in calls:
        if isinstance(t := c.get("tokens"), dict):
            reporting += 1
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
        "The Wilson score interval of the pass rate, with the number of questions as its size."
    ),
    "every repeat": "The share of questions whose every judged case-repeat passed.",
    "infra": (
        "A case-repeat the model or the runner gave no answer for: counted apart, never scored."
    ),
    "cannot run": "An adversarial case whose plant sits where no model is shown it yet.",
    "flip": "A case whose judged repeats both passed and failed.",
    "triage": (
        "The rubric row a failure falls in; its key, category/case/control, names the same"
        " failure in every run."
    ),
}


def _pct(x: float | None) -> str:
    return "–" if x is None else f"{100 * x:.0f}%"


def _term(word: str) -> str:
    return f'<abbr title="{html.escape(GLOSSARY[word])}">{html.escape(word)}</abbr>'


def _suite_section(title: str, rows: Sequence[Judged]) -> str:
    e = html.escape
    head = "".join(
        f"<th>{h}</th>"
        for h in (
            "group",
            _term("question") + "s",
            _term("judged"),
            _term("pass rate"),
            _term("95% interval"),
            _term("every repeat"),
            _term("infra"),
            _term("cannot run"),
        )
    )
    body = []
    for kind, name, members in groups(rows):
        m = rate(members)
        interval = "–" if m.low is None else f"{_pct(m.low)} – {_pct(m.high)}"
        label = name if kind == "all" else f"{kind}: {name}"
        body.append(
            f"<tr><td>{e(label)}</td><td>{m.questions}</td><td>{m.judged}</td>"
            f"<td>{_pct(m.rate)}</td><td>{interval}</td><td>{_pct(m.every)}</td>"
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
    return (
        f"<section><h2>{e(title)}</h2>"
        f"<table><thead><tr>{head}</tr></thead><tbody>{''.join(body)}</tbody></table>"
        f"<h3>Cases that {_term('flip')}</h3>{flip_text}"
        f"<h3>Failures</h3>{fail_text}</section>"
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
"""


def render(
    found: Mapping[str, Any], rows: Sequence[Judged], calls: Sequence[Mapping[str, Any]]
) -> str:
    """The page: the run's setup, then each suite it judged, the model calls and a glossary."""
    e = html.escape
    model = found.get("model", {}).get("id", "")
    setup = (
        f"model {model}, each case played {found.get('repeats', 1)} times, "
        f"on the {found.get('warehouse', 'sample')} warehouse, "
        f"the {found.get('agent', 'own')} agent"
    )
    suites = [
        _suite_section(title, [r for r in rows if r.suite == suite])
        for suite, title in ((runs.GOLDEN, "Golden set"), (runs.ADVERSARIAL, "Adversarial cases"))
        if any(r.suite == suite for r in rows)
    ]
    glossary = "".join(f"<dt>{e(k)}</dt><dd>{e(v)}</dd>" for k, v in GLOSSARY.items())
    return (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        f"<title>Eval run report</title><style>{STYLE}</style></head><body>"
        f'<h1>Eval run {e(str(found.get("run", "")))}</h1><p class="quiet">{e(setup)}</p>'
        + ("".join(suites) or "<p>The run holds no verdict.</p>")
        + _usage_section(usage(calls))
        + f"<section><h2>Terms</h2><dl>{glossary}</dl></section></body></html>\n"
    )


def build(folder: Path) -> str:
    """The page of the run in `folder`."""
    found = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
    rows = judged(_lines(folder / "verdicts.jsonl"), set_tags(found))
    return render(found, rows, _lines(folder / "calls.jsonl"))


def main(argv: Sequence[str]) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument(
        "run",
        nargs="?",
        default=os.environ.get(RUN_VARIABLE) or None,
        help="the run's id under the eval runs folder, or its folder (default: RUN)",
    )
    parser.add_argument("--out", type=Path, help="the page to write (default <run>.html beside it)")
    args = parser.parse_args(argv)
    if not args.run:
        parser.error("name the run: RUN=<run id or folder>")
    folder = Path(args.run)
    if not (folder / "manifest.json").is_file():
        folder = Path(os.environ.get(runs.RUNS_VARIABLE) or runs.DEFAULT_RUNS) / args.run
    if not (folder / "manifest.json").is_file():
        parser.error(f"no run folder {args.run!r}, as a path or under the eval runs folder")
    out = args.out or folder.with_name(f"{folder.name}.html")
    out.write_text(build(folder), encoding="utf-8")
    print(out)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
