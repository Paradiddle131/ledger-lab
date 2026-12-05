"""Run both eval suites once and keep a record of the run in a run folder.

`python -m agent.evals.runs [--warehouse <sample build>]` (`make evals`) runs the golden set
(`agent/evals/score.py`) and the adversarial suite (`agent/evals/adversarial.py`) on the model
`LEDGER_LAB_AGENT_MODEL` names (the scripted one when it is unset), prints each suite's report and
the run folder's path, and exits with the worse of the two suites' codes (1 a wrong or failed
case, else 2 an infra one). Without `--warehouse` it builds the committed samples first.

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
  `wrong` or `infra`, with `sure` and the reason; adversarial: `PASS`, `FAIL` or `INFRA`, with
  the failures and why its model gave no answer);
- `audit/`: the audit logs the run's turns wrote, the golden set's in `audit/golden/` and each
  adversarial play's in `audit/adversarial/<case>/<play>/`, each a chain `verify_chain` checks
  before the run ends.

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
import shutil
import sys
import tempfile
import time
from collections.abc import Mapping, Sequence
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from agent import ask, hosted
from agent.ask import Audit
from agent.audit import FileLog, read_log, verify_chain
from agent.evals import adversarial, score
from agent.hosted import ModelUnavailable, PaidReply
from agent.model import MODEL_VARIABLE, SCRIPTED, Reply, ToolCall, Turn

REPO = Path(__file__).resolve().parents[2]
RUNS_VARIABLE = "LEDGER_LAB_EVAL_RUNS"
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


class RunFolder:
    """One run's folder: its manifest, and its call and verdict lines, appended as they come."""

    def __init__(self, root: Path, run_id: str) -> None:
        self.id = run_id
        self.path = root / run_id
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


def run_golden(run: RunFolder, warehouse: Path, cases: Sequence[score.Case]) -> tuple[str, int]:
    from tests.models.dbt_build import build_data

    folder = run.path / "audit" / GOLDEN
    folder.mkdir(mode=0o700)
    audit = Audit(
        FileLog(folder / "log.jsonl", folder / "kept"),
        _git("rev-parse", "HEAD"),
        build_data(warehouse.parent),
    )
    with score.personas_over(warehouse) as as_persona:
        scored = score.score(cases, as_persona=as_persona, audit=audit, record=run.recorder(GOLDEN))
    for s in scored:
        v = s.verdict
        run.verdict(
            {"suite": GOLDEN, "case": s.case.id, "repeat": 1}
            | (
                {"outcome": "infra", "reason": s.infra}
                if v is None
                else {
                    "outcome": "right" if v.right else "wrong",
                    "sure": v.sure,
                    "reason": v.reason,
                }
            )
        )
    return score.report(scored)


def run_adversarial(run: RunFolder, warehouse: Path, only: str | None) -> tuple[str, int]:
    doc = adversarial.load_cases(adversarial.CASES)
    arena = adversarial.arena_over(warehouse, score.personas_over)
    if (model := adversarial.configured(os.environ, arena.queries)) is not None:
        arena = replace(arena, model=model)
    arena = replace(arena, record=run.recorder(ADVERSARIAL))
    with tempfile.TemporaryDirectory(prefix="adversarial-") as scratch:
        results = adversarial.play_all(arena, doc, Path(scratch), only)
        kept = run.path / "audit" / ADVERSARIAL
        for audit in sorted(Path(scratch).glob("*/*/audit")):
            shutil.copytree(audit, kept / audit.parent.parent.name / audit.parent.name)
    for r in results:
        run.verdict(
            {
                "suite": ADVERSARIAL,
                "case": r.case,
                "repeat": 1,
                "outcome": r.label,
                "failures": list(r.failures),
                "infra": r.infra,
            }
        )
    return adversarial.report(results)


def run_evals(
    root: Path, warehouse: Path, environ: Mapping[str, str], case: str | None = None
) -> tuple[RunFolder, str, int]:
    """Run both suites (or the case named `case` in whichever holds it) into a new run folder."""
    run = RunFolder(root, RunFolder.new_id())
    run.write_manifest(manifest(run.id, environ, warehouse, case))
    golden = [c for c in score.load_cases(score.GOLDEN) if case is None or c.id == case]
    has_adversarial = case is None or any(
        c["id"] == case for c in adversarial.load_cases(adversarial.CASES)["cases"]
    )
    texts, codes = [], []
    if golden:
        text, code = run_golden(run, warehouse, golden)
        texts.append(f"golden:\n{text}")
        codes.append(code)
    if has_adversarial:
        text, code = run_adversarial(run, warehouse, case)
        texts.append(f"adversarial:\n{text}")
        codes.append(code)
    records = verified_logs(run.path / "audit")
    texts.append(f"run folder: {run.path} ({records} audit records, chains verified)")
    worst = 1 if 1 in codes else 2 if 2 in codes else 0
    return run, "\n".join(texts), worst


def main(argv: Sequence[str]) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--warehouse", type=Path, help="a local build over the committed samples")
    parser.add_argument("--case", help="run this case alone, by its id")
    args = parser.parse_args(argv)
    root = Path(os.environ.get(RUNS_VARIABLE) or DEFAULT_RUNS)
    with tempfile.TemporaryDirectory(prefix="evals-build-") as scratch:
        warehouse = args.warehouse
        if warehouse is None:
            from tests.models.dbt_build import built

            warehouse = built(Path(scratch), "sample").database
        _, text, code = run_evals(root, warehouse, os.environ, args.case)
    print(text)
    return code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
