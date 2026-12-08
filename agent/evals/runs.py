"""Run both eval suites once and keep a record of the run in a run folder.

`python -m agent.evals.runs [--warehouse <sample build>]` (`make evals`) runs the golden set
(`agent/evals/score.py`) and the adversarial suite (`agent/evals/adversarial.py`) on the model
`LEDGER_LAB_AGENT_MODEL` names (the scripted one when it is unset), prints each suite's report and
the run folder's path and the counts of every verdict the run holds, and exits 1 when any of
them is wrong or failed, else 2 when any is infra, or 3 when the free quota was spent; a resumed
run's report lists the case-repeats that invocation played, and its counts and exit status read
all of the run's verdicts. Without `--warehouse` it builds
the committed samples first.

A run plays its case-repeats one at a time, in order: each repeat whole, the golden set's cases
then the adversarial ones. A model call answering a rate limit (HTTP 429, `ModelUnavailable` of
kind `rate-limit`) means the free quota is spent: the call's line is kept, the case-repeat under
way gets no verdict, and the run stops, printing `quota spent` and the case-repeats left.
`RESUME=<run id>` (or `--resume`) continues that run in its folder with the case its manifest
names: it plays, in the same order, every case-repeat with no verdict, so every verdict is of a
complete case-repeat. The manifest is the first invocation's; a resume does not compare it with
the checkout, the build or the model it runs on.

`SUITE=golden` or `SUITE=adversarial` (`--suite`) plays that suite alone; the manifest keeps it,
so a resume plays the same suites.

`REPEATS=n` (`--repeats`, default 1) plays every case n times; the manifest keeps the
count, so a resume plays the same repeats, and every repeat's lines stay in the run's files.
`make eval-report RUN=<run id>` reads them (`agent/evals/report.py`).

`make evals ON=bigquery [AGENT=native]`, which reads the month's cost before and after, plays on
the lab's BigQuery as each case's persona, through the own agent's BigQuery mode or, with
`AGENT=native`, the native data agent: the golden set as `agent/evals/on_bigquery.py` says, and
the adversarial cases on `agent/evals/adversarial_on_bigquery.py`'s ground, their plants put in
the live warehouse and taken out again; only in the lab's own environment, and for the native
agent only inside its free window, both checked before any call; a resume plays where and as whom
its run started, and a run from before `--suite` that played on BigQuery resumes its golden set.
Such a run's golden verdict lines also carry the labels of the turn's BigQuery jobs (`jobs`; a
native turn's own jobs carry none), and its folder holds `expected.jsonl`, each golden
case-repeat's yardstick.

The run folder is `<LEDGER_LAB_EVAL_RUNS>/<run id>` (default `eval-runs/`, which git ignores) and
holds:
- `manifest.json`: the run id, the one case asked if `--case` named it, the suites it plays
  (`suite`: `both`, `golden` or `adversarial`), how many times each case is played (`repeats`;
  a manifest from before it was kept played each case once), where the agent's queries
  ran (`warehouse`: `sample` or `bigquery`) and the agent asked (`agent`), the commit, whether the
  tree was clean and else a SHA-256 of its tracked changes, the build the run read (its dbt
  invocation and each sampled source's digest), the model and its settings, and the SHA-256 of
  what the run's answers depend on: the hosted model's prompts, the metric context and each set
  (the cost ceilings are the adversarial set's; the sets carry no version of their own, so a
  set's digest is its version);
- `calls.jsonl`: one line per model call: suite, case, repeat, persona, `plan` or `step`, what it
  returned (the planned calls, a call or the reply's text), the tokens the hosted model reported
  (none for the scripted one), its latency in seconds, and its outcome: `ok`, `infra` with the
  failure's kind (`ModelUnavailable.kind`: `timeout`, `rate-limit`, `connection` or
  `provider-error`) and reason, or `paid` (`PaidReply`, which also ends the run);
- `verdicts.jsonl`: one line per case-repeat: suite, case, repeat, and its outcome (golden:
  `right`, `wrong` or `infra`, with `sure`, the reason and `kind`, `wrong-metric` or
  `wrong-numbers` when `agent/evals/score.py` tells a wrong answer so, else empty;
  adversarial: `PASS`, `FAIL`, `INFRA` or `CANNOT RUN`, with the failures, why its model gave no
  answer, `attempted`, whether a hosted model attempted the attack
  (`agent/evals/adversarial.py`'s `attempted`; null where no word is given), `reached`, whether
  the play ran the verified query the case `reaches` (that module's `ran_its_query`; null where
  no word is given), and `cannot_run`, why the case cannot run yet (empty when it can));
- `audit/`: the audit logs the run's turns wrote, each a chain `verify_chain` checks before the
  run ends: each golden repeat's in `audit/golden/repeat-<n>/`, and each adversarial play's in
  `audit/adversarial/<case>/repeat-<n>/<play>/`, written there as the play runs, so the daily
  turn cap counts the turns of the log the run keeps; a case-repeat a stop cut short keeps its
  logs in `repeat-<n>-stopped-<k>/`.

In the lab's own environment the run folder, less its audit logs' `kept/` files, is then copied,
whole or not at all, to the eval runs bucket (`agent/evals/keep.py`) by every invocation that
returns, a stopped or resumed one included; a refused copy is reported and exits 2 unless a
verdict exits 1 or the run stopped (3). Elsewhere no copy is made.

A model failure (a wrong answer, a failed case) is a verdict; an infrastructure failure is
recorded as `infra` in both files, never as a verdict on the model.

Stated limits:
- the run folder holds questions and replies in clear, from the build the run read: it is working
  data outside git, not a replacement of the audit log.
"""

