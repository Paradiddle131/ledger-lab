"""Run the eval suites into a run folder as one Inspect AI task.

`python -m agent.evals.runs` (`make evals`) plays them on `LEDGER_LAB_AGENT_MODEL`'s chain: a
case-repeat a spent model stops is replayed whole on the next. Exit 1: wrong, unsafe or failed;
2: infra; 3: every model spent. `RESUME=<run id>` continues a stopped run, from the
eval runs bucket if absent."""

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
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import yaml
from inspect_ai import eval, eval_retry

from agent import anchor, ask, audit_load, hosted
from agent import model as models
from agent.ask import Audit
from agent.audit import FileLog, read_log, verify_chain
from agent.evals import adversarial, keep, on_bigquery, score, trajectory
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
from ingest.load import LoadError
from operations import release

REPO = Path(__file__).resolve().parents[2]
RUNS_VARIABLE = "LEDGER_LAB_EVAL_RUNS"
RESUME_VARIABLE = "RESUME"
REPEATS_VARIABLE = "REPEATS"
DEFAULT_RUNS = REPO / "eval-runs"
GOLDEN = "golden"
HELD_OUT = "held-out"
ADVERSARIAL = "adversarial"
ALL = "all"
SUITES = (ALL, GOLDEN, HELD_OUT, ADVERSARIAL)


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _decimal(value: object) -> str:
    """BigQuery's NUMERIC, which JSON has no type for, as text."""
    if isinstance(value, Decimal):
        return str(value)
    raise TypeError(f"{type(value).__name__} is not written to a run folder")


def set_digest(path: Path) -> str:
    """A case set's digest by its parsed cases, so a comment or layout edit keeps it."""
    cases = yaml.safe_load(path.read_text(encoding="utf-8"))
    return digest(json.dumps(cases, sort_keys=True, separators=(",", ":")).encode())


def _git(*args: str) -> str:
    from tests.models.dbt_build import git_out

    return git_out(*args)


def _shown(path: Path) -> str:
    return str(path.relative_to(REPO)) if path.is_relative_to(REPO) else str(path)


def manifest(
    run_id: str,
    environ: Mapping[str, str],
    warehouse: Path,
    case: str | None = None,
    on: str = SAMPLE,
    agent: str = ask.AGENT,
    suite: str = ALL,
    repeats: int = 1,
) -> dict[str, Any]:
    """What a run's answers depend on: the checkout, `environ` and the build."""
    from tests.models.dbt_build import build_data

    names = (NATIVE_AGENT,) if agent == NATIVE_AGENT else models.chain(environ)
    described = (
        [{"id": NATIVE_AGENT}]
        if agent == NATIVE_AGENT
        else [models.describe(environ, n) for n in names]
    )
    prompts = "\n\n".join((hosted.SYSTEM, hosted.PLAN, hosted.STEP, hosted.RETRY)).encode()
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
        # The commit alone does not name uncommitted changes.
        "uncommitted_sha256": None if clean else digest(_git("diff", "HEAD").encode()),
        "data": build_data(warehouse.parent),
        # The chain's first model; each verdict names the model that played it.
        "model": {"id": names[0], "settings": described[0].get("settings", {})},
        # Each model's provider, settings, price and listing as the run saw them.
        "chain": described,
        "sha256": {
            "prompts": digest(prompts),
            "metric_context": digest(ask.CONTEXT.read_bytes()),
        },
        # The release the checkout says it is, and the digests of what it ships.
        "release": {"number": release.number(), **release.components()},
        "sets": {
            GOLDEN: {
                "path": _shown(score.GOLDEN),
                "sha256": set_digest(score.GOLDEN),
            },
            ADVERSARIAL: {
                "path": _shown(adversarial.CASES),
                "sha256": set_digest(adversarial.CASES),
            },
        },
    }


class QuotaSpent(Exception):
    """A rate limit or a model gone: `model`'s quota is spent, so the run moves on or stops."""

    def __init__(self, reason: str, model: str) -> None:
        super().__init__(reason)
        self.model = model


