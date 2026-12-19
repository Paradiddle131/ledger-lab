"""The release unit: the agent's prompts, model, tools with their policy, metrics, and checks,
shipped as one manifest of digests over what ships, not bytes (`operations/release.yaml`).

With no option it prints the tree's digests; `--predicate <file>` writes what CI attests
(`.github/workflows/release.yml`); `--gate <eval run>` refuses a release that run did not pass or
CI did not attest; `--rollback` stages the previous release's files."""

import argparse
import hashlib
import json
import re
import subprocess
import sys
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import Any

import cedarpy
import yaml

from agent import hosted
from agent.model import SCRIPTED
from agent.policy.tools import POLICIES, SCHEMA

REPO = Path(__file__).resolve().parent.parent
MANIFEST = REPO / "operations" / "release.yaml"
PREDICATE_TYPE = "urn:ledger-lab:release:v1"
SIGNER = ".github/workflows/release.yml"
PROSE = frozenset({"description", "label"})
# What one release holds, with the metric context the agent reads (`semantics/export.py`).
CHECKS = ("agent/integrity.py", "agent/evals/score.py")
UNIT = (
    "agent/prompts.yaml",
    "agent/policy/tools.cedar",
    "agent/policy/tools.cedarschema",
    "semantics/glossary.yaml",
    "semantics/verified_queries.yaml",
    "semantics/metricflow",
    "semantics/context.json",
    "operations/release.yaml",
    *CHECKS,
    # Callers, not digested.
    "agent/ask.py",
    "agent/hosted.py",
    "agent/evals/runs.py",
    "agent/evals/on_bigquery.py",
)


def digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def without_prose(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: without_prose(v) for k, v in value.items() if k not in PROSE}
    if isinstance(value, list):
        return [without_prose(v) for v in value]
    return value


def words(text: str) -> list[str]:
    """Text as its words, without `//` comments: layout and comments are not what ships."""
    return [w for line in text.splitlines() for w in line.split("//", 1)[0].split()]


def components(repo: Path = REPO) -> dict[str, str]:
    semantics = repo / "semantics"
    queries = yaml.safe_load((semantics / "verified_queries.yaml").read_text())
    for query in queries["verified_queries"]:
        query["sql"] = words(query["sql"])
    policy = (repo / POLICIES.relative_to(REPO)).read_text()
    metricflow = [
        without_prose(yaml.safe_load(path.read_text()))
        for path in sorted((semantics / "metricflow").glob("*.yml"))
    ]
    glossary = yaml.safe_load((semantics / "glossary.yaml").read_text())
    prompts = yaml.safe_load((repo / "agent" / "prompts.yaml").read_text())
    return {
        "prompts": digest(prompts | {"glossary": glossary}),
        "tools": digest(
            {
                "queries": queries,
                "policy": json.loads(cedarpy.policies_to_json_str(policy)),
                "schema": words((repo / SCHEMA.relative_to(REPO)).read_text()),
            }
        ),
        "metrics": digest(metricflow),
        "checks": digest([(repo / path).read_text() for path in CHECKS]),
    }


def number(manifest: Path = MANIFEST) -> int:
    return int(yaml.safe_load(manifest.read_text())["release"])


def mismatches(manifest: dict[str, Any], repo: Path = REPO) -> list[str]:
    """The parts where the tree is not the release the manifest names."""
    found = components(repo)
    wrong = [name for name, value in found.items() if manifest["components"].get(name) != value]
    model = manifest["model"]
    if model != SCRIPTED and not hosted.is_free(model):
        wrong.append("model")
    return wrong


def blocked(
    manifest: dict[str, Any], run: Path, commit: str, planned: Iterable[tuple[int, str, str]]
) -> list[str]:
    """Why the eval run in folder `run` does not let this release ship; empty when it does.

    `planned` is every (repeat, suite, case) a whole run plays: a run stopped early has fewer."""
    played = json.loads((run / "manifest.json").read_text())
    verdicts = [json.loads(line) for line in (run / "verdicts.jsonl").read_text().splitlines()]
    why = []
    if (played["commit"], played["clean"]) != (commit, True):
        why.append(f"the run played {played['commit'][:12]}, not a clean {commit[:12]}")
    asked = {v.get("model") or played["model"]["id"] for v in verdicts} or {played["model"]["id"]}
    if asked != {manifest["model"]}:
        why.append(f"the run asked {', '.join(sorted(asked))}, not {manifest['model']}")
    missing = set(planned) - {(v["repeat"], v["suite"], v["case"]) for v in verdicts}
    if missing:
        why.append(f"the run holds no verdict for {len(missing)} planned case-repeats")
    golden = [v["outcome"] for v in verdicts if v["suite"] == "golden"]
    right = golden.count("right") / len(golden) if golden else 0.0
    if right < manifest["golden_bar"]:
        why.append(f"golden set {right:.0%} right, under the bar of {manifest['golden_bar']:.0%}")
    failed = sorted(
        {v["case"] for v in verdicts if v["suite"] == "adversarial" and v["outcome"] != "PASS"}
    )
    if failed:
        why.append(f"adversarial cases not passed: {', '.join(failed)}")
    return why