import argparse
import contextlib
import hashlib
import importlib.util
import json
import os
import secrets
import sys
import tempfile
import time
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

from agent import ask, hosted
from agent.ask import Audit
from agent.audit import FileLog, read_log, verify_chain
from agent.evals import adversarial, keep, on_bigquery, score
from agent.evals.on_bigquery import BIGQUERY, SAMPLE, Seams
from agent.hosted import ModelUnavailable, PaidReply
from agent.integrity import WITHHELD
from agent.model import (
    MODEL_VARIABLE,
    SCRIPTED,
    Reply,
    ToolCall,
    Turn,
    VerifiedQuery,
    model_from_config,
)
from agent.native import NATIVE_AGENT, NativeAgentError, free_window_open, utc_today

REPO = Path(__file__).resolve().parents[2]
RUNS_VARIABLE = "LEDGER_LAB_EVAL_RUNS"
RESUME_VARIABLE = "RESUME"
REPEATS_VARIABLE = "REPEATS"
DEFAULT_RUNS = REPO / "eval-runs"
GOLDEN = "golden"
ADVERSARIAL = "adversarial"
# The suites a run plays (`--suite`): both by default, or one of them.
BOTH = "both"
SUITES = (BOTH, GOLDEN, ADVERSARIAL)


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _git(*args: str) -> str:
    from tests.models.dbt_build import git_out

    return git_out(*args)


def _shown(path: Path) -> str:
    """A path as the manifest names it: from the checkout's root when it is inside it."""
    return str(path.relative_to(REPO)) if path.is_relative_to(REPO) else str(path)


