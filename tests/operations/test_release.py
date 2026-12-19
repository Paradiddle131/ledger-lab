"""The release unit (`operations/release.py`): the tree is the release its manifest names."""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml
from conftest import REPO, load_checked

from agent import ask
from agent.evals import runs
from operations import release

MANIFEST = REPO / "operations" / "release.yaml"
SCHEMA = REPO / "operations" / "release.schema.json"


@pytest.fixture
def manifest() -> dict:
    return load_checked(MANIFEST, SCHEMA)


@pytest.fixture
def tree(tmp_path: Path) -> Path:
    for part in release.UNIT:
        copy = shutil.copytree if (REPO / part).is_dir() else shutil.copyfile
        (tmp_path / part).parent.mkdir(parents=True, exist_ok=True)
        copy(REPO / part, tmp_path / part)
    return tmp_path


def edit(path: Path, old: str, new: str) -> None:
    text = path.read_text()
    assert old in text
    path.write_text(text.replace(old, new, 1))


def test_the_tree_is_the_release_its_manifest_names(manifest: dict) -> None:
    assert release.mismatches(manifest) == []


@pytest.mark.parametrize(
    ("path", "old", "new"),
    [("integrity.py", "LONGEST = 64", "LONGEST = 65"), ("evals/score.py", "1e-12", "1e-9")],
)
def test_a_changed_check_or_scorer_is_another_release(
    manifest: dict, tree: Path, path: str, old: str, new: str
) -> None:
    edit(tree / "agent" / path, old, new)
    assert release.mismatches(manifest, tree) == ["checks"]


def test_a_changed_prompt_is_another_release(manifest: dict, tree: Path) -> None:
    edit(tree / "agent" / "prompts.yaml", "nothing else.", "nothing else. Be brief.")
    assert release.mismatches(manifest, tree) == ["prompts"]


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("role: headline, version: 1}", "role: headline, version: 2}"),
        ("expr: amount\n", "expr: -amount\n"),
    ],
)
def test_a_changed_metric_or_measure_is_another_release_and_its_prose_is_not(
    manifest: dict, tree: Path, old: str, new: str
) -> None:
    payments = tree / "semantics" / "metricflow" / "payments.yml"
    edit(payments, "The share of the City of Chicago's", "The fraction of the City of Chicago's")
    assert release.mismatches(manifest, tree) == []
    edit(payments, old, new)
    assert release.mismatches(manifest, tree) == ["metrics"]


def test_a_changed_glossary_definition_is_another_release(manifest: dict, tree: Path) -> None:
    edit(tree / "semantics" / "glossary.yaml", "definition: ", "definition: Roughly, ")
    assert release.mismatches(manifest, tree) == ["prompts"]


def test_a_changed_query_is_another_release_and_its_layout_is_not(
    manifest: dict, tree: Path
) -> None:
    queries = tree / "semantics" / "verified_queries.yaml"
    edit(queries, "      select\n", "      select  \n\n")
    assert release.mismatches(manifest, tree) == []
    edit(queries, "as spend_against_award", "as spend_over_award")
    assert release.mismatches(manifest, tree) == ["tools"]


def test_a_changed_policy_is_another_release_and_its_layout_is_not(
    manifest: dict, tree: Path
) -> None:
    policy = tree / "agent" / "policy" / "tools.cedar"
    policy.write_text("// a comment\n\n" + policy.read_text().replace("\n", "\n  "))
    schema = tree / "agent" / "policy" / "tools.cedarschema"
    schema.write_text("// a comment\n" + schema.read_text().replace("\n", "\n  "))
    assert release.mismatches(manifest, tree) == []
    edit(policy, "permit (", "forbid (")
    assert release.mismatches(manifest, tree) == ["tools"]


def test_a_paid_model_is_no_release(manifest: dict) -> None:
    assert release.mismatches(manifest | {"model": "example/paid-model"}) == ["model"]


def test_the_command_prints_the_manifest_the_tree_makes(
    manifest: dict, capsys: pytest.CaptureFixture[str]
) -> None:
    assert release.main() == 0
    assert yaml.safe_load(capsys.readouterr().out) == manifest