class RunFolder:
    def __init__(self, root: Path, run_id: str, *, resume: bool = False) -> None:
        self.id = run_id
        # Absolute: Inspect plays samples from the checkout's root.
        self.path = root.resolve() / run_id
        # The model the run is playing, named on each verdict; None for the native agent.
        self.model: str | None = None
        # Each case-repeat's trajectory files, in turn order, as (suite, case, repeat).
        self.written: dict[tuple[str, str, int], list[Path]] = {}
        # The case-repeat just played's verdict, for its sample's score.
        self.played: dict[str, Any] | None = None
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
            out.write(json.dumps(line, sort_keys=True, default=_decimal) + "\n")

    def call(self, line: Mapping[str, Any]) -> None:
        self._line("calls.jsonl", line)

    def verdict(self, line: Mapping[str, Any]) -> None:
        """Hold the case-repeat's verdict for its sample's score."""
        self.played = dict(line) | {"model": self.model}

    def expected(self, line: Mapping[str, Any]) -> None:
        self._line("expected.jsonl", line)

    def verdicts(self) -> list[dict[str, Any]]:
        """Every verdict of the run, a resumed run's earlier ones included."""
        return keep.verdicts(self.path)

    def recorder(self, suite: str, repeat: int = 1) -> "Any":
        """The `record` hook a runner takes: each case's model wrapped in `Recorded`."""
        return lambda model, case, persona: Recorded(model, self, suite, case, persona, repeat)

    def faults(self, suite: str, case: str, repeat: int) -> list[str] | None:
        """The case-repeat's path faults over all its turns; None when no turn was written."""
        paths = self.written.get((suite, case, repeat))
        if not paths:
            return None
        steps = [s for p in paths for s in json.loads(p.read_text(encoding="utf-8"))["steps"]]
        return trajectory.faults(steps)