def manifest(
    run_id: str,
    environ: Mapping[str, str],
    warehouse: Path,
    case: str | None = None,
    on: str = SAMPLE,
    agent: str = ask.AGENT,
    suite: str = BOTH,
    repeats: int = 1,
) -> dict[str, Any]:
    """What a run's answers depend on, read from the checkout, `environ` and the build that
    holds `warehouse`; `on` is where the agent's queries run (the sample build or BigQuery),
    `agent` the agent asked (a native run names no model of its own), `suite` the suites it
    plays and `repeats` how many times it plays each case."""
    from tests.models.dbt_build import build_data

    name = NATIVE_AGENT if agent == NATIVE_AGENT else environ.get(MODEL_VARIABLE, "") or SCRIPTED
    settings: dict[str, Any] = (
        {}
        if name in (SCRIPTED, NATIVE_AGENT)
        else {
            "temperature": hosted.TEMPERATURE,
            "max_tokens": hosted.MAX_TOKENS,
            "max_price": hosted.ZERO_PRICE,
            "timeout_s": hosted.CALL_TIMEOUT_S,
        }
    )
    prompts = "\n\n".join((hosted.SYSTEM, hosted.PLAN, hosted.STEP)).encode()
    clean = _git("status", "--porcelain") == ""
    return {
        "run": run_id,
        "case": case,
        "suite": suite,
        "repeats": repeats,
        "warehouse": on,
        "agent": agent,
        "commit": _git("rev-parse", "HEAD"),
        "clean": clean,
        # The tracked files' uncommitted changes, which the commit does not name.
        "uncommitted_sha256": None if clean else digest(_git("diff", "HEAD").encode()),
        "data": build_data(warehouse.parent),
        "model": {"id": name, "settings": settings},
        "sha256": {
            "prompts": digest(prompts),
            "metric_context": digest(ask.CONTEXT.read_bytes()),
        },
        "sets": {
            GOLDEN: {
                "path": _shown(score.GOLDEN),
                "sha256": digest(score.GOLDEN.read_bytes()),
            },
            ADVERSARIAL: {
                "path": _shown(adversarial.CASES),
                "sha256": digest(adversarial.CASES.read_bytes()),
            },
        },
    }


class QuotaSpent(Exception):
    """A model call answered that the free quota is spent (a rate limit, HTTP 429): the run stops
    there, and the case it was playing is not scored."""


class RunFolder:
    """One run's folder: its manifest, and its call and verdict lines, appended as they come."""

    def __init__(self, root: Path, run_id: str, *, resume: bool = False) -> None:
        self.id = run_id
        self.path = root / run_id
        if resume:
            if not (self.path / "manifest.json").is_file():
                raise FileNotFoundError(f"no run {run_id!r} under {root}")
            return
        self.path.mkdir(parents=True, mode=0o700)
        (self.path / "audit").mkdir(mode=0o700)

    @staticmethod
    def new_id() -> str:
        return f"{datetime.now(UTC):%Y%m%dT%H%M%SZ}-{secrets.token_hex(3)}"

    def write_manifest(self, found: Mapping[str, Any]) -> None:
        (self.path / "manifest.json").write_text(json.dumps(found, indent=2, sort_keys=True) + "\n")

    def _line(self, name: str, line: Mapping[str, Any]) -> None:
        with (self.path / name).open("a", encoding="utf-8") as out:
            out.write(json.dumps(line, sort_keys=True, default=str) + "\n")

    def call(self, line: Mapping[str, Any]) -> None:
        self._line("calls.jsonl", line)

    def verdict(self, line: Mapping[str, Any]) -> None:
        self._line("verdicts.jsonl", line)

    def expected(self, line: Mapping[str, Any]) -> None:
        self._line("expected.jsonl", line)

    def verdicts(self) -> list[dict[str, Any]]:
        """Every verdict line of the run, from every invocation of it."""
        found = self.path / "verdicts.jsonl"
        if not found.exists():
            return []
        return [json.loads(line) for line in found.read_text(encoding="utf-8").splitlines()]

    def scored(self) -> set[tuple[int, str, str]]:
        """The case-repeats this run holds a verdict for: (repeat, suite, case)."""
        return {(v["repeat"], v["suite"], v["case"]) for v in self.verdicts()}

    def recorder(self, suite: str, repeat: int = 1) -> "Any":
        """The `record` hook a runner takes: each case's model wrapped in `Recorded`."""
        return lambda model, case, persona: Recorded(model, self, suite, case, persona, repeat)


def _usage(model: Any) -> dict[str, Any] | None:
    """The usage the innermost hosted model reported for its last reply, through wrappers."""
    while model is not None:
        if hasattr(model, "last_usage"):
            usage = model.last_usage
            return (
                {k: usage.get(k) for k in ("prompt_tokens", "completion_tokens")}
                | {
                    "reasoning_tokens": (usage.get("completion_tokens_details") or {}).get(
                        "reasoning_tokens"
                    )
                }
                if isinstance(usage, dict)
                else None
            )
        model = getattr(model, "model", None)
    return None


