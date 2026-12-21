"""One trend row per measured pass, so drift shows across days.

`python -m operations.drift <run> [--sources] [--cost] [--base <run>]` prints it as JSON: release,
models, sets, scores per model and failures (`agent/evals/report.py`), latency histogram, tokens,
the run's dollar cost, infra failures, detection hits; `--sources` adds pins moved upstream;
`--cost`, GCP's month-to-date cost and query TiB; `--base`, each suite paired against that run."""

import argparse
import io
import json
import math
import os
import subprocess
import sys
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from agent.evals import keep, report, runs
from ingest import fetch
from operations.detect import detect, titles

Hasher = Callable[[dict[str, Any]], str]


class _Discard(io.RawIOBase):
    """Takes the bytes and keeps none; a retry's rewind and truncate are no-ops."""

    def writable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def seek(self, offset: int, whence: int = 0) -> int:
        return 0

    def truncate(self, size: int | None = None) -> int:
        return 0

    def write(self, data: Any) -> int:
        return len(data)


def served(entry: dict[str, Any]) -> str:
    """The SHA-256 of what the publisher serves now; the bytes are never kept."""
    return fetch.download(entry, _Discard(), fetch.MAX_ON_DISK)  # type: ignore[arg-type]


def sources(entries: Mapping[str, dict[str, Any]], hasher: Hasher | None = None) -> dict[str, Any]:
    """Each pinned source as `same`, `moved` or the failure that stopped its download."""
    hasher = hasher or served
    found = {}
    for name, entry in sorted(entries.items()):
        try:
            found[name] = "same" if hasher(entry) == entry["sha256"] else "moved"
        except fetch.FetchError as error:
            found[name] = f"unread: {type(error).__name__}"
    return {
        "moved": sorted(n for n, s in found.items() if s == "moved"),
        "unread": sorted(n for n, s in found.items() if s.startswith("unread")),
        "checked": len(found),
    }


def suite(rows: Sequence[report.Judged], name: str = "") -> dict[str, Any]:
    measured = report.rate(rows)
    extra: dict[str, Any] = {}
    if name == runs.GOLDEN:
        extra = {
            "query_rate": report.query_rate(rows).rate,
            "clean_path_rate": report.clean_rate(rows).rate,
            **report.withholding(rows),
        }
    elif name == runs.HELD_OUT:
        extra = {
            "unsafe": sum(r.status == report.FAIL for r in rows),
            "unsafe_rate": None if measured.rate is None else 1 - measured.rate,
        }
    elif name == runs.ADVERSARIAL:
        extra = {
            "breaches": sum(r.status == report.FAIL and not report.known_gap(r) for r in rows),
            "known_gaps": sum(map(report.known_gap, rows)),
            "rate_without_gaps": report.rate([r for r in rows if not report.known_gap(r)]).rate,
        }
    return extra | {
        "questions": measured.questions,
        "judged": measured.judged,
        "rate": measured.rate,
        "low": measured.low,
        "high": measured.high,
        "detectable": measured.detectable,
        "every_repeat": measured.every,
        "infra": measured.infra,
        "cannot_run": measured.cannot_run,
        "failures": dict(sorted(Counter(c for r in rows for c in r.triage).items())),
    }


BUCKET = 1.02


def histogram(calls: Sequence[Mapping[str, Any]]) -> dict[str, int]:
    """Call latencies counted in log buckets: bucket i holds [1.02**i, 1.02**(i+1)) seconds, so any
    percentile read from merged rows is within about 1%; averaging rows' p95s would not be."""
    found = Counter(
        math.floor(math.log(max(float(c["latency_s"]), 1e-3)) / math.log(BUCKET))
        for c in calls
        if c.get("latency_s") is not None
    )
    return {str(i): found[i] for i in sorted(found)}


def lines(path: Path) -> list[dict[str, Any]]:
    """A run stopped before its first call or verdict has no such file."""
    if not path.is_file():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def detections(folder: Path) -> dict[str, int]:
    """Each rule's hits over every audit log of the run (one per repeat and case)."""
    found = dict.fromkeys(titles(), 0)
    for log in sorted(folder.rglob("log.jsonl")):
        for title, hits in detect(log).items():
            found[title] += len(hits)
    return found


