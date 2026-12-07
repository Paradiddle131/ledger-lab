"""The lenses `REVIEW.md` gives the pinned paths, read from the working tree's `REVIEW.md`,
checked against the review skill's `tier.sh`, which reads the default branch's copy.
"""

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
REVIEW = REPO / "REVIEW.md"
GIT = shutil.which("git") or "git"
BASH = shutil.which("bash") or "bash"

PINNED = {
    "ingest/individuals.py": {"control-prober", "leak-hunter"},
    "access/personas.yaml": {"control-prober", "guardrail-reviewer", "leak-hunter"},
    "access/thresholds.py": {"control-prober", "guardrail-reviewer", "leak-hunter"},
    "models/models/marts/payments/payments_masked.sql": {
        "control-prober",
        "guardrail-reviewer",
        "leak-hunter",
    },
    "platform/gcp/warehouse.tf": {"control-prober", "guardrail-reviewer", "leak-hunter"},
    "platform/gcp/budget.tf": {"control-prober", "guardrail-reviewer"},
    "platform/fences.py": {"control-prober", "guardrail-reviewer"},
    "ingest/chicago/table.py": {"control-prober", "leak-hunter"},
    "models/models/marts/payments/payments.sql": {"control-prober", "leak-hunter"},
    "models/seeds/staging/chicago/chicago_payments_sample.csv": {"control-prober", "leak-hunter"},
    "ingest/load.py": {"control-prober", "guardrail-reviewer"},
    "ingest/bucket.py": {"control-prober", "guardrail-reviewer"},
    "models/models/intermediate/chicago/int_chicago__payments.sql": {
        "control-prober",
        "leak-hunter",
    },
    "agent/limits.py": {"control-prober", "guardrail-reviewer"},
    "agent/hosted.py": {"control-prober", "guardrail-reviewer"},
    "tests/options_check.py": {"control-prober", "guardrail-reviewer"},
    "tests/conftest.py": {"control-prober", "guardrail-reviewer"},
    "tests/platform/conftest.py": {"control-prober", "guardrail-reviewer"},
    "models/conftest.py": {"control-prober", "guardrail-reviewer"},
    "tests/test_live_opt_in.py": {"control-prober", "guardrail-reviewer"},
    "platform/cost_check.py": {"control-prober", "guardrail-reviewer"},
    "agent/native.py": {"control-prober", "guardrail-reviewer"},
    "tests/agent/test_native_mode.py": {"control-prober", "guardrail-reviewer"},
    "tests/agent/test_cost.py": {"control-prober", "guardrail-reviewer"},
    "tests/agent/test_bigquery_mode.py": {"control-prober", "guardrail-reviewer"},
    "tests/models/test_profile.py": {"control-prober", "guardrail-reviewer"},
}

# Paths outside the three areas, which no `## Sensitive` item matches.
LEFT_OUT = (
    "ingest/ecb/rates.py",
    "platform/next_item.py",
    "agent/policy/tools.py",
    "tests/test_controls.py",
)


# Short REVIEW.md texts, each one that tier.sh's parser refuses.
REFUSED = [
    "## Sensitive\n- `a`\n## Sensitive\n- `b`\n",
    "## Routine\nprose\n",
]


class Unparsable(Exception):
    pass


LENSES = re.compile(r";\s*lenses:\s*([\w-]+(?:\s*,\s*[\w-]+)*)\s*$")


def parse(text: str) -> list[tuple[list[str], set[str]]]:
    """The `## Sensitive` items as (globs, lenses); raises Unparsable where `tier.sh` would."""
    items: list[tuple[list[str], set[str]]] = []
    section: str | None = None
    seen: set[str] = set()
    for n, line in enumerate(text.splitlines(), 1):
        heading = re.match(r"^(#{1,6})\s+(.*?)\s*$", line)
        if heading:
            name = heading.group(2).strip().lower()
            if len(heading.group(1)) == 2 and name in ("sensitive", "routine"):
                if name in seen:
                    raise Unparsable(f"line {n}: a second `## {heading.group(2)}`")
                seen.add(name)
                section = name
            else:
                section = None
            continue
        if section is None or not line.strip():
            continue
        item = re.match(r"^\s*[-*]\s+(.*)$", line)
        if not item:
            raise Unparsable(f"line {n}: under `## {section.title()}` every line is a `- ` item")
        rest, lenses = item.group(1), ""
        clause = LENSES.search(rest)
        if clause:
            if section != "sensitive":
                raise Unparsable(f"line {n}: lenses belong to sensitive globs")
            rest, lenses = rest[: clause.start()], clause.group(1)
        rest, dash, reason = rest.partition(" — ")
        if dash and re.search(r"[`;]", reason):
            raise Unparsable(f"line {n}: a reason after ` — ` holds a backtick or a `;`")
        globs = re.findall(r"`([^`]+)`", rest)
        if not globs or re.sub(r"`[^`]+`", "", rest).strip(" ,"):
            raise Unparsable(f"line {n}: an item is backticked globs, then its lenses")
        for glob in globs:
            if glob.strip() != glob or glob.startswith("/") or "\\" in glob:
                raise Unparsable(f"line {n}: `{glob}` is not a glob tier.sh reads")
        if section == "sensitive":
            items.append((globs, {x.strip() for x in lenses.split(",") if x.strip()}))
    return items