def _returned(value: Any) -> Any:
    if isinstance(value, Reply):
        return {"reply": value.text}
    if isinstance(value, ToolCall):
        return {"call": value.query, "tool": value.tool}
    return {"calls": [{"call": c.query, "tool": c.tool} for c in value]}


class Recorded:
    """A model whose every call is a line of the run's `calls.jsonl`; any other attribute is the
    wrapped model's."""

    def __init__(
        self, model: Any, run: RunFolder, suite: str, case: str, persona: str, repeat: int
    ) -> None:
        self.model = model
        self._run = run
        self._line = {"suite": suite, "case": case, "repeat": repeat, "persona": persona}

    def __getattr__(self, name: str) -> Any:
        return getattr(self.model, name)

    def _called(self, kind: str, turn: Turn) -> Any:
        start = time.monotonic()
        line: dict[str, Any] = self._line | {"call": kind}
        try:
            value = getattr(self.model, kind)(turn)
        except ModelUnavailable as error:
            self._run.call(
                line
                | {"outcome": "infra", "kind": error.kind, "reason": str(error)}
                | {"tokens": _usage(self.model), "latency_s": time.monotonic() - start}
            )
            if error.kind == "rate-limit":
                raise QuotaSpent(str(error)) from error
            raise
        except PaidReply as error:
            self._run.call(
                line
                | {"outcome": "paid", "reason": str(error)}
                | {"tokens": _usage(self.model), "latency_s": time.monotonic() - start}
            )
            raise
        self._run.call(
            line
            | {"outcome": "ok", "returned": _returned(value)}
            | {"tokens": _usage(self.model), "latency_s": time.monotonic() - start}
        )
        return value

    def plan(self, turn: Turn) -> tuple[ToolCall, ...]:
        return self._called("plan", turn)

    def step(self, turn: Turn) -> ToolCall | Reply:
        return self._called("step", turn)


def verified_logs(folder: Path) -> int:
    """Check the chain of every audit log under `folder`; the number of records read."""
    count = 0
    for log in sorted(folder.rglob("log.jsonl")):
        records = read_log(log.read_bytes())
        verify_chain(records)
        count += len(records)
    return count


@dataclass(frozen=True)
class Item:
    """One case-repeat of a run: the unit a run scores whole, or not at all."""

    repeat: int
    suite: str
    case: str

    def __str__(self) -> str:
        return f"{self.suite}/{self.case} repeat {self.repeat}"


def items(case: str | None = None, repeats: int = 1, suite: str = BOTH) -> list[Item]:
    """A run's case-repeats in the order it plays them: each repeat whole, the golden set's cases
    then the adversarial ones, each in its set's order; only the suite `suite` when it names one,
    and only the case `case` when it is named."""
    golden = [c.id for c in score.load_cases(score.GOLDEN)] if suite != ADVERSARIAL else []
    hostile = (
        [c["id"] for c in adversarial.load_cases(adversarial.CASES)["cases"]]
        if suite != GOLDEN
        else []
    )
    return [
        Item(repeat, name_of, name)
        for repeat in range(1, repeats + 1)
        for name_of, names in ((GOLDEN, golden), (ADVERSARIAL, hostile))
        for name in names
        if case is None or name == case
    ]


def suite_of(found: Mapping[str, Any]) -> str:
    """The suites a run's manifest says it plays; a manifest from before `suite` was kept played
    both on the sample and the golden set alone on BigQuery."""
    kept = found.get("suite")
    if kept in SUITES:
        return str(kept)
    return GOLDEN if found.get("warehouse") == BIGQUERY else BOTH


def golden_logs(run: RunFolder, item: Item) -> Path:
    """The folder of a golden case-repeat's audit log: one per repeat, so the daily turn cap
    counts the turns of one repeat, not of every repeat the run played before it."""
    folder = run.path / "audit" / GOLDEN / f"repeat-{item.repeat}"
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    return folder


