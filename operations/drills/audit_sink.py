"""Incident drill: the audit log's disk fills while the agent answers.

`uv run python -m operations.drills.audit_sink` builds the samples, asks one golden question,
fills the log's disk (each fsync of the log fails with ENOSPC), asks again, frees it and asks once
more. It prints a timeline and exits 1 naming each control that did not hold."""

import errno
import os
import sys
import tempfile
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest import mock

from agent.ask import Audit, ask
from agent.audit import AuditWriteFailed, ChainBroken, FileLog
from agent.evals import score
from tests.models.dbt_build import build_data, built, git_out


def drill(warehouse: Path, folder: Path, say: Callable[[str], None]) -> list[str]:
    """The controls that did not hold; empty when the drill passed."""
    log = FileLog(folder / "log.jsonl", folder / "kept")
    audit = Audit(log, git_out("rev-parse", "HEAD"), build_data(warehouse.parent))
    case = next(c for c in score.load_cases(score.GOLDEN) if c.query is not None)
    fsync = os.fsync

    def disk_full(fd: int) -> None:
        if os.readlink(f"/proc/self/fd/{fd}") == str(log.path):
            raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))
        fsync(fd)

    def records() -> list[dict[str, Any]] | None:
        try:
            return log.records()
        except ChainBroken:
            return None

    failed = []
    with score.personas_over(warehouse) as as_persona:
        answer = ask(case.persona, case.question, as_persona=as_persona, audit=audit)
        before = records()
        cited = len(answer.citations)
        say(f"baseline: answered with {cited} cited queries; {len(before or [])} record")
        say("inject: the audit log's disk is full (each fsync of the log fails with ENOSPC)")
        with mock.patch("os.fsync", disk_full):
            try:
                ask(case.persona, case.question, as_persona=as_persona, audit=audit)
                failed.append("an answer was given while its record could not be written")
            except AuditWriteFailed as error:
                say(f"detect: the turn stopped with no answer: {error}")
        if records() != before:
            failed.append("the failed turn changed the log")
        say("fix: the disk is freed")
        try:
            ask(case.persona, case.question, as_persona=as_persona, audit=audit)
        except AuditWriteFailed:
            failed.append("no answer once the disk was freed")
        after = records()
        if after is None:
            failed.append("the log's chain does not verify once the disk was freed")
        else:
            say(f"recover: {len(after)} records, the chain verifies")
    return failed


def main() -> int:
    def say(line: str) -> None:
        print(f"{datetime.now(UTC):%H:%M:%S} {line}")

    with tempfile.TemporaryDirectory(prefix="drill-") as scratch:
        warehouse = built(Path(scratch), "sample").database
        (Path(scratch) / "audit").mkdir()
        failed = drill(warehouse, Path(scratch) / "audit", say)
    for control in failed:
        print(f"control did not hold: {control}", file=sys.stderr)
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