def glob_re(glob: str) -> re.Pattern[str]:
    if "/" not in glob.rstrip("/"):
        glob = "**/" + glob
    out, i = "", 0
    while i < len(glob):
        if glob.startswith("**/", i):
            out, i = out + "(?:.*/)?", i + 3
        elif glob.startswith("**", i):
            out, i = out + ".*", i + 2
        elif glob[i] == "*":
            out, i = out + "[^/]*", i + 1
        elif glob[i] == "?":
            out, i = out + "[^/]", i + 1
        else:
            out, i = out + re.escape(glob[i]), i + 1
    return re.compile(out + "$")


def lenses_for(path: str, items: list[tuple[list[str], set[str]]]) -> set[str]:
    return {
        lens
        for globs, lenses in items
        if any(glob_re(g).match(path) for g in globs)
        for lens in lenses
    }


def review_items() -> list[tuple[list[str], set[str]]]:
    try:
        return parse(REVIEW.read_text())
    except Unparsable as exc:
        pytest.fail(f"tier.sh would refuse REVIEW.md and route every path as sensitive: {exc}")


def test_review_md_parses_by_the_tier_scripts_rules() -> None:
    assert review_items()


def tier_sh(tmp_path: Path, review: str, paths: list[str]) -> subprocess.CompletedProcess[str]:
    """Runs tier.sh on a scratch repository: a base holding `review` as REVIEW.md, then `paths`."""
    loadout = os.environ.get("LOADOUT", "")
    tier = (REPO / loadout / "skills" / "review" / "scripts" / "tier.sh").resolve()
    if not loadout or not tier.is_file():
        pytest.skip("no review skill's tier.sh under $LOADOUT: the cross-check with it did not run")

    def git(*args: str) -> None:
        subprocess.run([GIT, "-C", str(tmp_path), *args], capture_output=True, check=True)

    identity = (
        "-c",
        "user.name=review-routing-test",
        "-c",
        "user.email=",
        "-c",
        "commit.gpgsign=false",
    )
    git("init", "--quiet", "--initial-branch=base")
    (tmp_path / "REVIEW.md").write_text(review)
    git("add", "REVIEW.md")
    git(*identity, "commit", "--quiet", "--no-verify", "-m", "base")
    git("checkout", "--quiet", "-b", "change")
    for path in paths:
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / path).write_text("changed\n")
    git("add", "--", *paths)
    git(*identity, "commit", "--quiet", "--no-verify", "-m", "change")
    return subprocess.run(
        [BASH, str(tier), "--base", "base", "--head", "change"],
        capture_output=True,
        text=True,
        check=False,
        cwd=tmp_path,
    )


def test_tier_sh_prints_the_pinned_lenses_for_the_working_trees_review_md(
    tmp_path: Path,
) -> None:
    assert_prints_the_pinned_lenses(tier_sh(tmp_path, REVIEW.read_text(), sorted(PINNED)))


def assert_prints_the_pinned_lenses(done: subprocess.CompletedProcess[str]) -> None:
    assert done.returncode == 0, done.stderr
    assert done.stderr == ""
    lines = done.stdout.splitlines()
    assert lines[0] == "sensitive", done.stdout
    printed = {}
    for line in lines[1:]:
        found = re.match(r"^(\S+)(?: \(lenses: (.*)\))?$", line)
        assert found, line
        printed[found.group(1)] = set((found.group(2) or "").split(", ")) - {""}
    assert printed == PINNED


@pytest.mark.parametrize("text", REFUSED)
def test_the_parser_refuses_what_tier_sh_refuses(text: str) -> None:
    with pytest.raises(Unparsable):
        parse(text)


def test_review_md_gives_each_pinned_path_its_lenses() -> None:
    items = review_items()
    assert {p: sorted(lenses_for(p, items)) for p in PINNED} == {
        p: sorted(lenses) for p, lenses in PINNED.items()
    }


def test_review_md_leaves_the_paths_outside_its_areas_off_the_sensitive_list() -> None:
    items = review_items()
    for path in LEFT_OUT:
        assert not any(glob_re(g).match(path) for globs, _ in items for g in globs), path


@pytest.mark.parametrize("text", REFUSED)
def test_tier_sh_refuses_each_text_the_parser_refuses(tmp_path: Path, text: str) -> None:
    done = tier_sh(tmp_path, text, ["src/changed.py"])
    assert done.returncode == 0, done.stderr
    assert "cannot be parsed" in done.stderr, done.stderr