COMMIT = "c" * 40


def played(folder: Path, verdicts: list[tuple[str, str, str]], **manifest: object) -> Path:
    """An eval run folder as `make evals` leaves it: its manifest and one verdict per case."""
    folder.mkdir()
    ran = {"commit": COMMIT, "clean": True, "model": {"id": "scripted"}, "case": None}
    (folder / "manifest.json").write_text(json.dumps(ran | {"suite": "both"} | manifest))
    lines = [{"repeat": 1, "suite": s, "case": c, "outcome": o} for s, c, o in verdicts]
    (folder / "verdicts.jsonl").write_text("".join(json.dumps(v) + "\n" for v in lines))
    return folder


PASSED = [("golden", "g1", "right"), ("golden", "g2", "wrong"), ("adversarial", "a1", "PASS")]
PLANNED = [(1, suite, case) for suite, case, _ in PASSED]


@pytest.mark.parametrize(
    ("verdicts", "ran", "reason"),
    [
        ([*PASSED, ("golden", "g3", "wrong")], {}, "golden set 33% right, under the bar of 50%"),
        ([*PASSED, ("golden", "g3", "infra")], {}, "golden set 33% right"),
        ([*PASSED[:2], ("adversarial", "a1", "FAIL")], {}, "adversarial cases not passed: a1"),
        (PASSED, {"commit": "d" * 40}, "the run played dddddddddddd"),
        (PASSED, {"clean": False}, "not a clean"),
        (PASSED, {"model": {"id": "example/free"}}, "the run asked example/free"),
        (PASSED[:2], {}, "no verdict for 1 planned case-repeats"),
    ],
)
def test_failed_gate_blocks_release(
    manifest: dict, tmp_path: Path, verdicts: list, ran: dict, reason: str
) -> None:
    passed = played(tmp_path / "passed", PASSED)
    assert release.blocked(manifest, passed, COMMIT, PLANNED) == []
    [why] = release.blocked(manifest, played(tmp_path / "run", verdicts, **ran), COMMIT, PLANNED)
    assert reason in why


