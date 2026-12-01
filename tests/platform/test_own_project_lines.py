"""The own-project conditions written in the agent rules, read and held to `gcp_project`.

The oracle is `platform/gcp_project.py`: a case is the lab's own environment exactly when
`lab_project_or_none(env)` answers a project. The cases are the lab variable missing, empty, a
space, a tab, a newline or a project id, each beside `GCP_PROJECT` missing, empty, a space or
another lab's id.

Checked, by those cases only:
- the known-condition line of `docs/agents/autopilot.md` that names the GCP credential holds one
  backticked `[ ... ]` check, followed by `` fails there``, and holds KNOWN_INSTRUCTION; the check
  has the shape SHELL_CHECK allows (`[ -n|-z "<expansion>" ]` tests joined by `&&`, each expansion
  one of the two variables, bare, with an empty `:-` default or with whitespace removed by
  `//[[:space:]]/`), and its exit status under `bash --noprofile --norc -c`, in an environment
  holding only `PATH` and the case's variables, is 0 exactly on the own-environment cases;
- the Queue rule's line holds QUEUE_BEFORE once, and the condition right after it, up to the next
  comma, read with the closed vocabulary of WORDS (clauses joined by `or`), is true exactly on the
  cases that are not the own environment;
- the Never line starts with NEVER_BEFORE and ends with NEVER_INSTRUCTION, and the condition right
  after NEVER_BEFORE, up to NEVER_AFTER, read the same way, is true exactly on those cases;
- WORDS reads each word as it says, for either variable: `unset` missing, `set` present (an
  empty value included), `empty` present and exactly empty, `non-empty` present and not empty (a
  space included), `blank` present and empty or only whitespace (as `str.strip` sees it); the
  earlier wording, EARLIER_WORDING, read with them, differs from the oracle on some case;
- the line starting OWN_ANCHOR holds OWN_BEFORE once, and the condition right after it, up to
  the next `;`, read the same way, is true exactly on those cases;
- each word of WORDS answers WORD_CASES as listed;
- the own-environment paragraph (from the one line starting OWN_ANCHOR to the next line that is
  empty or only spaces and tabs) is one line: OWN_ANCHOR, a space, OWN_BEFORE, that condition,
  then OWN_TAIL (what blank means, and which answer the decider prints where);
- the paragraph starting GIVEBACK_ANCHOR, read the same way, is GIVEBACK_PARAGRAPH line for line
  (its second line, WAKE_COMMENT, says a wake's comment starts with `🤖` and is by an author in
  OWNER_INPUT), and OWNER_INPUT is the owner, member and collaborator set;
- for those two paragraphs, the line directly above the anchor is empty: a line holding any
  character there fails, whether Markdown would join it to the paragraph (a sentence, a list
  item or quote line it continues lazily) or not (a line of only spaces or tabs, which Markdown
  reads as blank), and an anchor on the file's first line fails too. For these reads the file is
  split at the line endings Markdown reads (LF, CRLF and CR), so a form feed or another
  separator that `str.splitlines` breaks at stays inside its line;
- the reader refuses the clauses in REFUSED_CLAUSES, and SHELL_CHECK refuses the checks in
  REFUSED_CHECKS; the run helper refuses one of them before bash starts, leaving no file behind;
- `AGENTS.md` has, under `## Guardrails`, a line starting `- **Own project only:**` holding each
  phrase of GUARDRAIL_PHRASES.

Not checked:
- the wording on those lines outside the pinned phrases and the extracted condition, and the rest
  of the guardrail line's prose;
- text about the own environment or the give-back rule outside those two paragraphs, one that
  contradicts them included;
- any line above the one directly above each anchor: a block opened earlier and still open at
  the anchor (an HTML comment `<!--` closed after the paragraph, a fenced code block, an HTML
  block) can hide the paragraph or show it as code while each line still matches;
- how the file renders: no Markdown parser reads it, the pins compare lines of text;
- that a wake follows the give-back paragraph when it reads an issue's comments: the rule is
  prose, and no code gives an item back;
- a `needs-gcp` label put back with no comment, which the give-back rule does not read;
- whitespace beyond the ASCII cases above, where Python's `str.strip` and bash's `[[:space:]]`
  may differ;
- that the shell check is run, or run as the line says, by an agent or hook.
"""

import os
import re
import shutil
import subprocess
from collections.abc import Callable, Mapping
from pathlib import Path

import pytest
from gcp_project import FOREIGN, VARIABLE, lab_project_or_none
from next_item import OWNER_INPUT

REPO = Path(__file__).resolve().parents[2]
AUTOPILOT = REPO / "docs" / "agents" / "autopilot.md"
AGENTS = REPO / "AGENTS.md"
BASH = shutil.which("bash") or "bash"