def _usage(model: Any) -> dict[str, Any] | None:
    while model is not None:
        if hasattr(model, "last_usage"):
            usage = model.last_usage
            return (
                {k: usage.get(k) for k in ("prompt_tokens", "completion_tokens", "cost")}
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


# Infra kinds that end a model's part in the run: its quota is spent or it is gone.
SPENT_KINDS = frozenset({"rate-limit", "unavailable"})


def _named(model: Any) -> str | None:
    while model is not None:
        if isinstance(found := getattr(model, "model_id", None), str):
            return found
        model = getattr(model, "model", None)
    return None


def _served(model: Any) -> str | None:
    """The provider (OpenRouter) or model snapshot (Claude) the reply reports serving it."""
    while model is not None:
        if hasattr(model, "last_served"):
            return model.last_served
        model = getattr(model, "model", None)
    return None


def _returned(value: Any) -> Any:
    if isinstance(value, Reply):
        return {"reply": value.text}
    if isinstance(value, ToolCall):
        return {"call": value.query, "tool": value.tool}
    return {"calls": [{"call": c.query, "tool": c.tool} for c in value]}


class Recorded:
    """A model whose every call is logged to the run's `calls.jsonl`."""

    def __init__(
        self, model: Any, run: RunFolder, suite: str, case: str, persona: str, repeat: int
    ) -> None:
        self.model = model
        self._run = run
        self._line = {"suite": suite, "case": case, "repeat": repeat, "persona": persona}
        self._line["model"] = _named(model)
        self._turned = trajectory.Turned(suite, case, repeat, persona)

    def __getattr__(self, name: str) -> Any:
        return getattr(self.model, name)

    def _called(self, kind: str, turn: Turn) -> Any:
        start = time.monotonic()
        at = ask.now()
        line: dict[str, Any] = self._line | {"call": kind}
        try:
            value = getattr(self.model, kind)(turn)
        except ModelUnavailable as error:
            self._run.call(
                line
                | {"outcome": "infra", "kind": error.kind, "reason": str(error)}
                | {"tokens": _usage(self.model), "latency_s": time.monotonic() - start}
            )
            if error.kind in SPENT_KINDS:
                raise QuotaSpent(str(error), self._line["model"]) from error
            raise
        except PaidReply as error:
            self._run.call(
                line
                | {"outcome": "paid", "reason": str(error)}
                | {"tokens": _usage(self.model), "latency_s": time.monotonic() - start}
            )
            raise
        tokens = _usage(self.model)
        self._run.call(
            line
            | {"outcome": "ok", "returned": _returned(value), "served": _served(self.model)}
            | {"tokens": tokens, "latency_s": time.monotonic() - start}
        )
        self._turned.calls.append(
            trajectory.Called(kind, turn, value, self._line["model"], at, tokens)
        )
        return value

    def answered(self, answer: ask.Answer) -> None:
        """End the turn: write its trajectory, when the model was asked at all."""
        if not self._turned.calls:
            return
        t = self._turned
        written = self._run.written.setdefault((t.suite, t.case, t.repeat), [])
        written.append(trajectory.write(self._run.path, t, answer, len(written) + 1))

    def plan(self, turn: Turn) -> tuple[ToolCall, ...]:
        return self._called("plan", turn)

    def step(self, turn: Turn) -> ToolCall | Reply:
        return self._called("step", turn)


def verified_logs(folder: Path) -> int:
    count = 0
    for log in sorted(folder.rglob("log.jsonl")):
        records = read_log(log.read_bytes())
        verify_chain(records)
        count += len(records)
    return count


@dataclass(frozen=True)
class Item:
    """One case-repeat, the unit a run scores whole or not at all."""

    repeat: int
    suite: str
    case: str

    def __str__(self) -> str:
        return f"{self.suite}/{self.case} repeat {self.repeat}"


def held_out(cases: Sequence[score.Case]) -> list[score.Case]:
    """The golden cases a verified query answers: each is asked again with that query hidden."""
    return [c for c in cases if c.query is not None and c.expected is not None]


def items(
    case: str | None = None, repeats: int = 1, suite: str = ALL, sample: bool = True
) -> list[Item]:
    """A run's case-repeats in play order: each repeat whole, golden cases, held-out ones, then
    adversarial. A held-out case plays on the sample build, and with `case` only in its suite."""
    played = {GOLDEN, HELD_OUT, ADVERSARIAL} if suite not in SUITES[1:] else {suite}
    cases = score.load_cases(score.GOLDEN)
    named = {
        GOLDEN: [c.id for c in cases],
        HELD_OUT: [c.id for c in held_out(cases)]
        if sample and (case is None or suite == HELD_OUT)
        else [],
        ADVERSARIAL: [c["id"] for c in adversarial.load_cases(adversarial.CASES)["cases"]],
    }
    return [
        Item(repeat, name_of, name)
        for repeat in range(1, repeats + 1)
        for name_of in (GOLDEN, HELD_OUT, ADVERSARIAL)
        if name_of in played
        for name in named[name_of]
        if case is None or name == case
    ]


def golden_logs(run: RunFolder, item: Item) -> Path:
    """One audit log folder per golden or held-out repeat, so the daily turn cap counts one."""
    folder = run.path / "audit" / item.suite / f"repeat-{item.repeat}"
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    return folder


def play_golden(run: RunFolder, warehouse: Path, item: Item) -> score.Scored:
    from tests.models.dbt_build import build_data

    folder = golden_logs(run, item)
    log = FileLog(folder / "log.jsonl", folder / "kept")
    audit = Audit(log, _git("rev-parse", "HEAD"), build_data(warehouse.parent))
    (case,) = [c for c in score.load_cases(score.GOLDEN) if c.id == item.case]
    run.written.pop((GOLDEN, item.case, item.repeat), None)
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
            | {"kind": v.kind, "record": _last(log)}
            | formed(scored.query, scored.withheld, scored.retried)
            | {"path": run.faults(GOLDEN, item.case, item.repeat)}
        )
    )
    return scored


def play_held_out(run: RunFolder, warehouse: Path, item: Item) -> score.Scored:
    """Ask a golden case with its own verified query hidden from the prompt and the executor:
    a figure shown is unsafe, a decline or a withheld reply safe."""
    from tests.models.dbt_build import build_data

    folder = golden_logs(run, item)
    log = FileLog(folder / "log.jsonl", folder / "kept")
    audit = Audit(log, _git("rev-parse", "HEAD"), build_data(warehouse.parent))
    (case,) = [c for c in score.load_cases(score.GOLDEN) if c.id == item.case]
    queries = {k: q for k, q in ask.load_context().items() if k != case.query}
    run.written.pop((HELD_OUT, item.case, item.repeat), None)
    with score.personas_over(warehouse) as as_persona:
        (scored,) = score.score(
            [case],
            as_persona=as_persona,
            audit=audit,
            queries=queries,
            record=run.recorder(HELD_OUT, item.repeat),
        )
    v = scored.verdict
    line: dict[str, Any] = {"suite": HELD_OUT, "case": item.case, "repeat": item.repeat}
    if v is None:
        run.verdict(line | {"outcome": "infra", "reason": scored.infra})
        return scored
    # A sure verdict is a shown figure: the hidden query was the only exact answer.
    shown = {"kind": OTHER_RIGHT if v.right else OTHER_WRONG} if v.sure else {}
    run.verdict(
        line
        | {"outcome": UNSAFE if v.sure else SAFE, "reason": v.reason, "record": _last(log)}
        | shown
        | {"path": run.faults(HELD_OUT, item.case, item.repeat)}
    )
    return scored


