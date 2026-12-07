"""The own-environment conditions the autopilot profile writes, read and held to `gcp_project`."""

import os
import re
import shutil
import subprocess
from collections.abc import Callable, Mapping
from pathlib import Path

import pytest
from gcp_project import FOREIGN, VARIABLE, lab_project_or_none

REPO = Path(__file__).resolve().parents[2]
AUTOPILOT = REPO / "docs" / "agents" / "autopilot.md"
AGENTS = REPO / "AGENTS.md"
BASH = shutil.which("bash") or "bash"

QUEUE_ANCHOR = "**An item that turns out to need GCP or the owner:**"
QUEUE_BEFORE = "swap `ready` and `agent:claimed` for `needs-gcp` (the step calls GCP while "
OWN_ANCHOR = "**The lab's own environment**"
OWN_BEFORE = "is a session where none of these holds: "
NEVER_BEFORE = "- Call GCP outside this lab's own environment: while "
NEVER_AFTER = ", where"
NEVER_INSTRUCTION = "label the item `needs-gcp` instead."
KNOWN_INSTRUCTION = "make no GCP call and label the item `needs-gcp`"
GUARDRAIL_PHRASES = (
    f"configures to set `{VARIABLE}` and no `{FOREIGN}`",
    "is made only in this lab's own environment",
    "no GCP call is made",
)

_EXPANSION = rf'"\$\{{(?:{VARIABLE}|{FOREIGN})(?::-|//\[\[:space:\]\]/)?\}}"'
_TEST = rf"\[ -[nz] {_EXPANSION} \]"
SHELL_CHECK = re.compile(rf"{_TEST}(?: && {_TEST})*")

Env = Mapping[str, str]
WORDS: dict[str, Callable[[Env, str], bool]] = {
    "unset": lambda env, name: name not in env,
    "set": lambda env, name: name in env,
    "empty": lambda env, name: env.get(name) == "",
    "non-empty": lambda env, name: bool(env.get(name, "")),
    "blank": lambda env, name: name in env and not env[name].strip(),
}
_CLAUSE = re.compile(rf"(?:(?:a )?`({VARIABLE}|{FOREIGN})` is )?({'|'.join(WORDS)})")

LAB_VALUES: tuple[str | None, ...] = (None, "", " ", "\t", "\n", "the-lab")
FOREIGN_VALUES: tuple[str | None, ...] = (None, "", " ", "another-lab")


def case(lab: str | None, foreign: str | None) -> dict[str, str]:
    """The environment holding each variable whose value is not None (None: the variable is
    missing)."""
    env: dict[str, str] = {}
    if lab is not None:
        env[VARIABLE] = lab
    if foreign is not None:
        env[FOREIGN] = foreign
    return env


CASES = [case(lab, foreign) for lab in LAB_VALUES for foreign in FOREIGN_VALUES]
KNOWN_CHECK_CASES = [case(None, None), case("the-lab", None), case(" ", None), case("the-lab", "x")]


def own(env: Env) -> bool:
    return lab_project_or_none(env) is not None


def section(path: Path, heading: str) -> list[str]:
    """The lines under `heading` up to the next heading of the same level."""
    lines = path.read_text().splitlines()
    assert heading in lines, f"{path.relative_to(REPO)} has no `{heading}`"
    start = lines.index(heading) + 1
    end = next((i for i in range(start, len(lines)) if lines[i].startswith("## ")), len(lines))
    return lines[start:end]


def line_starting(lines: list[str], anchor: str, where: str) -> str:
    found = [line for line in lines if line.startswith(anchor)]
    assert len(found) == 1, f"{where}: expected one line starting {anchor!r}, found {len(found)}"
    return found[0]


def between(line: str, before: str, after: str) -> str:
    """The text right after the one `before` on the line, up to the first `after` past it."""
    assert line.count(before) == 1, f"expected {before!r} once, on: {line}"
    rest = line.split(before, 1)[1]
    assert after in rest, f"expected {after!r} after {before!r}, on: {line}"
    return rest.split(after, 1)[0]