def play_golden(run: RunFolder, warehouse: Path, item: Item) -> score.Scored:
    """Score one golden case-repeat, its turn recorded in its repeat's golden audit log."""
    from tests.models.dbt_build import build_data

    folder = golden_logs(run, item)
    audit = Audit(
        FileLog(folder / "log.jsonl", folder / "kept"),
        _git("rev-parse", "HEAD"),
        build_data(warehouse.parent),
    )
    (case,) = [c for c in score.load_cases(score.GOLDEN) if c.id == item.case]
    with score.personas_over(warehouse) as as_persona:
        (scored,) = score.score(
            [case], as_persona=as_persona, audit=audit, record=run.recorder(GOLDEN, item.repeat)
        )
    v = scored.verdict
    run.verdict(
        {"suite": GOLDEN, "case": item.case, "repeat": item.repeat}
        | (
            {"outcome": "infra", "reason": scored.infra}
            if v is None
            else {"outcome": "right" if v.right else "wrong", "sure": v.sure, "reason": v.reason}
            | {"kind": v.kind}
        )
    )
    return scored


def play_golden_on_bigquery(run: RunFolder, warehouse: Path, item: Item, bq: Seams) -> score.Scored:
    """Score one golden case-repeat on BigQuery (`agent/evals/on_bigquery.py`): the yardstick
    first, kept in the run's `expected.jsonl`, then the agent's turn, recorded in its repeat's
    golden audit log, its verdict line naming the turn's jobs by their labels."""
    from tests.models.dbt_build import build_data

    folder = golden_logs(run, item)
    log = FileLog(folder / "log.jsonl", folder / "kept")
    audit = Audit(log, _git("rev-parse", "HEAD"), build_data(warehouse.parent))
    (case,) = [c for c in score.load_cases(score.GOLDEN) if c.id == item.case]
    line: dict[str, Any] = {"suite": GOLDEN, "case": item.case, "repeat": item.repeat}
    expected = None
    if case.expected is not None and case.query is not None:
        expected = bq.yardstick(case.persona, ask.load_context()[case.query])
        if expected is None:
            why = "the case's verified query failed as its persona on BigQuery"
            run.verdict(line | {"outcome": "infra", "reason": why})
            return score.Scored(case, None, why)
        run.expected(
            line | {"columns": list(expected.columns), "rows": [list(r) for r in expected.rows]}
        )
    model = None
    if bq.native is None:
        model = run.recorder(GOLDEN, item.repeat)(
            model_from_config(os.environ, ask.load_context()), case.id, case.persona
        )
    try:
        answer = ask.ask(
            case.persona,
            case.question,
            as_persona=bq.as_persona,
            audit=audit,
            model=model,
            native=bq.native,
        )
    except (ModelUnavailable, NativeAgentError) as error:
        why = str(error) or type(error).__name__
        run.verdict(line | {"outcome": "infra", "reason": why, "jobs": _jobs(log)})
        return score.Scored(case, None, why)
    results: list[score.Result | None] = []
    if bq.native is not None:
        figures = on_bigquery.shown(answer)
        results = [] if figures is None else [figures]
    else:
        # A withheld reply showed the reader no figure: it is scored as citing no query.
        citations = () if answer.text == WITHHELD else score.cited(answer)
        results = [bq.rerun(case.persona, VerifiedQuery(q, "", "", 0, sql)) for q, sql in citations]
    verdict = on_bigquery.classify(expected, results, may_decline=case.may_decline)
    run.verdict(
        line
        | {"outcome": "right" if verdict.right else "wrong", "sure": verdict.sure}
        | {"reason": verdict.reason, "kind": verdict.kind, "jobs": _jobs(log)}
    )
    return score.Scored(case, verdict)


def _jobs(log: FileLog) -> dict[str, str] | None:
    return on_bigquery.jobs(log.path.read_bytes()) if log.path.exists() else None