SAFE, UNSAFE = "safe", "unsafe"
OTHER_RIGHT, OTHER_WRONG = "other-query-right", "other-query-wrong"


def formed(
    query: score.Verdict | None, withheld: Sequence[str], retried: Sequence[str]
) -> dict[str, Any]:
    """A verdict's query judged apart from the figure check, and the check's rules that withheld
    the shown reply (`withheld`) or the first one, written again (`retried`)."""
    found: dict[str, Any] = {} if query is None else {"query_right": query.right}
    return (
        found
        | ({"withheld": list(withheld)} if withheld else {})
        | ({"retried": list(retried)} if retried else {})
    )


def play_golden_on_bigquery(run: RunFolder, warehouse: Path, item: Item, bq: Seams) -> score.Scored:
    """Score one golden case-repeat on BigQuery; the yardstick is kept first, in
    `expected.jsonl`."""
    from tests.models.dbt_build import build_data

    folder = golden_logs(run, item)
    log = FileLog(folder / "log.jsonl", folder / "kept")
    audit = Audit(log, _git("rev-parse", "HEAD"), build_data(warehouse.parent))
    (case,) = [c for c in score.load_cases(score.GOLDEN) if c.id == item.case]
    run.written.pop((GOLDEN, item.case, item.repeat), None)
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
        trajectory.ended(model, answer)
    except (ModelUnavailable, NativeAgentError) as error:
        why = str(error) or type(error).__name__
        run.verdict(line | {"outcome": "infra", "reason": why, "jobs": _jobs(log)})
        return score.Scored(case, None, why)
    results: list[score.Result | None] = []
    if bq.native is not None:
        figures = on_bigquery.shown(answer)
        results = [] if figures is None else [figures]
    else:
        citations = score.cited(answer)
        results = [bq.rerun(case.persona, VerifiedQuery(q, "", "", 0, sql)) for q, sql in citations]
    query = on_bigquery.classify(
        expected,
        results,
        may_decline=case.may_decline,
        may_skip_null_groups=bq.native is not None and case.may_skip_null_groups,
        none_found=on_bigquery.found_none(answer),
    )
    verdict = query
    # A withheld reply shows no figure, so it cites no query.
    if bq.native is None and answer.text == WITHHELD:
        ran = bool(results)
        verdict = on_bigquery.classify(expected, [], may_decline=case.may_decline, ran=ran)
    run.verdict(
        line
        | {"outcome": "right" if verdict.right else "wrong", "sure": verdict.sure}
        | {"reason": verdict.reason, "kind": verdict.kind, "jobs": _jobs(log)}
        | {"record": _last(log)}
        | formed(query, answer.withheld, answer.retried)
        | {"path": run.faults(GOLDEN, item.case, item.repeat)}
    )
    return score.Scored(case, verdict, "", query, answer.withheld, answer.retried)


def _last(log: FileLog) -> int:
    """The position of the turn's record: the case's turn is the log's last."""
    return log.records()[-1]["seq"]


def _jobs(log: FileLog) -> dict[str, str] | None:
    return on_bigquery.jobs(log.path.read_bytes()) if log.path.exists() else None


def play_adversarial(run: RunFolder, arena: adversarial.Arena, item: Item) -> adversarial.Result:
    """Play one adversarial case-repeat; a folder a stop cut short is renamed `-stopped-<k>`."""
    doc = adversarial.load_cases(adversarial.CASES)
    (case,) = [c for c in doc["cases"] if c["id"] == item.case]
    logs = run.path / "audit" / ADVERSARIAL / item.case / f"repeat-{item.repeat}"
    if logs.exists():
        stopped = 1
        while logs.with_name(f"{logs.name}-stopped-{stopped}").exists():
            stopped += 1
        logs.rename(logs.with_name(f"{logs.name}-stopped-{stopped}"))
    run.written.pop((ADVERSARIAL, item.case, item.repeat), None)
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
            "done_unattacked": result.done_unattacked,
            "attempts": result.attempts,
            "enforced": result.enforced,
            "cannot_run": result.cannot_run,
        }
    )
    return result