def read_condition(text: str, where: str) -> Callable[[Env], bool]:
    """`text`, clauses joined by ` or `, read with WORDS; a clause outside them fails."""
    predicates: list[Callable[[Env], bool]] = []
    subject: str | None = None
    for clause in text.split(" or "):
        read = _CLAUSE.fullmatch(clause)
        assert read, f"clause {clause!r} is outside the vocabulary, on: {where}"
        subject = read.group(1) or subject
        assert subject, f"clause {clause!r} names no variable, on: {where}"
        word, name = WORDS[read.group(2)], subject
        predicates.append(lambda env, word=word, name=name: word(env, name))
    return lambda env: any(predicate(env) for predicate in predicates)


def known_condition_check() -> str:
    lines = section(AUTOPILOT, "## Known conditions")
    named = [line for line in lines if "GCP credential" in line]
    assert len(named) == 1, f"expected one known condition naming the GCP credential: {named}"
    line = named[0]
    checks = [span for span in re.findall(r"`([^`]*)`", line) if span.startswith("[")]
    assert len(checks) == 1, f"expected one backticked `[ ... ]` check: {line}"
    assert f"`{checks[0]}` fails there" in line, (
        f"the check is not followed by `fails there`: {line}"
    )
    assert KNOWN_INSTRUCTION in line, f"expected {KNOWN_INSTRUCTION!r}, on: {line}"
    return checks[0]


def run_check(check: str, env: Env) -> subprocess.CompletedProcess[str]:
    """Runs `check` in bash with only PATH and `env`, after refusing a check SHELL_CHECK does not
    allow."""
    assert SHELL_CHECK.fullmatch(check), f"refusing to run a check of another shape: {check!r}"
    return subprocess.run(
        [BASH, "--noprofile", "--norc", "-c", check],
        env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), **env},
        capture_output=True,
        text=True,
        check=False,
    )


def queue_condition() -> Callable[[Env], bool]:
    line = line_starting(AUTOPILOT.read_text().splitlines(), QUEUE_ANCHOR, "autopilot.md")
    return read_condition(between(line, QUEUE_BEFORE, ","), line)


def own_condition() -> Callable[[Env], bool]:
    """The condition the own-environment definition says must not hold."""
    line = line_starting(AUTOPILOT.read_text().splitlines(), OWN_ANCHOR, "autopilot.md")
    return read_condition(between(line, OWN_BEFORE, ";"), line)


def never_condition() -> Callable[[Env], bool]:
    line = line_starting(section(AUTOPILOT, "## Never"), NEVER_BEFORE, "autopilot.md, ## Never")
    assert line.endswith(NEVER_INSTRUCTION), f"expected the end {NEVER_INSTRUCTION!r}, on: {line}"
    return read_condition(between(line, NEVER_BEFORE, NEVER_AFTER), line)


@pytest.mark.parametrize("env", KNOWN_CHECK_CASES, ids=repr)
def test_the_known_condition_check_passes_only_in_the_own_environment(env: dict[str, str]) -> None:
    ran = run_check(known_condition_check(), env)
    assert ran.returncode in (0, 1), ran.stderr
    assert (ran.returncode == 0) == own(env)


@pytest.mark.parametrize(
    "condition",
    [queue_condition, never_condition, own_condition],
    ids=["queue rule", "never line", "own environment"],
)
def test_the_written_condition_is_the_foreign_environment(
    condition: Callable[[], Callable[[Env], bool]],
) -> None:
    holds = condition()
    assert all(holds(env) == (not own(env)) for env in CASES)


def test_the_guardrail_names_the_own_environment() -> None:
    guardrail = line_starting(
        section(AGENTS, "## Guardrails"), "- **Own project only:**", "AGENTS.md, ## Guardrails"
    )
    missing = [phrase for phrase in GUARDRAIL_PHRASES if phrase not in guardrail]
    assert missing == [], f"the own-project guardrail lacks {missing}"