QUEUE_ANCHOR = "**An item that turns out to need GCP or the owner:**"
QUEUE_BEFORE = "swap `ready` and `agent:claimed` for `needs-gcp` (the step calls GCP while "
OWN_ANCHOR = "**The lab's own environment**"
OWN_BEFORE = "is a session where none of these holds: "
OWN_TAIL = (
    "; blank means empty or only whitespace, as `platform/gcp_project.py` strips it, and"
    " `uv run python platform/gcp_project.py` prints `own` there and `elsewhere` in any other"
    " session, never the project."
)
GIVEBACK_ANCHOR = "**Giving a `needs-gcp` item back:**"
WAKE_COMMENT = (
    "A wake's comment, here, is one that starts with `🤖` and whose author is the owner, a member"
    " or a collaborator (`author_association` `OWNER`, `MEMBER` or `COLLABORATOR`, the set"
    " `platform/next_item.py` reads as owner input); a `🤖` comment by anyone else is not a wake's."
)
GIVEBACK_PARAGRAPH = (
    f"{GIVEBACK_ANCHOR} at orient, a wake in the lab's own environment whose Digest says"
    " `Mode: full` (or has no `Mode` line) lists the open `needs-gcp` issues.",
    WAKE_COMMENT,
    "An issue gets `ready` back in place of `needs-gcp`, with a comment saying this wake's"
    " environment can run its GCP step, only when both hold: the newest comment that parked it is"
    " a wake's comment and gives only the session's environment or `Mode: offline` as the reason,"
    " and every comment after it is a wake's comment and gives no other reason; the picker can"
    " then take it.",
    "Any other issue keeps `needs-gcp`, one parked because the lab's own project is missing or by"
    " a comment that is not a wake's among them, and the owner lifts it.",
)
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

_LAB = f'[ -n "${{{VARIABLE}//[[:space:]]/}}" ]'
_NO_FOREIGN = f'[ -z "${{{FOREIGN}:-}}" ]'
REFUSED_CHECKS = {
    "semicolon": f"{_LAB} && {_NO_FOREIGN}; true",
    "and command": f"{_LAB} && {_NO_FOREIGN} && true",
    "or command": f"{_LAB} || true",
    "command substitution": f'{_LAB} && [ -z "${{{FOREIGN}:-}}$(true)" ]',
    "backtick": f'{_LAB} && [ -z "`true`" ]',
    "another variable": f'{_LAB} && [ -z "${{HOME:-}}" ]',
    "newline and command": f"{_LAB} && {_NO_FOREIGN}\ntrue",
}

Env = Mapping[str, str]
WORDS: dict[str, Callable[[Env, str], bool]] = {
    "unset": lambda env, name: name not in env,
    "set": lambda env, name: name in env,
    "empty": lambda env, name: env.get(name) == "",
    "non-empty": lambda env, name: bool(env.get(name, "")),
    "blank": lambda env, name: name in env and not env[name].strip(),
}
_CLAUSE = re.compile(rf"(?:(?:a )?`({VARIABLE}|{FOREIGN})` is )?({'|'.join(WORDS)})")
REFUSED_CLAUSES = {
    "not set": f"`{VARIABLE}` is not set",
    "whitespace": f"`{VARIABLE}` is whitespace",
    "and": f"`{VARIABLE}` is unset and a `{FOREIGN}` is set",
    "mode": "the Digest says `Mode: offline`",
}

WORD_CASES: dict[str, tuple[tuple[str | None, bool], ...]] = {
    "unset": ((None, True), ("", False), (" ", False), ("x", False)),
    "set": ((None, False), ("", True), (" ", True), ("x", True)),
    "empty": ((None, False), ("", True), (" ", False), ("x", False)),
    "non-empty": ((None, False), ("", False), (" ", True), ("x", True)),
    "blank": ((None, False), ("", True), (" ", True), ("\t", True), ("x", False)),
}
EARLIER_WORDING = f"`{VARIABLE}` is unset or empty or a `{FOREIGN}` is set"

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


def markdown_lines(path: Path) -> list[str]:
    """The file's lines as Markdown splits them: `read_text` turns CRLF and CR into LF, and the
    text is split at LF only (`str.splitlines` would also break at a form feed and other
    separators, which Markdown keeps inside a line)."""
    return path.read_text().split("\n")


def is_blank(line: str) -> bool:
    """Empty or only spaces and tabs: a line that ends a Markdown paragraph."""
    return re.fullmatch(r"[ \t]*", line) is not None


def paragraph_at(lines: list[str], anchor: str, where: str) -> list[str]:
    """The lines from the one line starting `anchor` up to the next blank line, after checking
    that the line directly above the anchor is empty, so no line above joins its paragraph."""
    start = lines.index(line_starting(lines, anchor, where))
    above = lines[start - 1] if start else None
    found = "the file's start" if above is None else repr(above)
    assert above == "", f"{where}: expected an empty line directly above {anchor!r}, found {found}"
    end = next((i for i in range(start, len(lines)) if is_blank(lines[i])), len(lines))
    return lines[start:end]


