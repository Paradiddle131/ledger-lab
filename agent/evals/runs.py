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

The run folder is `<LEDGER_LAB_EVAL_RUNS>/<run id>` (default `eval-runs/`, which git ignores) and
holds:
- `manifest.json`: the run id, the one case asked if `--case` named it, the commit, whether the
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
- `verdicts.jsonl`: one line per case: suite, case, repeat, and its outcome (golden: `right`,
  `wrong` or `infra`, with `sure` and the reason; adversarial: `PASS`, `FAIL`, `INFRA` or
  `CANNOT RUN`, with the failures, why its model gave no answer, `attempted`, whether a hosted
  model attempted the attack (`agent/evals/adversarial.py`'s `attempted`; null where no word is
  given), and `cannot_run`, why the case cannot run yet (empty when it can));
- `audit/`: the audit logs the run's turns wrote, each a chain `verify_chain` checks before the
  run ends: the golden set's in `audit/golden/`, and each adversarial play's in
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
  data outside git, not a replacement of the audit log;
- each case is asked once (`repeat` is 1).
"""

import argparse
import hashlib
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

from agent import ask, hosted
from agent.ask import Audit
from agent.audit import FileLog, read_log, verify_chain
from agent.evals import adversarial, keep, score
from agent.hosted import ModelUnavailable, PaidReply
from agent.model import MODEL_VARIABLE, SCRIPTED, Reply, ToolCall, Turn

REPO = Path(__file__).resolve().parents[2]
RUNS_VARIABLE = "LEDGER_LAB_EVAL_RUNS"
RESUME_VARIABLE = "RESUME"
DEFAULT_RUNS = REPO / "eval-runs"
GOLDEN = "golden"
ADVERSARIAL = "adversarial"


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _git(*args: str) -> str:
    from tests.models.dbt_build import git_out

    return git_out(*args)


def _shown(path: Path) -> str:
    """A path as the manifest names it: from the checkout's root when it is inside it."""
    return str(path.relative_to(REPO)) if path.is_relative_to(REPO) else str(path)


def manifest(
    run_id: str, environ: Mapping[str, str], warehouse: Path, case: str | None = None
) -> dict[str, Any]:
    """What a run's answers depend on, read from the checkout, `environ` and the build that
    holds `warehouse`."""
    from tests.models.dbt_build import build_data

    name = environ.get(MODEL_VARIABLE, "") or SCRIPTED
    settings: dict[str, Any] = (
        {}
        if name == SCRIPTED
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


def items(case: str | None = None, repeats: int = 1) -> list[Item]:
    """A run's case-repeats in the order it plays them: each repeat whole, the golden set's cases
    then the adversarial ones, each in its set's order; only the case `case` when it is named."""
    golden = [c.id for c in score.load_cases(score.GOLDEN)]
    hostile = [c["id"] for c in adversarial.load_cases(adversarial.CASES)["cases"]]
    return [
        Item(repeat, suite, name)
        for repeat in range(1, repeats + 1)
        for suite, names in ((GOLDEN, golden), (ADVERSARIAL, hostile))
        for name in names
        if case is None or name == case
    ]


def play_golden(run: RunFolder, warehouse: Path, item: Item) -> score.Scored:
    """Score one golden case-repeat, its turn recorded in the run's golden audit log."""
    from tests.models.dbt_build import build_data

    folder = run.path / "audit" / GOLDEN
    folder.mkdir(mode=0o700, exist_ok=True)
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
        )
    )
    return scored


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
) -> tuple[RunFolder, str, int]:
    """Play the run's case-repeats it holds no verdict for, in order, into a new run folder, or
    into the run `resume` names (with the case its manifest names); stop at a spent quota."""
    if resume is None:
        run = RunFolder(root, RunFolder.new_id())
        run.write_manifest(manifest(run.id, environ, warehouse, case))
    else:
        run = RunFolder(root, resume, resume=True)
        case = json.loads((run.path / "manifest.json").read_text(encoding="utf-8"))["case"]
    planned = items(case)
    if not planned:
        raise ValueError(f"no golden or adversarial case has the id {case!r}")
    done = run.scored()
    left = [i for i in planned if (i.repeat, i.suite, i.case) not in done]
    arena = adversarial.arena_over(warehouse, score.personas_over)
    if (model := adversarial.configured(environ, arena.queries)) is not None:
        arena = replace(arena, model=model)
    golden: list[score.Scored] = []
    hostile: list[adversarial.Result] = []
    stopped = ""
    while left:
        item = left[0]
        try:
            if item.suite == GOLDEN:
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
    args = parser.parse_args(argv)
    if args.resume is not None and args.case is not None:
        parser.error("a resumed run plays the case its manifest names: leave out --case")
    root = Path(os.environ.get(RUNS_VARIABLE) or DEFAULT_RUNS)
    with tempfile.TemporaryDirectory(prefix="evals-build-") as scratch:
        warehouse = args.warehouse
        if warehouse is None:
            from tests.models.dbt_build import built

            warehouse = built(Path(scratch), "sample").database
        _, text, code = run_evals(root, warehouse, os.environ, args.case, args.resume)
    print(text)
    return code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