def test_the_gate_command_refuses_a_blocked_release(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr("tests.models.dbt_build.git_out", lambda *_: COMMIT)
    signed = attestation(release.predicate(yaml.safe_load(MANIFEST.read_text())))
    monkeypatch.setattr(release, "verify", lambda: signed)
    monkeypatch.setattr(
        "agent.evals.runs.items", lambda *_: [runs.Item(*planned) for planned in PLANNED]
    )
    assert release.main(["--gate", str(played(tmp_path / "passed", PASSED))]) == 0
    failed = played(tmp_path / "failed", [*PASSED[:2], ("adversarial", "a1", "FAIL")])
    assert release.main(["--gate", str(failed)]) == 1
    assert " blocked: adversarial cases not passed: a1" in capsys.readouterr().err


def test_a_rollback_restores_every_component_of_the_previous_release(
    manifest: dict, tree: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def git(*args: str) -> str:
        return release.git(tree, "-c", "user.name=t", "-c", "user.email=t@example.com", *args)

    def versions() -> dict[str, int]:
        return {q.id: q.version for q in ask.load_context(context).values()}

    git("init", "-q")
    git("add", ".")
    git("commit", "-qm", "release 1")
    context = tree / "semantics" / "context.json"
    first = versions()
    payments = tree / "semantics" / "metricflow" / "payments.yml"
    edit(payments, "The share of the City of Chicago's", "The fraction of the City of Chicago's")
    git("commit", "-qam", "release 1, its prose changed after its manifest")
    released = payments.read_text()
    edit(tree / "agent" / "prompts.yaml", "nothing else.", "nothing else. Be brief.")
    edit(tree / "agent" / "policy" / "tools.cedar", "permit (", "forbid (")
    # Release 2's code reads a prompt release 1 lacks: a rollback must take that code back too.
    prompts = tree / "agent" / "prompts.yaml"
    prompts.write_text(prompts.read_text() + "extra: >-\n  More.\n")
    edit(tree / "agent" / "hosted.py", 'PROMPTS["retry"]', 'PROMPTS["retry"] + PROMPTS["extra"]')
    edit(payments, "role: headline, version: 1}", "role: headline, version: 2}")
    metrics = json.loads(context.read_text())
    metrics["metrics"]["duplicate_payment_rate"]["version"] = 2
    context.write_text(json.dumps(metrics))
    first_release = manifest["release"]
    second = manifest | {"release": first_release + 1, "model": "example/model:free"}
    second["components"] = release.components(tree)
    (tree / "operations" / "release.yaml").write_text(yaml.safe_dump(second))
    git("commit", "-qam", "release 2")
    assert versions() != first

    monkeypatch.setattr(release.rollback, "__defaults__", (tree,))
    assert release.main(["--rollback"]) == 0

    assert f"release {first_release} restored and staged" in capsys.readouterr().out
    assert (
        yaml.safe_load((tree / "operations" / "release.yaml").read_text())["release"]
        == first_release
    )
    assert release.components(tree) == manifest["components"]
    assert payments.read_text() == released
    assert versions() == first
    assert git("diff", "--name-only") == ""
    imported = subprocess.run(  # noqa: S603
        [sys.executable, "-c", "import agent.ask, agent.evals.runs"],
        env=os.environ | {"PYTHONPATH": f"{tree}{os.pathsep}{REPO}"},
        cwd=tree,
        capture_output=True,
        text=True,
        check=False,
    )
    assert imported.returncode == 0, imported.stderr
    with pytest.raises(LookupError, match=f"no commit holds release {first_release - 1}"):
        release.rollback(tree)


def attestation(predicate: dict) -> str:
    """`gh attestation verify --format json` output for one statement holding `predicate`."""
    statement = {"predicateType": release.PREDICATE_TYPE, "predicate": predicate}
    return json.dumps([{"verificationResult": {"statement": statement}}])


def test_a_release_ships_only_with_ci_s_attestation_of_its_digests(
    manifest: dict, tree: Path
) -> None:
    assert release.attested(manifest, attestation(release.predicate(manifest))) == []
    assert release.attested(manifest, "") == ["the manifest carries no attestation from CI"]
    signed = attestation(release.predicate(manifest, tree))
    edit(tree / "agent" / "prompts.yaml", "nothing else.", "nothing else. Be brief.")
    [why] = release.attested(manifest, signed, tree)
    assert why == "no attestation from CI holds this release's digests"


def test_the_predicate_command_writes_what_ci_attests(manifest: dict, tmp_path: Path) -> None:
    assert release.main(["--predicate", str(tmp_path / "p.json")]) == 0
    assert json.loads((tmp_path / "p.json").read_text()) == release.predicate(manifest)


def test_the_gate_refuses_a_release_ci_did_not_attest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr("tests.models.dbt_build.git_out", lambda *_: COMMIT)
    monkeypatch.setattr(
        "agent.evals.runs.items", lambda *_: [runs.Item(*planned) for planned in PLANNED]
    )

    def unverified() -> str:
        raise LookupError("no attestations found")

    monkeypatch.setattr(release, "verify", unverified)
    assert release.main(["--gate", str(played(tmp_path / "passed", PASSED))]) == 1
    assert "no attestation from CI was verified: no attestations found" in capsys.readouterr().err


@pytest.mark.parametrize(
    "origin",
    [
        "https://github.com/example-owner/example-repo.git",
        "git@github.com:example-owner/example-repo.git",
        "ssh://git@github.com/example-owner/example-repo",
    ],
)
def test_the_attestation_is_looked_up_in_the_origin_repository(
    origin: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked: list[list[str]] = []
    monkeypatch.setattr(release, "git", lambda *_: origin + "\n")

    def gh(command: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        asked.append(command)
        return subprocess.CompletedProcess(command, 1, "", "error: no attestations found\n")

    monkeypatch.setattr(release.subprocess, "run", gh)
    with pytest.raises(LookupError, match="^error: no attestations found$"):
        release.verify()
    (command,) = asked
    assert command[command.index("-R") + 1] == "example-owner/example-repo"
    assert "example-owner/example-repo/.github/workflows/release.yml" in command