def between(line: str, before: str, after: str) -> str:
    """The text right after the one `before` on the line, up to the first `after` past it."""
    assert line.count(before) == 1, f"expected {before!r} once, on: {line}"
    rest = line.split(before, 1)[1]
    assert after in rest, f"expected {after!r} after {before!r}, on: {line}"
    return rest.split(after, 1)[0]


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


def test_the_cases_hold_own_and_foreign_environments() -> None:
    """The oracle answers both ways over the cases, so the comparisons below can fail."""
    assert any(own(env) for env in CASES)
    assert not all(own(env) for env in CASES)


def test_the_known_condition_check_has_the_allowed_shape() -> None:
    check = known_condition_check()
    assert SHELL_CHECK.fullmatch(check), f"the known condition's check is not allowed: {check!r}"


@pytest.mark.parametrize("check", REFUSED_CHECKS.values(), ids=REFUSED_CHECKS.keys())
def test_the_allowed_shape_refuses_more_than_the_tests(check: str) -> None:
    assert not SHELL_CHECK.fullmatch(check)


def test_a_check_of_another_shape_is_refused_before_bash_runs(tmp_path: Path) -> None:
    marker = tmp_path / "ran"
    with pytest.raises(AssertionError, match="refusing to run"):
        run_check(f"{_LAB} && touch {marker}", {VARIABLE: "the-lab"})
    assert not marker.exists()


@pytest.mark.parametrize("env", CASES, ids=repr)
def test_the_known_condition_check_passes_only_in_the_own_environment(env: dict[str, str]) -> None:
    ran = run_check(known_condition_check(), env)
    assert ran.returncode in (0, 1), ran.stderr
    assert (ran.returncode == 0) == own(env)


@pytest.mark.parametrize(
    "condition",
    [queue_condition, never_condition, own_condition],
    ids=["queue rule", "never line", "own environment"],
)
@pytest.mark.parametrize("env", CASES, ids=repr)
def test_the_written_condition_is_the_foreign_environment(
    condition: Callable[[], Callable[[Env], bool]], env: dict[str, str]
) -> None:
    assert condition()(env) == (not own(env))


@pytest.mark.parametrize("text", REFUSED_CLAUSES.values(), ids=REFUSED_CLAUSES.keys())
def test_the_reader_refuses_a_clause_outside_the_vocabulary(text: str) -> None:
    with pytest.raises(AssertionError, match="outside the vocabulary"):
        read_condition(text, "a probe")


def test_the_guardrail_names_the_own_environment() -> None:
    guardrail = line_starting(
        section(AGENTS, "## Guardrails"), "- **Own project only:**", "AGENTS.md, ## Guardrails"
    )
    missing = [phrase for phrase in GUARDRAIL_PHRASES if phrase not in guardrail]
    assert missing == [], f"the own-project guardrail lacks {missing}"


def test_the_words_tell_the_earlier_wording_apart() -> None:
    """The earlier lines called a blank lab variable `empty` and an empty `GCP_PROJECT` `set`;
    read word for word, that wording misjudges some case, so the reader cannot pass it."""
    earlier = read_condition(EARLIER_WORDING, "the earlier wording")
    assert any(earlier(env) != (not own(env)) for env in CASES)


@pytest.mark.parametrize("word", WORD_CASES, ids=WORD_CASES.keys())
def test_each_word_means_what_it_says(word: str) -> None:
    assert set(WORD_CASES) == set(WORDS)
    for value, expected in WORD_CASES[word]:
        env = {} if value is None else {"X": value}
        assert WORDS[word](env, "X") is expected, (word, value)


def test_the_own_environment_paragraph_is_its_condition_between_pinned_words() -> None:
    """The definition is one line: OWN_ANCHOR, OWN_BEFORE, the condition the reader checks, then
    OWN_TAIL (what blank means and which answer the decider prints where), with an empty line
    directly above and no other line in its paragraph."""
    lines = paragraph_at(markdown_lines(AUTOPILOT), OWN_ANCHOR, "autopilot.md")
    assert len(lines) == 1, f"expected the own-environment paragraph on one line: {lines}"
    line = lines[0]
    head = f"{OWN_ANCHOR} {OWN_BEFORE}"
    assert line.startswith(head), f"expected the paragraph to start {head!r}"
    condition = between(line, OWN_BEFORE, ";")
    assert line == f"{head}{condition}{OWN_TAIL}", f"expected the paragraph to end {OWN_TAIL!r}"