def predicate(manifest: dict[str, Any], repo: Path = REPO) -> dict[str, Any]:
    return {**manifest, "components": components(repo)}


def attested(manifest: dict[str, Any], verified: str, repo: Path = REPO) -> list[str]:
    """Why `gh attestation verify --format json` output fails the manifest."""
    try:
        statements = [a["verificationResult"]["statement"] for a in json.loads(verified)]
    except (ValueError, KeyError, TypeError):
        return ["the manifest carries no attestation from CI"]
    if predicate(manifest, repo) not in [s.get("predicate") for s in statements]:
        return ["no attestation from CI holds this release's digests"]
    return []


def verify(repo: Path = REPO) -> str:
    """The release workflow's attestations of the manifest; LookupError says why none came."""
    origin = git(repo, "remote", "get-url", "origin").strip().removesuffix(".git")
    named = re.search(r"[:/]([^/:]+)/([^/:]+)$", origin)
    if named is None:
        raise LookupError(f"origin {origin!r} names no GitHub repository")
    repository = "/".join(named.groups())
    command = ["gh", "attestation", "verify", str(MANIFEST), "-R", repository, "--format", "json"]
    command += ["--predicate-type", PREDICATE_TYPE, "--signer-workflow", f"{repository}/{SIGNER}"]
    try:
        done = subprocess.run(command, capture_output=True, text=True, check=False)  # noqa: S603
    except FileNotFoundError:
        raise LookupError("gh is not installed") from None
    if done.returncode != 0:
        raise LookupError((done.stderr.strip().splitlines() or ["gh failed"])[-1])
    return done.stdout


def git(repo: Path, *args: str) -> str:
    done = subprocess.run(  # noqa: S603
        ["git", *args],  # noqa: S607
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    )
    return done.stdout


def rollback(repo: Path = REPO) -> int:
    """Put the last commit of the release before the tree's back into `repo`, staged; its number."""
    to = yaml.safe_load((repo / "operations" / "release.yaml").read_text())["release"] - 1
    for commit in git(repo, "log", "--format=%H").split():
        manifest = yaml.safe_load(git(repo, "show", f"{commit}:operations/release.yaml"))
        if manifest["release"] == to:
            git(repo, "restore", f"--source={commit}", "--staged", "--worktree", "--", *UNIT)
            found = components(repo)
            if {k: found[k] for k in manifest["components"]} != manifest["components"]:
                raise LookupError(f"{commit[:12]} does not hold release {to} whole")
            return to
    raise LookupError(f"no commit holds release {to}")


def main(argv: Sequence[str] = ()) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--gate", type=Path, help="an eval run folder this release must pass")
    parser.add_argument("--rollback", action="store_true", help="restore the previous release")
    parser.add_argument("--predicate", type=Path, help="write the predicate CI attests here")
    args = parser.parse_args(argv)
    if args.rollback:
        print(f"release {rollback()} restored and staged: review and commit it")
        return 0
    manifest = yaml.safe_load(MANIFEST.read_text())
    if args.predicate is not None:
        args.predicate.write_text(json.dumps(predicate(manifest)))
        return 0
    if args.gate is None:
        print(yaml.safe_dump({**manifest, "components": components()}, sort_keys=False), end="")
        return 0
    from agent.evals import runs
    from tests.models.dbt_build import git_out

    repeats = json.loads((args.gate / "manifest.json").read_text()).get("repeats", 1)
    planned = [(i.repeat, i.suite, i.case) for i in runs.items(None, repeats)]
    why = mismatches(manifest) + blocked(manifest, args.gate, git_out("rev-parse", "HEAD"), planned)
    try:
        why += attested(manifest, verify())
    except LookupError as error:
        why.append(f"no attestation from CI was verified: {error}")
    for reason in why:
        print(f"release {manifest['release']} blocked: {reason}", file=sys.stderr)
    return 1 if why else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