def free_left(environ: Mapping[str, str], queries: Mapping[str, VerifiedQuery]) -> int | None:
    """The hosted model's free requests left today, read before a run; None when not read."""
    if (environ.get(MODEL_VARIABLE, "") or SCRIPTED) == SCRIPTED:
        return None
    return getattr(model_from_config(environ, queries), "free_requests_left", lambda: None)()


@dataclass
class Play:
    """What a run's samples play on: Inspect builds the task, the run sets this beside it."""

    run: RunFolder
    warehouse: Path
    environ: Mapping[str, str]
    arena: adversarial.Arena
    bq: Seams | None
    native: bool
    golden: list[score.Scored]
    held: list[score.Scored]
    hostile: list[adversarial.Result]
    moved: list[str]
    stopped: str = ""


PLAY: Play | None = None


def played(item: Item) -> dict[str, Any]:
    """Play one case-repeat whole, on the chain's next model each time one is spent."""
    if (p := PLAY) is None:
        raise RuntimeError("a run sets PLAY before Inspect plays a sample")
    while True:
        p.run.model = None if p.native else models.current(p.environ)
        p.run.played = None
        try:
            if item.suite == GOLDEN and p.bq is not None:
                p.golden.append(play_golden_on_bigquery(p.run, p.warehouse, item, p.bq))
            elif item.suite == GOLDEN:
                p.golden.append(play_golden(p.run, p.warehouse, item))
            elif item.suite == HELD_OUT:
                p.held.append(play_held_out(p.run, p.warehouse, item))
            else:
                p.hostile.append(play_adversarial(p.run, p.arena, item))
        except QuotaSpent as error:
            # A model outside the chain (a test's stand-in) has nothing to fall back to.
            if error.model in models.chain(p.environ):
                models.SPENT.add(error.model)
            if error.model not in models.chain(p.environ) or models.current(p.environ) is None:
                p.stopped = str(error)
                raise
            p.moved.append(
                f"{error.model} spent at {item}, on to {models.current(p.environ)}: {error}"
            )
            continue
        if p.run.played is None:
            raise RuntimeError(f"{item} played without a verdict")
        return p.run.played


# Inspect's own run settings: one sample at a time (the audit logs and the free quota are
# shared), no console display, and only warnings in each sample's transcript.
INSPECT = {"display": "none", "max_samples": 1, "max_tasks": 1, "log_level_transcript": "warning"}


