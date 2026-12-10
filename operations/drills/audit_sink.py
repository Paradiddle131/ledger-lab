"""Incident drill: the audit log's disk fills while the agent answers.

`uv run python -m operations.drills.audit_sink [--warehouse <sample build>]` builds the samples
when no warehouse is given, asks one golden question, fills the disk (every fsync fails with
ENOSPC), asks again, frees it and asks once more. It prints a timeline and exits 0 only when the
full disk gave no answer, left the log as it was, and the log verified once the disk was freed."""

import argparse
import contextlib
import errno
import os
import sys
import tempfile
from collections.abc import Callable, Iterator, Sequence
from datetime import UTC, datetime
from pathlib import Path
from unittest import mock

from agent.ask import Audit, ask
from agent.audit import AuditWriteFailed, FileLog, read_log, verify_chain
from agent.evals import score
from tests.models.dbt_build import build_data, built, git_out


def disk_full(_fd: int) -> None:
    raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))


@contextlib.contextmanager
def warehouse_at(given: Path | None) -> Iterator[Path]:
    if given is not None:
        yield given
        return
    with tempfile.TemporaryDirectory(prefix="drill-") as scratch:
        yield built(Path(scratch), "sample").database


def drill(warehouse: Path, folder: Path, say: Callable[[str], None]) -> list[str]:
    """The controls that did not hold; empty when the drill passed."""
    log = FileLog(folder / "log.jsonl", folder / "kept")
    audit = Audit(log, git_out("rev-parse", "HEAD"), build_data(warehouse.parent))
    case = next(c for c in score.load_cases(score.GOLDEN) if c.query is not None)
    failed = []
    with score.personas_over(warehouse) as as_persona:
        answer = ask(case.persona, case.question, as_persona=as_persona, audit=audit)
        say(
            f"baseline: answered with {len(answer.citations)} cited queries; the log holds 1 record"
        )
        before = log.path.read_bytes()
        say("inject: the audit log's disk is full (every fsync fails with ENOSPC)")
        with mock.patch("os.fsync", disk_full):
            try:
                ask(case.persona, case.question, as_persona=as_persona, audit=audit)
                failed.append("an answer was given while its record could not be written")
            except AuditWriteFailed as error:
                say(f"detect: the turn stopped with no answer: {error}")
        if log.path.read_bytes() != before:
            failed.append("the failed turn changed the log")
        say("fix: the disk is freed")
        ask(case.persona, case.question, as_persona=as_persona, audit=audit)
        records = read_log(log.path.read_bytes())
        verify_chain(records)
        say(f"recover: answered again; {len(records)} records, the chain verifies")
    return failed


def main(argv: Sequence[str] = ()) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--warehouse", type=Path, help="a local build over the committed samples")
    args = parser.parse_args(argv)

    def say(line: str) -> None:
        print(f"{datetime.now(UTC):%H:%M:%S} {line}")

    with warehouse_at(args.warehouse) as warehouse, tempfile.TemporaryDirectory() as folder:
        failed = drill(warehouse, Path(folder), say)
    for control in failed:
        print(f"control did not hold: {control}", file=sys.stderr)
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