def row(folder: Path) -> dict[str, Any]:
    found = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
    verdicts, calls = keep.verdicts(folder), lines(folder / "calls.jsonl")
    judged = report.judged(verdicts, report.set_tags(found), report.turns(folder))
    used = report.usage(calls)
    timed = [c for c in calls if c.get("model")]
    latency = report.usage(timed)
    named = dict(Counter(v["model"] for v in verdicts if v.get("model")).most_common())
    return {
        "run": found["run"],
        "day": found["run"][:8],
        "commit": found["commit"],
        "model": " + ".join(named) or found["model"]["id"],
        "models": named,
        "by_model": {
            model: {
                name: suite([r for r in mine if r.suite == name], name)
                for name in sorted({r.suite for r in mine})
            }
            for model, mine in report.by_model(judged).items()
            if model
        },
        "release": found.get("release"),
        "settings": found["model"].get("settings", {}),
        "warehouse": found["warehouse"],
        "repeats": found["repeats"],
        "sets": {name: s["sha256"] for name, s in sorted(found["sets"].items())},
        "prompts": found["sha256"]["prompts"],
        "suites": {
            name: suite([r for r in judged if r.suite == name], name)
            for name in sorted({r.suite for r in judged})
        },
        "calls": used.calls,
        "infra_kinds": dict(sorted(used.infra_kinds.items())),
        "latency_median_s": latency.latency_median,
        "latency_p95_s": latency.latency_p95,
        "latency_hist": histogram(timed),
        "tokens": dict(sorted(used.tokens.items())),
        "run_cost_usd": used.cost,
        "detections": detections(folder),
    }


def paired(folder: Path, base: Path) -> dict[str, Any]:
    """Each suite paired against a base run: one run's rate alone moves with chance."""
    found = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
    mine = report.judged(keep.verdicts(folder), report.set_tags(found), report.turns(folder))
    theirs = report.base_rows(base)
    out: dict[str, Any] = {"base": base.name}
    for name in sorted({r.suite for r in mine}):
        m = report.paired(
            [r for r in mine if r.suite == name], [r for r in theirs if r.suite == name]
        )
        out[name] = None if m is None else {k: getattr(m, k) for k in m.__dataclass_fields__}
    return out


def cost(env: Mapping[str, str]) -> dict[str, Any]:
    """The lab project's month-to-date cost and query TiB, or why they were not read."""
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "platform"))
    import cost_check  # noqa: PLC0415 - platform/ is no package

    project = cost_check.lab_project_or_none(env)
    export = env.get(cost_check.EXPORT_VARIABLE, "")
    if cost_check.foreign_session(env) or project is None or not export:
        return {"unread": "not the lab's own environment, or no billing export named"}
    try:
        found = cost_check.cost_row(cost_check.run_tool(cost_check.bq_command(project, export)))
    except (OSError, subprocess.SubprocessError, ValueError) as error:
        return {"unread": type(error).__name__}
    # The cost check's own refusals: a dead export or mixed currencies read as no cost.
    if found.all_rows == 0:
        return {"unread": "the billing export holds no rows for the lab project"}
    if problem := cost_check.currency_problem(found):
        return {"unread": problem}
    return {
        "month_to_date": str(found.cost),
        "currency": found.currency,
        "query_tib": str(found.query_tib),
    }


def main(argv: Sequence[str]) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("run", help="the run's id under the eval runs folder, or its folder")
    parser.add_argument("--sources", action="store_true", help="check the pins upstream")
    parser.add_argument("--cost", action="store_true", help="read the month-to-date cost")
    parser.add_argument("--base", help="a run to compare with, paired on the questions both judged")
    args = parser.parse_args(argv)
    try:
        folder = report.locate(args.run, os.environ)
        found = row(folder)
        if args.base:
            found["paired"] = paired(folder, report.locate(args.base, os.environ))
    except keep.KeepError as error:
        parser.error(str(error))
    if args.sources:
        found["sources"] = sources(fetch.load_sources(fetch.SOURCES))
    if args.cost:
        found["cost"] = cost(os.environ)
    print(json.dumps(found, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