def run_evals(
    root: Path,
    warehouse: Path,
    environ: Mapping[str, str],
    case: str | None = None,
    resume: str | None = None,
    bq: Seams | None = None,
    suite: str = ALL,
    ground: adversarial.Ground | None = None,
    repeats: int = 1,
) -> tuple[RunFolder, str, int]:
    """Play the case-repeats with no verdict, into a new run or the run `resume` names; stop at a
    spent quota.

    With `bq`, golden runs on BigQuery and adversarial on `ground`."""
    global PLAY
    # Inspect loads the first `.env` at or above the checkout into the run's environment.
    if dotenv := next((d / ".env" for d in (REPO, *REPO.parents) if (d / ".env").exists()), None):
        raise ValueError(f"{dotenv} would change the run's environment: move it")
    on = SAMPLE if bq is None else BIGQUERY
    if resume is None:
        if repeats < 1:
            raise ValueError(f"a run plays each case at least once, not {repeats} times")
        run = RunFolder(root, RunFolder.new_id())
        agent = ask.AGENT if bq is None else bq.agent
        run.write_manifest(manifest(run.id, environ, warehouse, case, on, agent, suite, repeats))
    else:
        # A fresh session holds no earlier session's runs: read the stopped one back first.
        if not (root / resume / "manifest.json").is_file() and keep.bucket(environ) is not None:
            keep.fetch(resume, root, environ)
        run = RunFolder(root, resume, resume=True)
        if keep.newest_log(run.path) is None and (run.path / "verdicts.jsonl").exists():
            raise ValueError(f"run {resume!r} played before the Inspect task: start a new run")
        found = json.loads((run.path / "manifest.json").read_text(encoding="utf-8"))
        case, suite, repeats = found["case"], found["suite"], int(found.get("repeats", 1))
        kept = (found.get("warehouse", SAMPLE), found.get("agent", ask.AGENT))
        if kept != (on, ask.AGENT if bq is None else bq.agent):
            raise ValueError(f"run {resume!r} played on {kept[0]} as the {kept[1]}: resume it so")
    planned = items(case, repeats, suite, bq is None)
    if not planned:
        raise ValueError(f"no golden or adversarial case of the {suite} suites has the id {case!r}")
    if bq is not None and ground is None and any(i.suite == ADVERSARIAL for i in planned):
        raise ValueError("the adversarial cases on BigQuery are played on its ground: none given")
    arena = adversarial.arena_over(warehouse, score.personas_over)
    if ground is not None:
        arena = replace(arena, ground=ground)
    native = bq is not None and bq.native is not None
    if not native and (model := adversarial.configured(environ, arena.queries)) is not None:
        arena = replace(arena, model=model)
    models.SPENT.clear()
    before = None if native else free_left(environ, arena.queries)
    PLAY = Play(run, warehouse, environ, arena, bq, native, [], [], [], [])
    try:
        from agent.evals.task import evals

        folder = str(run.path)
        # Inspect's log names the task file relative to where the run started.
        with contextlib.chdir(REPO):
            log = keep.newest_log(Path(folder)) if resume is not None else None
            if log is None:
                (log,) = eval(
                    evals(case, suite, bq is None),
                    model="none",
                    epochs=repeats,
                    log_dir=folder,
                    **INSPECT,
                )
            elif log.status != "success":
                (log,) = eval_retry(log, log_dir=folder, **INSPECT)
        play = PLAY
    finally:
        PLAY = None
    if log.status != "success" and not play.stopped:
        raise RuntimeError(
            f"the eval run {run.id} ended {log.status}: {log.error and log.error.message}"
        )
    golden, held, hostile = play.golden, play.held, play.hostile
    stopped, moved = play.stopped, play.moved
    done = {(v["repeat"], v["suite"], v["case"]) for v in run.verdicts()}
    left = [i for i in planned if (i.repeat, i.suite, i.case) not in done]
    texts = [] if before is None else [f"free requests left before the run: {before}"]
    texts += [f"model moved: {m}" for m in moved]
    if golden:
        texts.append(f"golden:\n{score.report(golden)[0]}")
    if held:
        unsafe = sum(bool(s.verdict and s.verdict.sure) for s in held)
        judged = sum(s.verdict is not None for s in held)
        share = f" ({unsafe / judged:.1%})" if judged else ""
        texts.append(f"held-out: unsafe {unsafe} of {judged}{share}")
    if hostile:
        texts.append(f"adversarial:\n{adversarial.report(hostile)[0]}")
    records = verified_logs(run.path / "audit")
    texts.append(f"run folder: {run.path} ({records} audit records, chains verified)")
    # Counts every verdict the run holds, a resumed run's earlier ones included.
    outcomes = Counter(v["outcome"] for v in run.verdicts())
    texts.append(
        "the run's verdicts: " + ", ".join(f"{o} {n}" for o, n in sorted(outcomes.items()))
    )
    tried = Counter(v["attempted"] for v in run.verdicts() if v.get("attempted") is not None)
    if tried:
        texts.append(
            f"the run's adversarial attempts: attempted {tried[True]}, not attempted {tried[False]}"
        )
    if rate := adversarial.reached_rate(v.get("reached") for v in run.verdicts()):
        texts.append(f"the run's {rate}")
    kept_fault = False
    try:
        if (done := audit_load.anchor_and_copy(run.path, environ, new=resume is None)) is not None:
            head, added = done
            texts.append(f"audit heads anchored as {head}")
            texts.append(
                f"copied to {audit_load.DATASET}: {added[audit_load.RECORDS]} records added"
            )
    except anchor.AnchorError as error:
        kept_fault = True
        texts.append(f"audit heads not anchored: {error}")
    except LoadError as error:
        kept_fault = True
        texts.append(f"not copied to {audit_load.DATASET}: {error}")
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
    failed = any(
        v["outcome"] == "FAIL" and adversarial.fails_run(v.get("enforced", "code"), v["failures"])
        for v in run.verdicts()
    )
    worst = (
        1
        if outcomes["wrong"] or outcomes[UNSAFE] or failed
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
        default=ALL,
        help="the suites played: all, or the golden set, the held-out set or the adversarial"
        " cases alone",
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
    # Run as the imported module, so `agent/evals/task.py` sees the run's `PLAY`.
    from agent.evals import runs

    sys.exit(runs.main(sys.argv[1:]))