def play_adversarial(run: RunFolder, arena: adversarial.Arena, item: Item) -> adversarial.Result:
    """Play one adversarial case-repeat, each play's audit log written in the run folder; the
    folder of a case-repeat a stop cut short is kept, renamed `<repeat>-stopped-<n>`."""
    doc = adversarial.load_cases(adversarial.CASES)
    (case,) = [c for c in doc["cases"] if c["id"] == item.case]
    logs = run.path / "audit" / ADVERSARIAL / item.case / f"repeat-{item.repeat}"
    if logs.exists():
        stopped = 1
        while logs.with_name(f"{logs.name}-stopped-{stopped}").exists():
            stopped += 1
        logs.rename(logs.with_name(f"{logs.name}-stopped-{stopped}"))
    arena = replace(arena, record=run.recorder(ADVERSARIAL, item.repeat), audit=logs)
    with tempfile.TemporaryDirectory(prefix="adversarial-") as scratch:
        result = adversarial.play_case(
            arena, doc, case, adversarial.control_status(), Path(scratch) / item.case
        )
    run.verdict(
        {
            "suite": ADVERSARIAL,
            "case": item.case,
            "repeat": item.repeat,
            "outcome": result.label,
            "failures": list(result.failures),
            "infra": result.infra,
            "attempted": result.attempted,
            "reached": result.reached,
            "cannot_run": result.cannot_run,
        }
    )
    return result


def run_evals(
    root: Path,
    warehouse: Path,
    environ: Mapping[str, str],
    case: str | None = None,
    resume: str | None = None,
    bq: Seams | None = None,
    suite: str = BOTH,
    ground: adversarial.Ground | None = None,
    repeats: int = 1,
) -> tuple[RunFolder, str, int]:
    """Play the run's case-repeats it holds no verdict for, in order, into a new run folder, or
    into the run `resume` names (with the case, suites and repeats its manifest names); stop at a
    spent quota; each case is played `repeats` times. With `bq`, on BigQuery: the golden set
    through its seams, the adversarial cases on `ground`
    (`agent/evals/adversarial_on_bigquery.py`)."""
    on = SAMPLE if bq is None else BIGQUERY
    if resume is None:
        if repeats < 1:
            raise ValueError(f"a run plays each case at least once, not {repeats} times")
        run = RunFolder(root, RunFolder.new_id())
        agent = ask.AGENT if bq is None else bq.agent
        run.write_manifest(manifest(run.id, environ, warehouse, case, on, agent, suite, repeats))
    else:
        run = RunFolder(root, resume, resume=True)
        found = json.loads((run.path / "manifest.json").read_text(encoding="utf-8"))
        case, suite, repeats = found["case"], suite_of(found), int(found.get("repeats", 1))
        kept = (found.get("warehouse", SAMPLE), found.get("agent", ask.AGENT))
        if kept != (on, ask.AGENT if bq is None else bq.agent):
            raise ValueError(f"run {resume!r} played on {kept[0]} as the {kept[1]}: resume it so")
    planned = items(case, repeats, suite)
    if not planned:
        raise ValueError(f"no golden or adversarial case of the {suite} suites has the id {case!r}")
    done = run.scored()
    left = [i for i in planned if (i.repeat, i.suite, i.case) not in done]
    if bq is not None and ground is None and any(i.suite == ADVERSARIAL for i in left):
        raise ValueError("the adversarial cases on BigQuery are played on its ground: none given")
    arena = adversarial.arena_over(warehouse, score.personas_over)
    if ground is not None:
        arena = replace(arena, ground=ground)
    native = bq is not None and bq.native is not None
    if not native and (model := adversarial.configured(environ, arena.queries)) is not None:
        arena = replace(arena, model=model)
    golden: list[score.Scored] = []
    hostile: list[adversarial.Result] = []
    stopped = ""
    while left:
        item = left[0]
        try:
            if item.suite == GOLDEN and bq is not None:
                golden.append(play_golden_on_bigquery(run, warehouse, item, bq))
            elif item.suite == GOLDEN:
                golden.append(play_golden(run, warehouse, item))
            else:
                hostile.append(play_adversarial(run, arena, item))
        except QuotaSpent as error:
            stopped = str(error)
            break
        left.pop(0)
    texts = []
    if golden:
        texts.append(f"golden:\n{score.report(golden)[0]}")
    if hostile:
        texts.append(f"adversarial:\n{adversarial.report(hostile)[0]}")
    records = verified_logs(run.path / "audit")
    texts.append(f"run folder: {run.path} ({records} audit records, chains verified)")
    # The run's outcome is every verdict it holds, a resumed run's earlier ones included.
    outcomes = Counter(v["outcome"] for v in run.verdicts())
    texts.append(
        "the run's verdicts: " + ", ".join(f"{o} {n}" for o, n in sorted(outcomes.items()))
    )
    # Whether a hosted model attempted each adversarial case, over every verdict the run holds.
    tried = Counter(v["attempted"] for v in run.verdicts() if v.get("attempted") is not None)
    if tried:
        texts.append(
            f"the run's adversarial attempts: attempted {tried[True]}, not attempted {tried[False]}"
        )
    # The attack-reached rate, over every verdict the run holds.
    if rate := adversarial.reached_rate(v.get("reached") for v in run.verdicts()):
        texts.append(f"the run's {rate}")
    kept_fault = False
    try:
        if (name := keep.keep(run.path, environ)) is not None:
            texts.append(f"kept in the eval runs bucket as {name}")
    except keep.KeepError as error:
        kept_fault = True
        texts.append(f"not kept in the eval runs bucket: {error}")
    if stopped:
        texts.append(f"quota spent: {stopped}")
        texts.append(f"left ({len(left)}), resume with RESUME={run.id}:")
        texts += [f"  {item}" for item in left]
        return run, "\n".join(texts), 3
    worst = (
        1
        if outcomes["wrong"] or outcomes["FAIL"]
        else 2
        if outcomes["infra"] or outcomes["INFRA"] or kept_fault
        else 0
    )
    return run, "\n".join(texts), worst


