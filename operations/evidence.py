"""The auditor's evidence pack: one audit log whole, its population, the release, the access review.

`uv run python -m operations.evidence <log file> <pack folder> [--approvers <keys json>]` refuses a
log whose chain, links or signatures do not verify."""

import argparse
import json
import shutil
import sys
from collections import Counter
from collections.abc import Mapping, Sequence
from pathlib import Path

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from access.review import report
from agent.audit import FileLog, verify_links
from operations.release import git
from workflow.approval import signed
from workflow.evidence import rebuild

REPO = Path(__file__).resolve().parent.parent


def pack(log: FileLog, out: Path, approvers: Mapping[str, Ed25519PublicKey]) -> dict[str, object]:
    """Write to `out` (new) the log and kept values, `population.json` (records by kind, head
    digest, commit), the release manifest, the access review and the approvers' raw keys in hex.
    """
    out.mkdir(parents=True)
    try:
        shutil.copyfile(log.path, out / "log.jsonl")
        shutil.copytree(log.kept, out / "kept")
        # Counted from the copy, so a record appended meanwhile is in neither or both.
        packed = FileLog(out / "log.jsonl", out / "kept")
        records = packed.records()
        verify_links(records)
        decided = [r for r in records if r["kind"] == "approval" and r["decision"] != "withdrawn"]
        unknown = {r["approver"] for r in decided} - set(approvers)
        if unknown:
            raise ValueError(f"no public key for approvers {sorted(unknown)}")
        for r in decided:
            if r["decision"] == "approved" and not signed(approvers, r):
                rebuild(packed, approvers, r["seq"])  # older logs sign the kept proposal's hash
        population = {
            "records": len(records),
            "by_kind": dict(sorted(Counter(r["kind"] for r in records).items())),
            "head": records[-1]["digest"] if records else None,
            "commit": git(REPO, "rev-parse", "HEAD").strip(),
        }
        (out / "population.json").write_text(json.dumps(population, indent=2) + "\n")
        shutil.copyfile(REPO / "operations" / "release.yaml", out / "release.yaml")
        (out / "access-review.md").write_text(report())
        keys = {
            name: key.public_bytes(Encoding.Raw, PublicFormat.Raw).hex()
            for name, key in sorted(approvers.items())
        }
        (out / "approvers.json").write_text(json.dumps(keys, indent=2) + "\n")
    except BaseException:
        shutil.rmtree(out)
        raise
    return population


def approvers_from(path: Path | None) -> dict[str, Ed25519PublicKey]:
    if path is None:
        return {}
    named = json.loads(path.read_text())
    return {k: Ed25519PublicKey.from_public_bytes(bytes.fromhex(v)) for k, v in named.items()}


def main(argv: Sequence[str] = ()) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("log", type=Path, help="the audit log file; its kept values sit beside it")
    parser.add_argument("out", type=Path, help="the pack folder to create")
    parser.add_argument("--approvers", type=Path, help="approver name to raw public key in hex")
    args = parser.parse_args(argv)
    log = FileLog(args.log, args.log.with_name("kept"))
    population = pack(log, args.out, approvers_from(args.approvers))
    print(f"pack written to {args.out}: {population['records']} records {population['by_kind']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