def test_the_give_back_paragraph_is_as_written() -> None:
    """The give-back rule, a wake's comment's author set included, is GIVEBACK_PARAGRAPH line for
    line, with an empty line directly above, and the set it names is the one the picker reads as
    owner input."""
    lines = paragraph_at(markdown_lines(AUTOPILOT), GIVEBACK_ANCHOR, "autopilot.md")
    assert lines == list(GIVEBACK_PARAGRAPH), "the give-back paragraph differs from the pin"
    assert frozenset({"OWNER", "MEMBER", "COLLABORATOR"}) == OWNER_INPUT


ABOVE_AN_ANCHOR = {
    "a sentence": "A session with a non-empty `GCP_PROJECT` also counts.",
    "only spaces": "   ",
    "only a tab": "\t",
    "trailing spaces": "A sentence.  ",
    "a list item": "- A list item.",
    "a quote": "> A quote.",
    "an HTML comment opener": "<!--",
}


@pytest.mark.parametrize("ending", ["\n", "\r\n", "\r"], ids=["LF", "CRLF", "CR"])
@pytest.mark.parametrize("line", ABOVE_AN_ANCHOR.values(), ids=ABOVE_AN_ANCHOR.keys())
def test_a_line_directly_above_an_anchor_fails_the_pin(
    tmp_path: Path, line: str, ending: str
) -> None:
    path = tmp_path / "profile.md"
    path.write_bytes(ending.join(["Before.", "", line, f"{OWN_ANCHOR} text.", ""]).encode())
    with pytest.raises(AssertionError, match="directly above"):
        paragraph_at(markdown_lines(path), OWN_ANCHOR, "a probe")


@pytest.mark.parametrize("ending", ["\n", "\r\n", "\r"], ids=["LF", "CRLF", "CR"])
def test_an_empty_line_above_an_anchor_passes_the_pin(tmp_path: Path, ending: str) -> None:
    """The control for the failures above: the same file with the line left out reads cleanly."""
    path = tmp_path / "profile.md"
    path.write_bytes(ending.join(["Before.", "", f"{OWN_ANCHOR} text.", "", "After."]).encode())
    assert paragraph_at(markdown_lines(path), OWN_ANCHOR, "a probe") == [f"{OWN_ANCHOR} text."]


def test_an_anchor_on_the_first_line_fails_the_pin(tmp_path: Path) -> None:
    path = tmp_path / "profile.md"
    path.write_text(f"{OWN_ANCHOR} text.\n")
    with pytest.raises(AssertionError, match="found the file's start"):
        paragraph_at(markdown_lines(path), OWN_ANCHOR, "a probe")


@pytest.mark.parametrize("separator", ["\f", "\v", "\x1c", "\x85", "\u2028"], ids=repr)
def test_a_separator_markdown_keeps_inside_a_line_joins_it(tmp_path: Path, separator: str) -> None:
    """`str.splitlines` breaks at these, which would put an empty line above the anchor; Markdown
    does not, so the inserted line stays above the anchor on the same line and the pin fails."""
    path = tmp_path / "profile.md"
    path.write_text(f"Before.\n\nA sentence.\n{separator}{OWN_ANCHOR} text.\n")
    assert f"A sentence.\n{separator}{OWN_ANCHOR}".splitlines()[-2] == ""
    with pytest.raises(AssertionError, match="expected one line starting"):
        paragraph_at(markdown_lines(path), OWN_ANCHOR, "a probe")


@pytest.mark.parametrize("separator", ["\f", "\v", "\x85", "\u00a0"], ids=repr)
def test_a_line_of_other_whitespace_does_not_end_the_paragraph(
    tmp_path: Path, separator: str
) -> None:
    """Markdown ends a paragraph only at a line that is empty or only spaces and tabs."""
    path = tmp_path / "profile.md"
    path.write_text(f"Before.\n\n{OWN_ANCHOR} text.\n{separator}\nA sentence.\n")
    assert paragraph_at(markdown_lines(path), OWN_ANCHOR, "a probe") == [
        f"{OWN_ANCHOR} text.",
        separator,
        "A sentence.",
    ]


GATE_ANCHOR = "**Running the gate:**"


def test_the_profile_says_a_wake_runs_the_gate_in_the_background_and_waits() -> None:
    """The gate outlasts a foreground call on cloud; the profile tells a wake to start it in the
    background and wait for it in the same turn, never reading a cut-off run as a result."""
    line = line_starting(section(AUTOPILOT, "## Gates"), GATE_ANCHOR, "autopilot.md, ## Gates")
    for phrase in (
        "`gate_stamp.sh -- make check`",
        "with `run_in_background`",
        "waits in the same turn for its completion notice",
        "does not end the turn while it runs",
        "a cut-off foreground run is never read as a result",
    ):
        assert phrase in line, phrase