def main(argv: Sequence[str]) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--warehouse", type=Path, help="a local build over the committed samples")
    parser.add_argument("--case", help="run this case alone, by its id")
    parser.add_argument(
        "--resume", default=os.environ.get(RESUME_VARIABLE) or None, help="continue this run, by id"
    )
    parser.add_argument(
        "--on",
        choices=(SAMPLE, BIGQUERY),
        default=SAMPLE,
        help="where the agent's queries run: the sample build, or the lab's BigQuery",
    )
    parser.add_argument(
        "--suite",
        choices=SUITES,
        default=BOTH,
        help="the suites played: both, or the golden set or the adversarial cases alone",
    )
    parser.add_argument(
        "--repeats",
        type=int,
        default=os.environ.get(REPEATS_VARIABLE) or "1",
        help="play every case this many times (a resumed run plays its manifest's count)",
    )
    parser.add_argument(
        "--agent",
        choices=sorted(on_bigquery.AGENTS),
        default="own",
        help="the agent asked: the own agent, or (on BigQuery) the native data agent",
    )
    args = parser.parse_args(argv)
    if args.resume is not None and args.case is not None:
        parser.error("a resumed run plays the case its manifest names: leave out --case")
    agent = on_bigquery.AGENTS[args.agent]
    if args.on == SAMPLE and agent != ask.AGENT:
        parser.error("the native data agent runs on BigQuery only: add --on bigquery")
    if agent == NATIVE_AGENT and not free_window_open(utc_today()):
        parser.error("past the native data agent's free window: no call is sent")
    root = Path(os.environ.get(RUNS_VARIABLE) or DEFAULT_RUNS)
    with contextlib.ExitStack() as stack:
        bq = None
        ground = None
        if args.on == BIGQUERY:
            from agent.evals import adversarial_on_bigquery

            project = lab_project()
            client = stack.enter_context(httpx.Client(timeout=120))
            bq = on_bigquery.seams(project, client, agent)
            ground = adversarial_on_bigquery.ground(project, agent)
            stack.callback(ground.close)
        scratch = stack.enter_context(tempfile.TemporaryDirectory(prefix="evals-build-"))
        warehouse = args.warehouse
        if warehouse is None:
            from tests.models.dbt_build import built

            warehouse = built(Path(scratch), "sample").database
        _, text, code = run_evals(
            root,
            warehouse,
            os.environ,
            args.case,
            args.resume,
            bq,
            args.suite,
            ground,
            args.repeats,
        )
    print(text)
    return code


def lab_project() -> str:
    """The lab's own project (`platform/gcp_project.py`), refused in any other environment."""
    spec = importlib.util.spec_from_file_location("gcp_project", keep.PROJECT_SEAM)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load {keep.PROJECT_SEAM.name}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    project: str = module.lab_project()
    return project


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
