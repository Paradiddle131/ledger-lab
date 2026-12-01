"""The queue rule of `docs/agents/autopilot.md`, run by `platform/next_item.py` on fixture trackers.

Every tracker here is invented and offline, its issue numbers made up, with a fake `gh api` for the
live snapshot. Checked: the slice item first, in path order over epic order; then the other
sub-issues in epic order, before every leftovers issue, even one from an earlier epic; the leftovers
issue of one area as one item, only when nothing else is pickable; closed items and each skip label;
live, expired and handed-off claims, read with the skill's `claim.sh` patterns from any author; open
blockers from the body's section and from the relation, apart, and blockers in another repository;
an open PR that closes the item, and only owner-input PRs from this repository counted; stacking
only on a held PR that is not speculative; epics and the slice issue never picked; the Roadmap, the
slice issue and the Digest read only from owner-input issues; the Owner lane stopping the pick; the
profile's Queue section naming the command, the labels and the order; the live snapshot paged by
hand through `gh api` REST calls.

The slice waiting on the owner: off-slice work (the next sub-issue, else the leftovers) is picked
when every open slice item waits on the owner by each owner hold (`needs-owner`, `owner-machine`,
a held PR that closes it, a blocker waiting on the owner through two links, by the body and the
relation), and the hold is kept when any slice item waits on something else: a live claim,
`needs-gcp`, `blocked`, a missing `ready` with no owner hold of its own, an open PR not held, a
speculative held PR, a blocker that does not wait on the owner, is missing, is in another
repository or closes a cycle, or an item whose details the live snapshot could not read. The live
snapshot reads the slice items and their blockers transitively beyond the candidates.

The queue-rule line of `ARCHITECTURE.md` is pinned by phrases (QUEUE_LINE_ORDER and the hold,
owner and rejected phrases), in the order of the profile's numbered steps, and two earlier
wordings of it are refused. Not checked: the line's prose outside the pinned phrases, nor that a
phrase means what the code does beyond the profile's steps it is paired with.
"""

import re
import subprocess
from collections.abc import Iterable, Mapping
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from next_item import (
    COMMAND,
    FIRST_EPIC_ITEM,
    FIRST_LEFTOVER,
    GH_TIMEOUT_S,
    LEFTOVER,
    RULE_EPIC,
    RULE_LEFTOVER,
    RULE_NAMED,
    RULE_SLICE,
    RULE_SLICE_OFF_PATH,
    SLICE,
    SLICE_ON_OWNER,
    SLICE_WAITS,
    Comment,
    Issue,
    Pick,
    PullRequest,
    Tracker,
    TrackerError,
    blocked_by_section,
    build_tracker,
    closes,
    gh_get,
    main,
    origin_repo,
    owner_lane,
    pick,
    slice_path,
)

REPO = Path(__file__).resolve().parents[2]
PROFILE = REPO / "docs" / "agents" / "autopilot.md"
REPO_NAME = "example-owner/example-repo"
NOW = datetime(2026, 1, 10, 12, 0, tzinfo=UTC)

ROADMAP = 900
GROUND_RULES = 901  # the first epic
ACCESS = 903
AGENT = 905
SLICE_ISSUE = 909

LEFTOVERS = 911  # `Review leftovers: platform`, under the first epic
GROUND_ITEM = 912  # an ordinary ready item under the first epic
ACCESS_STEP = 931  # a slice step under the access epic
AGENT_STEP = 951  # a slice step under the agent epic
AGENT_STEP_LATER = 952
OTHER = 990  # an issue outside every epic
CLOSED_STEP = 999  # a path step already closed: an empty path is written as this one alone
# The labels the profile names, written out here rather than read from the module under test.
SKIPPED = ("needs-gcp", "needs-owner", "blocked", "owner-machine")
HOLDS = ("owner-merges", "needs-local-verify")
OWNER_HOLDS = ("needs-owner", "owner-machine")
FOREIGN_REPO = "other-owner/other-repo"


def ref(number: int) -> str:
    return "#" + str(number)


def path_body(numbers: Iterable[int]) -> str:
    rows = "\n".join(
        f"| {step} | {ref(n)} A step | a control | none |" for step, n in enumerate(numbers, 1)
    )
    return (
        "One question end to end.\n\n<details>\n"
        "<summary>The path, in dependency order</summary>\n\n"
        "| # | Step | Control it proves | Depends on |\n|---|---|---|---|\n"
        f"{rows}\n\nNotes:\n- a note naming {ref(OTHER)}\n</details>\n"
    )


def issue(number: int, *labels: str, title: str = "", body: str = "", **rest: Any) -> Issue:
    rest.setdefault("author_association", "OWNER")
    return Issue(number, title or f"Item {number}", labels=frozenset(labels), body=body, **rest)


def pr(
    number: int,
    body: str = "",
    *labels: str,
    title: str = "a change",
    head: str = "claude/elsewhere",
    author: str = "OWNER",
    head_repo: str = REPO_NAME,
) -> PullRequest:
    return PullRequest(number, title, body, head, frozenset(labels), author, head_repo)


def claimed(hours_ago: float, association: str = "OWNER", word: str = "claimed") -> Comment:
    at = NOW - timedelta(hours=hours_ago)
    return Comment(
        f"🤖 {word} {at:%Y-%m-%dT%H:%MZ} 1a2b3c4d https://example.invalid", at, association
    )


def handoff(hours_ago: float, association: str = "OWNER") -> Comment:
    at = NOW - timedelta(hours=hours_ago)
    return Comment(f"🤖 Handoff — {at:%Y-%m-%dT%H:%MZ} — **parked**", at, association)


def tracker(
    *items: Issue,
    path: Iterable[int] = (AGENT_STEP,),
    under: Mapping[int, Iterable[int]] | None = None,
    pulls: Iterable[PullRequest] = (),
    lane: str | None = None,
) -> Tracker:
    """A Roadmap of the three epics and the slice issue; `under` places items under epics (by
    default each fixture item under its usual epic)."""
    placed = {
        GROUND_RULES: [LEFTOVERS, GROUND_ITEM],
        ACCESS: [ACCESS_STEP],
        AGENT: [AGENT_STEP, AGENT_STEP_LATER],
        SLICE_ISSUE: [],
    }
    if under is not None:
        placed |= {epic: list(numbers) for epic, numbers in under.items()}
    issues = {
        ROADMAP: issue(ROADMAP, title="Roadmap"),
        GROUND_RULES: issue(GROUND_RULES, "platform", "epic", title="Ground rules"),
        ACCESS: issue(ACCESS, "access", "epic", title="Access"),
        AGENT: issue(AGENT, "agent", "epic", title="Agent"),
        SLICE_ISSUE: issue(
            SLICE_ISSUE,
            "agent",
            "epic",
            title="Thin slice: one question",
            body=path_body(tuple(path) or (CLOSED_STEP,)),
        ),
    }
    issues |= {item.number: item for item in items}
    epics = (GROUND_RULES, ACCESS, AGENT, SLICE_ISSUE)
    sub_issues = {epic: tuple(n for n in placed.get(epic, ()) if n in issues) for epic in epics}
    return Tracker(REPO_NAME, epics, sub_issues, issues, tuple(pulls), lane)


LEFTOVERS_ISSUE = issue(
    LEFTOVERS,
    "platform",
    LEFTOVER,
    "ready",
    title="Review leftovers: platform",
    body="- [ ] a finding\n- [ ] another finding\n",
)
GROUND = issue(GROUND_ITEM, "platform", "ready")
ACCESS_SLICE = issue(ACCESS_STEP, "access", SLICE, "ready")
AGENT_SLICE = issue(AGENT_STEP, "agent", SLICE, "ready")
AGENT_SLICE_LATER = issue(AGENT_STEP_LATER, "agent", SLICE, "ready")


def test_a_ready_slice_item_comes_before_a_ready_leftover_in_the_first_epic() -> None:
    chosen = pick(tracker(LEFTOVERS_ISSUE, GROUND, AGENT_SLICE), NOW)
    assert (chosen.number, chosen.rule) == (AGENT_STEP, RULE_SLICE)


def test_while_the_slice_has_an_open_item_none_pickable_nothing_off_the_slice_is_picked() -> None:
    """A step held by something not the owner keeps the wake off the ordinary item and the
    leftovers alike."""
    held = replace(AGENT_SLICE, labels=AGENT_SLICE.labels | {"needs-gcp"})
    chosen = pick(tracker(LEFTOVERS_ISSUE, GROUND, held), NOW)
    assert chosen.number is None
    assert chosen.rule == f"{SLICE_WAITS} (open: {ref(AGENT_STEP)})"
    assert dict(chosen.skipped)[AGENT_STEP] == "labelled `needs-gcp`"


def test_an_open_slice_labelled_item_off_the_path_also_holds_off_slice_work() -> None:
    off_path = replace(ACCESS_SLICE, labels=ACCESS_SLICE.labels | {"needs-gcp"})
    chosen = pick(tracker(LEFTOVERS_ISSUE, GROUND, off_path, path=()), NOW)
    assert chosen.number is None
    assert chosen.rule == f"{SLICE_WAITS} (open: {ref(ACCESS_STEP)})"


def test_a_slice_issue_outside_every_epic_is_picked_rather_than_holding_the_queue() -> None:
    """It counts toward the hold, so step 3 takes it: a hold no step can lift would stall every
    wake."""
    done = replace(AGENT_SLICE, state="closed")
    orphan = issue(OTHER, "platform", SLICE, "ready")
    chosen = pick(tracker(LEFTOVERS_ISSUE, GROUND, done, orphan), NOW)
    assert (chosen.number, chosen.rule) == (OTHER, RULE_SLICE_OFF_PATH)
    held = replace(orphan, labels=orphan.labels | {"needs-gcp"})
    chosen = pick(tracker(LEFTOVERS_ISSUE, GROUND, done, held), NOW)
    assert chosen.number is None
    assert dict(chosen.skipped)[OTHER] == "labelled `needs-gcp`"


def test_a_slice_issue_in_an_epic_comes_before_one_outside_every_epic() -> None:
    orphan = issue(OTHER, "platform", SLICE, "ready")
    chosen = pick(tracker(ACCESS_SLICE, orphan, path=()), NOW)
    assert (chosen.number, chosen.rule) == (ACCESS_STEP, RULE_SLICE_OFF_PATH)


def test_once_every_slice_item_is_closed_a_roadmap_item_comes_before_the_leftovers() -> None:
    """The leftovers issue sits before the ordinary item in the first epic."""
    done = replace(AGENT_SLICE, state="closed")
    chosen = pick(tracker(LEFTOVERS_ISSUE, GROUND, done), NOW)
    assert (chosen.number, chosen.rule) == (GROUND_ITEM, RULE_EPIC)


def test_other_items_come_before_leftovers_even_from_a_later_epic() -> None:
    """The leftovers issue sits in the first epic; the ordinary item in a later one."""
    item = issue(AGENT_STEP_LATER, "agent", "ready")
    placed = {GROUND_RULES: [LEFTOVERS], AGENT: [AGENT_STEP_LATER]}
    chosen = pick(tracker(LEFTOVERS_ISSUE, item, path=(), under=placed), NOW)
    assert (chosen.number, chosen.rule) == (AGENT_STEP_LATER, RULE_EPIC)


def test_with_nothing_else_pickable_the_leftovers_of_one_area_are_one_item() -> None:
    held = replace(GROUND, labels=GROUND.labels | {"blocked"})
    chosen = pick(tracker(LEFTOVERS_ISSUE, held, path=()), NOW)
    assert (chosen.number, chosen.rule) == (LEFTOVERS, RULE_LEFTOVER)
    assert GROUND_ITEM in dict(chosen.skipped)


def test_leftovers_go_in_epic_order() -> None:
    later = issue(LEFTOVERS + 50, "agent", LEFTOVER, "ready", title="Review leftovers: agent")
    placed = {GROUND_RULES: [LEFTOVERS], AGENT: [later.number]}
    chosen = pick(tracker(later, LEFTOVERS_ISSUE, path=(), under=placed), NOW)
    assert chosen.number == LEFTOVERS


def test_with_nothing_on_the_path_or_left_over_the_first_sub_issue_in_epic_order() -> None:
    access_item = issue(ACCESS_STEP, "access", "ready")
    chosen = pick(tracker(GROUND, access_item, path=()), NOW)
    assert (chosen.number, chosen.rule) == (GROUND_ITEM, RULE_EPIC)


def test_path_order_wins_over_epic_order() -> None:
    """The access epic comes first, but the path lists the agent step first."""
    chosen = pick(tracker(ACCESS_SLICE, AGENT_SLICE, path=(AGENT_STEP, ACCESS_STEP)), NOW)
    assert chosen.number == AGENT_STEP
    chosen = pick(tracker(ACCESS_SLICE, AGENT_SLICE, path=(ACCESS_STEP, AGENT_STEP)), NOW)
    assert chosen.number == ACCESS_STEP


def test_a_later_path_step_is_taken_when_an_earlier_one_is_not_pickable() -> None:
    first = replace(AGENT_SLICE, labels=frozenset({"agent", SLICE}))  # not ready
    chosen = pick(tracker(first, AGENT_SLICE_LATER, path=(AGENT_STEP, AGENT_STEP_LATER)), NOW)
    assert chosen.number == AGENT_STEP_LATER
    assert dict(chosen.skipped)[AGENT_STEP] == "not labelled `ready`"


@pytest.mark.parametrize("label", [*SKIPPED, "blocked: upstream", "blocked: org"])
def test_each_skip_label_leaves_the_item(label: str) -> None:
    skipped = replace(AGENT_SLICE, labels=AGENT_SLICE.labels | {label})
    chosen = pick(tracker(skipped, AGENT_SLICE_LATER, path=(AGENT_STEP, AGENT_STEP_LATER)), NOW)
    assert chosen.number == AGENT_STEP_LATER
    assert dict(chosen.skipped)[AGENT_STEP] == f"labelled `{label}`"


def test_a_closed_item_still_labelled_ready_is_not_picked() -> None:
    """Closed sub-issues keep their `ready` label on the live tracker."""
    closed = replace(AGENT_SLICE, state="closed")
    chosen = pick(tracker(closed, AGENT_SLICE_LATER, path=(AGENT_STEP, AGENT_STEP_LATER)), NOW)
    assert chosen.number == AGENT_STEP_LATER
    assert AGENT_STEP not in dict(chosen.skipped)  # a closed step is no slice item
    done = replace(GROUND, state="closed")
    assert pick(tracker(done, path=()), NOW).number is None


def test_ready_with_research_is_pickable() -> None:
    research = replace(AGENT_SLICE, labels=AGENT_SLICE.labels | {"research"})
    assert pick(tracker(research), NOW).number == AGENT_STEP


def with_comments(*comments: Comment) -> Tracker:
    return tracker(
        replace(AGENT_SLICE, comments=comments),
        AGENT_SLICE_LATER,
        path=(AGENT_STEP, AGENT_STEP_LATER),
    )


@pytest.mark.parametrize(
    ("comments", "live"),
    [
        ((claimed(1),), True),
        ((claimed(2.9),), True),
        ((claimed(3),), False),
        ((claimed(4),), False),
        ((claimed(1), handoff(0.5)), False),
        ((claimed(5), claimed(1, word="still on it")), True),
        ((claimed(2), handoff(1.5), claimed(1)), True),
        ((claimed(1, association="NONE"),), True),
        ((claimed(1), handoff(0.5, association="CONTRIBUTOR")), False),
        ((Comment("a note: claimed 2026-01-10T11:00Z 1a2b3c4d", NOW, "OWNER"),), False),
    ],
    ids=[
        "an hour old",
        "just under three hours",
        "three hours",
        "expired",
        "handed off",
        "renewed",
        "claimed again after a handoff",
        "a claim by any author counts, by claim.sh's patterns",
        "a handoff by any author ends it, by claim.sh's patterns",
        "a comment that only mentions a claim",
    ],
)
def test_a_live_claim_leaves_the_item(comments: tuple[Comment, ...], live: bool) -> None:
    chosen = pick(with_comments(*comments), NOW)
    assert chosen.number == (AGENT_STEP_LATER if live else AGENT_STEP)
    if live:
        assert dict(chosen.skipped)[AGENT_STEP].startswith("claimed at ")


BLOCKER = 980


def blocked_in_body(number: int) -> str:
    return (
        f"Do it.\n\n## Blocked by\n\n- {ref(number)} the step before\n\n<details>\n"
        f"<summary>Sources</summary>\n\nSee {ref(OTHER)}.\n</details>\n"
    )


@pytest.mark.parametrize("state", ["open", "closed"])
def test_a_blocker_in_the_body_section_holds_the_item_while_open(state: str) -> None:
    item = replace(AGENT_SLICE, body=blocked_in_body(BLOCKER))
    blocker = issue(BLOCKER, title="The step before", state=state)
    chosen = pick(
        tracker(item, blocker, AGENT_SLICE_LATER, path=(AGENT_STEP, AGENT_STEP_LATER)), NOW
    )
    assert chosen.number == (AGENT_STEP_LATER if state == "open" else AGENT_STEP)


@pytest.mark.parametrize("state", ["open", "closed"])
def test_a_blocker_in_the_relation_holds_the_item_while_open(state: str) -> None:
    item = replace(AGENT_SLICE, blocked_by=(BLOCKER,))
    blocker = issue(BLOCKER, state=state)
    chosen = pick(
        tracker(item, blocker, AGENT_SLICE_LATER, path=(AGENT_STEP, AGENT_STEP_LATER)), NOW
    )
    assert chosen.number == (AGENT_STEP_LATER if state == "open" else AGENT_STEP)


def test_a_blocker_the_snapshot_lacks_holds_the_item() -> None:
    item = replace(AGENT_SLICE, blocked_by=(BLOCKER,))
    chosen = pick(tracker(item), NOW)
    assert chosen.number is None
    assert "lacks" in dict(chosen.skipped)[AGENT_STEP]


def test_the_body_section_ends_at_the_next_block() -> None:
    """The reference inside `<details>` after the section is no blocker."""
    assert blocked_by_section(blocked_in_body(BLOCKER), REPO_NAME) == ((BLOCKER,), ())
    url = f"## Blocked by\n- https://github.com/{REPO_NAME}/issues/{BLOCKER}\n## Next\n{ref(OTHER)}"
    assert blocked_by_section(url, REPO_NAME) == ((BLOCKER,), ())
    short = f"## Blocked by\n- {REPO_NAME}{ref(BLOCKER)}\n"
    assert blocked_by_section(short, REPO_NAME) == ((BLOCKER,), ())
    assert blocked_by_section("## Blocked by\n\n- none\n", REPO_NAME) == ((), ())


@pytest.mark.parametrize(
    "line",
    [
        f"- {FOREIGN_REPO}{ref(BLOCKER)} upstream",
        f"- https://github.com/{FOREIGN_REPO}/issues/{BLOCKER}",
    ],
    ids=["short reference", "issue URL"],
)
def test_a_blocker_in_another_repository_in_the_body_holds_the_item(line: str) -> None:
    """Never read as this repository's issue of the same number, which here is closed."""
    body = f"Do it.\n\n## Blocked by\n\n{line}\n"
    assert blocked_by_section(body, REPO_NAME) == ((), (f"{FOREIGN_REPO}{ref(BLOCKER)}",))
    item = replace(AGENT_SLICE, body=body)
    chosen = pick(tracker(item, issue(BLOCKER, state="closed")), NOW)
    assert chosen.number is None
    assert dict(chosen.skipped)[AGENT_STEP] == (
        f"blocked by {FOREIGN_REPO}{ref(BLOCKER)}, in another repository"
    )


def test_a_blocker_in_another_repository_in_the_relation_holds_the_item() -> None:
    item = replace(AGENT_SLICE, foreign_blocked_by=(f"{FOREIGN_REPO}{ref(BLOCKER)}",))
    chosen = pick(tracker(item), NOW)
    assert chosen.number is None
    assert "in another repository" in dict(chosen.skipped)[AGENT_STEP]


@pytest.mark.parametrize(
    ("closing", "stacks"),
    [
        (pr(970, f"Closes {ref(BLOCKER)}", "owner-merges"), True),
        (pr(970, f"Closes {ref(BLOCKER)}", "needs-local-verify"), True),
        (pr(970, f"Fixes {ref(BLOCKER)}", title="[speculative: a = b]"), False),
        (pr(970, f"Fixes {ref(BLOCKER)}", "owner-merges", title="[speculative: a = b]"), False),
        (pr(970, f"Closes {ref(BLOCKER)}"), False),
        (pr(970, f"Closes {ref(BLOCKER)}", "owner-merges", author="NONE"), False),
        (pr(970, f"Closes {ref(BLOCKER)}", "owner-merges", head_repo="a-fork/example-repo"), False),
    ],
    ids=[
        "owner-merges",
        "needs-local-verify",
        "speculative, never stacked on",
        "speculative with a hold label, never stacked on",
        "not held",
        "held, by an outsider",
        "held, from a fork",
    ],
)
def test_an_open_blocker_with_a_held_pr_is_stacked_on(closing: PullRequest, stacks: bool) -> None:
    item = replace(AGENT_SLICE, blocked_by=(BLOCKER,))
    blocker = issue(BLOCKER)
    chosen = pick(tracker(item, blocker, pulls=[closing]), NOW)
    assert chosen.number == (AGENT_STEP if stacks else None)
    assert chosen.stack_on == ((970,) if stacks else ())


@pytest.mark.parametrize(
    ("body", "head", "closing"),
    [
        (f"Closes {ref(AGENT_STEP)}", "claude/elsewhere", True),
        (f"resolved: {ref(AGENT_STEP)}", "claude/elsewhere", True),
        (f"Fixes {REPO_NAME}{ref(AGENT_STEP)}", "claude/elsewhere", True),
        ("", f"claude/{AGENT_STEP}-the-step", True),
        (f"Closes https://github.com/{REPO_NAME}/issues/{AGENT_STEP}", "claude/elsewhere", True),
        (f"Fixes {FOREIGN_REPO}{ref(AGENT_STEP)}", "claude/elsewhere", False),
        (
            f"Closes https://github.com/{FOREIGN_REPO}/issues/{AGENT_STEP}",
            "claude/elsewhere",
            False,
        ),
        (f"Refs {ref(AGENT_STEP)}", "claude/elsewhere", False),
        ("", f"claude/{AGENT_STEP}0-another", False),
    ],
)
def test_an_open_pr_that_closes_the_item_leaves_it(body: str, head: str, closing: bool) -> None:
    change = pr(970, body, head=head)
    assert (AGENT_STEP in closes(change, REPO_NAME)) == closing
    chosen = pick(
        tracker(
            AGENT_SLICE, AGENT_SLICE_LATER, path=(AGENT_STEP, AGENT_STEP_LATER), pulls=[change]
        ),
        NOW,
    )
    assert chosen.number == (AGENT_STEP_LATER if closing else AGENT_STEP)


@pytest.mark.parametrize(
    ("change", "closing"),
    [
        (
            pr(
                970,
                f"Refs {ref(AGENT_STEP)}",
                title="[speculative: a = b]",
                head=f"claude/{AGENT_STEP}-a",
            ),
            False,
        ),
        (
            pr(
                970,
                f"Closes {ref(AGENT_STEP)}",
                title="[speculative: a = b]",
                head=f"claude/{AGENT_STEP}-a",
            ),
            True,
        ),
        (pr(970, f"Refs {ref(AGENT_STEP)}", title="a = b", head=f"claude/{AGENT_STEP}-a"), True),
    ],
    ids=["speculative on the item branch", "speculative with a closing keyword", "not speculative"],
)
def test_a_speculative_pr_closes_its_issue_only_by_a_closing_keyword(
    change: PullRequest, closing: bool
) -> None:
    """A speculative PR only refers to its issue: its `claude/<n>-…` branch closes nothing."""
    assert (AGENT_STEP in closes(change, REPO_NAME)) == closing
    chosen = pick(tracker(AGENT_SLICE, LEFTOVERS_ISSUE, pulls=[change]), NOW)
    assert chosen.number == (None if closing else AGENT_STEP)


@pytest.mark.parametrize(
    "change",
    [
        pr(970, f"Closes {ref(AGENT_STEP)}", author="NONE"),
        pr(970, f"Closes {ref(AGENT_STEP)}", author="CONTRIBUTOR"),
        pr(970, f"Closes {ref(AGENT_STEP)}", head_repo="a-fork/example-repo"),
        pr(970, f"Closes {ref(AGENT_STEP)}", head_repo=""),
    ],
    ids=["an outsider", "a contributor", "from a fork", "from a deleted fork"],
)
def test_a_pr_that_is_no_owner_input_from_this_repository_does_not_count(
    change: PullRequest,
) -> None:
    chosen = pick(tracker(AGENT_SLICE, pulls=[change]), NOW)
    assert chosen.number == AGENT_STEP


def test_epics_and_the_slice_issue_are_never_picked() -> None:
    """Both labelled `ready` and `slice`, on the path, under an epic and named by the prompt."""
    t = tracker(path=(SLICE_ISSUE, AGENT), under={GROUND_RULES: [AGENT, SLICE_ISSUE]})
    labels = frozenset({"agent", "epic", SLICE, "ready"})
    issues = dict(t.issues) | {
        AGENT: replace(t.issues[AGENT], labels=labels),
        SLICE_ISSUE: replace(t.issues[SLICE_ISSUE], labels=labels),
    }
    t = replace(t, issues=issues)
    for named in (None, AGENT, SLICE_ISSUE):
        chosen = pick(t, NOW, named)
        assert chosen.number is None
        assert chosen.rule == "nothing pickable"
    assert dict(pick(t, NOW).skipped) == {SLICE_ISSUE: "an epic", AGENT: "an epic"}
    no_epic_label = replace(
        t,
        issues=issues
        | {SLICE_ISSUE: replace(issues[SLICE_ISSUE], labels=frozenset({SLICE, "ready"}))},
    )
    assert dict(pick(no_epic_label, NOW).skipped)[SLICE_ISSUE] == "the slice issue itself"


def test_an_issue_outside_every_epic_and_the_path_is_not_picked() -> None:
    assert pick(tracker(issue(OTHER, "ready")), NOW).number is None


def test_a_named_issue_comes_first_when_pickable() -> None:
    t = tracker(AGENT_SLICE, GROUND)
    assert (pick(t, NOW, GROUND_ITEM).number, pick(t, NOW, GROUND_ITEM).rule) == (
        GROUND_ITEM,
        RULE_NAMED,
    )
    held = replace(GROUND, labels=GROUND.labels | {"needs-gcp"})
    chosen = pick(tracker(AGENT_SLICE, held), NOW, GROUND_ITEM)
    assert (chosen.number, chosen.rule) == (AGENT_STEP, RULE_SLICE)
    assert f"the named {ref(GROUND_ITEM)} is not pickable: labelled `needs-gcp`" in chosen.warnings


@pytest.mark.parametrize("lane", [None, "", "none", "None"])
def test_no_owner_lane_lets_the_pick_run(lane: str | None) -> None:
    assert pick(tracker(AGENT_SLICE, lane=lane), NOW).number == AGENT_STEP


def test_an_owner_lane_stops_the_pick() -> None:
    chosen = pick(tracker(AGENT_SLICE, lane="the agent epic — agent/**"), NOW)
    assert chosen.number is None
    assert "Owner lane" in chosen.rule


DIGEST_HELP = (
    "\nThe steering lines above steer the wakes.\n"
    "- `Owner lane: <epics or issues> — <path globs>`: the owner's attended work.\n"
)


@pytest.mark.parametrize(
    ("body", "lane"),
    [
        ("Mode: full\nOwner lane: none\n" + DIGEST_HELP, "none"),
        (
            "Mode: full\nOwner lane: the agent epic — agent/**\n" + DIGEST_HELP,
            "the agent epic — agent/**",
        ),
        ("Mode: full\n" + DIGEST_HELP, None),
        ("", None),
    ],
    ids=["none", "a lane", "no lane line", "an empty body"],
)
def test_the_owner_lane_is_read_from_its_line(body: str, lane: str | None) -> None:
    assert owner_lane(body) == lane


@pytest.mark.parametrize(
    "body",
    [
        "Mode: full\n- Owner lane: none\n",
        "Mode: full\n**Owner lane:** none\n",
        "Mode: full\nowner lane: none\n",
        "Mode: full\nThe Owner lane is the agent epic\n",
        "Mode: full\nOwner lane: none\n\nMore.\n\nOwner lane: agent/**\n",
        "Mode: full\n\nLater: * Owner lane - agent/**\n> Owner lane: agent/**\n",
    ],
    ids=["a bullet", "bold", "lower case", "prose in the steering lines", "two lines", "quoted"],
)
def test_an_owner_lane_line_that_cannot_be_read_stops_the_pick(body: str) -> None:
    lane = owner_lane(body)
    assert lane is not None and lane.startswith("unreadable: ")
    chosen = pick(tracker(AGENT_SLICE, lane=lane), NOW)
    assert chosen.number is None
    assert "Owner lane" in chosen.rule


def test_the_path_is_read_in_row_order_from_the_live_shape() -> None:
    body = path_body([957, 9162, 958])
    assert slice_path(body) == (957, 9162, 958)


TABLE_HEAD = "<summary>The path</summary>\n\n| # | Step |\n|---|---|\n"


@pytest.mark.parametrize(
    "body",
    [
        "no table here",
        "<summary>The path</summary>\n\nno table\n",
        f"{TABLE_HEAD}| one | {ref(957)} a step |\n",
        f"{TABLE_HEAD}| 1 | a step without its issue |\n",
        f"{TABLE_HEAD}| 1 | {ref(957)} a |\n| 2 | {ref(957)} b |\n",
    ],
    ids=["no path", "no table", "a step that is no number", "a row with no issue", "twice"],
)
def test_a_path_that_cannot_be_read_is_an_error(body: str) -> None:
    with pytest.raises(TrackerError):
        slice_path(body)


def test_two_slice_issues_are_an_error() -> None:
    second = issue(
        SLICE_ISSUE + 1, "epic", title="Thin slice: another", body=path_body([AGENT_STEP])
    )
    with pytest.raises(TrackerError, match="more than one"):
        pick(tracker(AGENT_SLICE, second), NOW)


@pytest.mark.parametrize("association", ["NONE", "CONTRIBUTOR", "FIRST_TIME_CONTRIBUTOR", ""])
def test_a_slice_issue_no_owner_input_opened_is_not_read(association: str) -> None:
    """A stranger's `Thin slice` issue neither sets the path nor makes the owner's ambiguous."""
    stranger = issue(
        SLICE_ISSUE + 1,
        title="Thin slice: mine first",
        body=path_body([GROUND_ITEM]),
        author_association=association,
    )
    chosen = pick(tracker(AGENT_SLICE, GROUND, stranger), NOW)
    assert (chosen.number, chosen.rule) == (AGENT_STEP, RULE_SLICE)


def test_no_slice_issue_leaves_every_slice_item_off_the_path_and_says_so() -> None:
    t = tracker(LEFTOVERS_ISSUE, AGENT_SLICE)
    t = replace(t, issues={n: i for n, i in t.issues.items() if n != SLICE_ISSUE})
    chosen = pick(t, NOW)
    assert (chosen.number, chosen.rule) == (AGENT_STEP, RULE_SLICE_OFF_PATH)
    assert any("no open issue titled" in w for w in chosen.warnings)
    held = replace(AGENT_SLICE, labels=AGENT_SLICE.labels | {"needs-gcp"})
    t = replace(t, issues=dict(t.issues) | {AGENT_STEP: held})
    assert pick(t, NOW).number is None
    done = replace(AGENT_SLICE, state="closed")
    t = replace(t, issues=dict(t.issues) | {AGENT_STEP: done})
    assert pick(t, NOW).number == LEFTOVERS


def test_the_labels_and_the_path_disagreeing_are_warned() -> None:
    unlabelled = replace(AGENT_SLICE, labels=frozenset({"agent", "ready"}))
    off_path = replace(ACCESS_SLICE)
    chosen = pick(tracker(unlabelled, off_path, path=(AGENT_STEP,)), NOW)
    assert any(
        f"{ref(AGENT_STEP)} is on the slice path but not labelled" in w for w in chosen.warnings
    )
    assert any(f"{ref(ACCESS_STEP)} is labelled `slice` but not on" in w for w in chosen.warnings)
    # A path step is taken whatever its labels, before the labelled one off the path.
    assert (chosen.number, chosen.rule) == (AGENT_STEP, RULE_SLICE)
    held = replace(unlabelled, labels=unlabelled.labels | {"needs-owner"})
    chosen = pick(tracker(held, off_path, path=(AGENT_STEP,)), NOW)
    assert (chosen.number, chosen.rule) == (ACCESS_STEP, RULE_SLICE_OFF_PATH)


def test_a_path_step_without_the_slice_label_is_picked_rather_than_holding_the_queue() -> None:
    """It counts toward the hold, so step 2 takes it; held, it holds and is named."""
    step = issue(AGENT_STEP, "agent", "ready")
    chosen = pick(tracker(LEFTOVERS_ISSUE, GROUND, step), NOW)
    assert (chosen.number, chosen.rule) == (AGENT_STEP, RULE_SLICE)
    held = replace(step, labels=step.labels | {"needs-gcp"})
    chosen = pick(tracker(LEFTOVERS_ISSUE, GROUND, held), NOW)
    assert chosen.number is None
    assert chosen.rule == f"{SLICE_WAITS} (open: {ref(AGENT_STEP)})"


def test_the_slice_issue_without_the_epic_label_neither_holds_nor_is_picked() -> None:
    """Labelled `slice` and `ready`, on its own path: it is no slice item, so the queue moves on."""
    done = replace(AGENT_SLICE, state="closed")
    t = tracker(LEFTOVERS_ISSUE, GROUND, done, path=(SLICE_ISSUE, AGENT_STEP))
    bare = replace(t.issues[SLICE_ISSUE], labels=frozenset({"agent", SLICE, "ready"}))
    t = replace(t, issues=dict(t.issues) | {SLICE_ISSUE: bare})
    chosen = pick(t, NOW)
    assert (chosen.number, chosen.rule) == (GROUND_ITEM, RULE_EPIC)
    assert SLICE_ISSUE not in dict(chosen.skipped)


def test_a_slice_issue_off_the_path_that_blocks_a_step_comes_before_leftovers() -> None:
    """A leftover that blocks a path step gets `slice`: it is taken before every leftover and
    every ordinary item, though its epic comes after theirs."""
    blocker = issue(
        ACCESS_STEP, "access", LEFTOVER, SLICE, "ready", title="Review leftovers: access"
    )
    step = replace(AGENT_SLICE, body=blocked_in_body(ACCESS_STEP))
    chosen = pick(tracker(LEFTOVERS_ISSUE, GROUND, blocker, step, path=(AGENT_STEP,)), NOW)
    assert (chosen.number, chosen.rule) == (ACCESS_STEP, RULE_SLICE_OFF_PATH)
    assert dict(chosen.skipped)[AGENT_STEP] == f"blocked by {ref(ACCESS_STEP)}, open"
    assert any(f"{ref(ACCESS_STEP)} is labelled `slice` but not on" in w for w in chosen.warnings)


# The slice waiting on the owner: off-slice work then goes on.

STEP_BRANCH = f"claude/{AGENT_STEP}-the-step"


def owner_held(*labels: str, ready: bool = False, **rest: Any) -> Issue:
    """The agent step with these labels, `ready` dropped unless asked, as the profile swaps it."""
    kept = {"agent", SLICE, *labels} | ({"ready"} if ready else set())
    return replace(AGENT_SLICE, labels=frozenset(kept), **rest)


def assert_off_slice(chosen: Pick, number: int, waits: dict[int, str]) -> None:
    held_items = "; ".join(f"{ref(n)}: {why}" for n, why in sorted(waits.items()))
    assert chosen.number == number
    assert chosen.rule.startswith(f"{SLICE_ON_OWNER} ({held_items})")


@pytest.mark.parametrize(
    ("step", "pulls", "why"),
    [
        (owner_held("needs-owner"), [], "labelled `needs-owner`"),
        (owner_held("needs-owner", ready=True), [], "labelled `needs-owner`"),
        (owner_held("owner-machine", ready=True), [], "labelled `owner-machine`"),
        (owner_held("owner-machine"), [], "labelled `owner-machine`"),
        (
            owner_held(ready=True),
            [pr(970, "", "owner-merges", head=STEP_BRANCH)],
            f"PR {ref(970)} is held",
        ),
        (
            owner_held(ready=True),
            [pr(970, f"Closes {ref(AGENT_STEP)}", "needs-local-verify")],
            f"PR {ref(970)} is held",
        ),
        (
            owner_held(),
            [pr(970, "", "owner-merges", head=STEP_BRANCH)],
            f"PR {ref(970)} is held",
        ),
    ],
    ids=[
        "needs-owner in place of ready",
        "needs-owner beside ready",
        "owner-machine beside ready",
        "owner-machine alone",
        "a PR held for the owner's merge",
        "a PR held for local verification",
        "a held PR, ready dropped",
    ],
)
def test_a_slice_waiting_only_on_the_owner_lets_the_next_roadmap_item_through(
    step: Issue, pulls: list[PullRequest], why: str
) -> None:
    chosen = pick(tracker(LEFTOVERS_ISSUE, GROUND, step, pulls=pulls), NOW)
    assert_off_slice(chosen, GROUND_ITEM, {AGENT_STEP: why})
    assert chosen.rule.endswith(FIRST_EPIC_ITEM)
    assert AGENT_STEP in dict(chosen.skipped)


def test_a_slice_waiting_on_the_owner_lets_the_leftovers_through_last() -> None:
    held_ground = replace(GROUND, labels=GROUND.labels | {"blocked"})
    chosen = pick(tracker(LEFTOVERS_ISSUE, held_ground, owner_held("needs-owner")), NOW)
    assert_off_slice(chosen, LEFTOVERS, {AGENT_STEP: "labelled `needs-owner`"})
    assert chosen.rule.endswith(FIRST_LEFTOVER)
    nothing = replace(LEFTOVERS_ISSUE, labels=LEFTOVERS_ISSUE.labels | {"blocked"})
    chosen = pick(tracker(nothing, held_ground, owner_held("needs-owner")), NOW)
    assert chosen.number is None
    assert chosen.rule.startswith(SLICE_ON_OWNER)
    assert not chosen.rule.startswith(SLICE_WAITS)


def test_every_slice_item_waiting_on_the_owner_in_different_ways_lets_work_through() -> None:
    later = replace(AGENT_SLICE_LATER, labels=AGENT_SLICE_LATER.labels | {"owner-machine"})
    off_path = replace(ACCESS_SLICE, labels=frozenset({"access", SLICE, "needs-owner"}))
    chosen = pick(
        tracker(
            LEFTOVERS_ISSUE,
            GROUND,
            owner_held(ready=True),
            later,
            off_path,
            path=(AGENT_STEP, AGENT_STEP_LATER),
            pulls=[pr(970, "", "owner-merges", head=STEP_BRANCH)],
        ),
        NOW,
    )
    assert_off_slice(
        chosen,
        GROUND_ITEM,
        {
            ACCESS_STEP: "labelled `needs-owner`",
            AGENT_STEP: f"PR {ref(970)} is held",
            AGENT_STEP_LATER: "labelled `owner-machine`",
        },
    )


@pytest.mark.parametrize("by", ["body", "relation"])
def test_a_step_blocked_by_an_issue_waiting_on_the_owner_waits_on_the_owner(by: str) -> None:
    """The blocker is no slice item; the walk reads it through two links."""
    first = issue(BLOCKER, "platform", "needs-owner")
    middle = issue(BLOCKER + 1, "platform", "ready", blocked_by=(BLOCKER,))
    link = (
        {"body": blocked_in_body(BLOCKER + 1)} if by == "body" else {"blocked_by": (BLOCKER + 1,)}
    )
    step = replace(AGENT_SLICE, **link)
    chosen = pick(tracker(LEFTOVERS_ISSUE, GROUND, step, middle, first), NOW)
    assert_off_slice(
        chosen,
        GROUND_ITEM,
        {AGENT_STEP: f"blocked by {ref(BLOCKER + 1)}, which waits on the owner"},
    )
    assert dict(chosen.skipped)[AGENT_STEP] == f"blocked by {ref(BLOCKER + 1)}, open"


def test_a_closed_blocker_holds_nothing_and_a_stackable_one_is_taken() -> None:
    closed = issue(BLOCKER, state="closed")
    step = owner_held("needs-owner", blocked_by=(BLOCKER,))
    chosen = pick(tracker(LEFTOVERS_ISSUE, GROUND, step, closed), NOW)
    assert_off_slice(chosen, GROUND_ITEM, {AGENT_STEP: "labelled `needs-owner`"})
    # A blocker with a held PR is stacked on: the step itself is taken.
    stackable = issue(BLOCKER, "needs-gcp")
    step = replace(AGENT_SLICE, blocked_by=(BLOCKER,))
    held_pr = pr(970, f"Closes {ref(BLOCKER)}", "owner-merges")
    chosen = pick(tracker(LEFTOVERS_ISSUE, GROUND, step, stackable, pulls=[held_pr]), NOW)
    assert (chosen.number, chosen.stack_on) == (AGENT_STEP, (970,))


def hold_kept(chosen: Pick, *open_items: int) -> None:
    listed = ", ".join(ref(n) for n in open_items)
    assert chosen.number is None
    assert chosen.rule == f"{SLICE_WAITS} (open: {listed})"


GCP_STEP = replace(AGENT_SLICE_LATER, labels=AGENT_SLICE_LATER.labels | {"needs-gcp"})


@pytest.mark.parametrize(
    ("step", "others", "pulls"),
    [
        (owner_held("needs-owner", comments=(claimed(1),)), [], []),
        (owner_held("needs-owner", "needs-gcp"), [], []),
        (owner_held("needs-owner", "blocked"), [], []),
        (owner_held("owner-machine", "blocked: upstream", ready=True), [], []),
        (owner_held("needs-owner"), [GCP_STEP], []),
        (owner_held("needs-owner"), [replace(GCP_STEP, labels=frozenset({"agent", SLICE}))], []),
        (owner_held("needs-owner"), [replace(AGENT_SLICE_LATER, comments=(claimed(1),))], []),
        (owner_held(), [], []),
        (owner_held(), [], [pr(970, "", head=STEP_BRANCH)]),
        (owner_held(ready=True), [], [pr(970, "", head=STEP_BRANCH)]),
        (
            owner_held(ready=True),
            [],
            [pr(970, "", "owner-merges", head=STEP_BRANCH), pr(971, f"Closes {ref(AGENT_STEP)}")],
        ),
        (
            owner_held(ready=True),
            [],
            [pr(970, f"Closes {ref(AGENT_STEP)}", "owner-merges", title="[speculative: a]")],
        ),
    ],
    ids=[
        "a live claim beside needs-owner",
        "needs-gcp beside needs-owner",
        "blocked beside needs-owner",
        "blocked: upstream beside owner-machine",
        "another slice item needs GCP",
        "another slice item is not ready",
        "another slice item has a live claim",
        "not ready, no owner label",
        "not ready, an open PR not held",
        "ready, an open PR not held",
        "a held PR beside one not held",
        "a speculative PR with a hold label",
    ],
)
def test_a_slice_item_held_by_anything_but_the_owner_keeps_the_hold(
    step: Issue, others: list[Issue], pulls: list[PullRequest]
) -> None:
    path = (AGENT_STEP, *(o.number for o in others))
    chosen = pick(tracker(LEFTOVERS_ISSUE, GROUND, step, *others, path=path, pulls=pulls), NOW)
    hold_kept(chosen, *sorted(path))


@pytest.mark.parametrize(
    "held_pr",
    [
        pr(970, "", "owner-merges", head="claude/elsewhere"),
        pr(970, "", "owner-merges", head=STEP_BRANCH, author="NONE"),
        pr(970, "", "owner-merges", head=STEP_BRANCH, head_repo="a-fork/example-repo"),
    ],
    ids=["one that does not close it", "one by an outsider", "one from a fork"],
)
def test_a_held_pr_that_does_not_count_is_no_owner_hold(held_pr: PullRequest) -> None:
    """The step is then pickable, and taken; with `ready` dropped, it holds the queue."""
    chosen = pick(tracker(LEFTOVERS_ISSUE, GROUND, owner_held(ready=True), pulls=[held_pr]), NOW)
    assert (chosen.number, chosen.rule) == (AGENT_STEP, RULE_SLICE)
    hold_kept(
        pick(tracker(LEFTOVERS_ISSUE, GROUND, owner_held(), pulls=[held_pr]), NOW), AGENT_STEP
    )


@pytest.mark.parametrize(
    ("blockers", "link"),
    [
        ([issue(BLOCKER, "platform", "ready")], {"blocked_by": (BLOCKER,)}),
        ([issue(BLOCKER, "platform")], {"blocked_by": (BLOCKER,)}),
        ([issue(BLOCKER, "platform", "needs-gcp")], {"blocked_by": (BLOCKER,)}),
        ([issue(BLOCKER, "needs-owner", comments=(claimed(1),))], {"blocked_by": (BLOCKER,)}),
        ([], {"blocked_by": (BLOCKER,)}),
        (
            [issue(BLOCKER, "needs-owner")],
            {"foreign_blocked_by": (f"{FOREIGN_REPO}{ref(BLOCKER)}",)},
        ),
        (
            [issue(BLOCKER, "needs-owner")],
            {"body": f"## Blocked by\n\n- {FOREIGN_REPO}{ref(BLOCKER)}\n"},
        ),
        (
            [
                issue(BLOCKER, "platform", "ready", blocked_by=(BLOCKER + 1,)),
                issue(BLOCKER + 1, "platform", "needs-gcp"),
            ],
            {"blocked_by": (BLOCKER,)},
        ),
        (
            [
                issue(BLOCKER, "needs-owner", blocked_by=(BLOCKER + 1,)),
                issue(BLOCKER + 1, "platform", "ready", blocked_by=(BLOCKER,)),
            ],
            {"blocked_by": (BLOCKER,)},
        ),
        ([issue(BLOCKER, "needs-owner", blocked_by=(AGENT_STEP,))], {"blocked_by": (BLOCKER,)}),
    ],
    ids=[
        "a ready blocker off the slice",
        "a blocker not ready",
        "a blocker needing GCP",
        "a claimed blocker waiting on the owner",
        "a blocker the snapshot lacks",
        "needs-owner, blocked in another repository by the relation",
        "needs-owner, blocked in another repository by the body",
        "two links down, a blocker needing GCP",
        "a cycle between two blockers",
        "a cycle back to the step",
    ],
)
def test_a_blocker_that_does_not_wait_on_the_owner_keeps_the_hold(
    blockers: list[Issue], link: dict[str, Any]
) -> None:
    labels = {"needs-owner"} if any(k != "blocked_by" for k in link) else set()
    step = replace(AGENT_SLICE, labels=AGENT_SLICE.labels | labels, **link)
    hold_kept(pick(tracker(LEFTOVERS_ISSUE, GROUND, step, *blockers), NOW), AGENT_STEP)


def test_an_owner_hold_excuses_neither_a_missing_blocker_nor_a_ready_a_blocker_explains() -> None:
    """A step waiting on the owner and also blocked by an issue the snapshot lacks, and a step
    whose only owner hold is its blocker's while it is not `ready`, both keep the hold."""
    step = owner_held("needs-owner", blocked_by=(BLOCKER,))
    hold_kept(pick(tracker(LEFTOVERS_ISSUE, GROUND, step), NOW), AGENT_STEP)
    blocker = issue(BLOCKER, "platform", "needs-owner")
    ready_step = replace(AGENT_SLICE, blocked_by=(BLOCKER,))
    assert pick(tracker(LEFTOVERS_ISSUE, GROUND, ready_step, blocker), NOW).number == GROUND_ITEM
    unready = owner_held(blocked_by=(BLOCKER,))
    hold_kept(pick(tracker(LEFTOVERS_ISSUE, GROUND, unready, blocker), NOW), AGENT_STEP)


def test_an_item_whose_details_could_not_be_read_keeps_the_hold() -> None:
    t = tracker(LEFTOVERS_ISSUE, GROUND, owner_held("needs-owner"))
    assert pick(t, NOW).number == GROUND_ITEM
    hold_kept(pick(replace(t, unread=frozenset({AGENT_STEP})), NOW), AGENT_STEP)


SECOND = 913  # a second item under the first epic


@pytest.mark.parametrize("order", [(GROUND_ITEM, SECOND), (SECOND, GROUND_ITEM)])
@pytest.mark.parametrize(
    ("labels", "rule"),
    [
        (("platform", "ready"), RULE_EPIC),
        (("platform", LEFTOVER, "ready"), RULE_LEFTOVER),
        (("platform", SLICE, "ready"), RULE_SLICE_OFF_PATH),
    ],
    ids=["other sub-issues", "leftovers", "slice items off the path"],
)
def test_two_candidates_of_one_tier_under_one_epic_go_in_sub_issue_order(
    order: tuple[int, int], labels: tuple[str, ...], rule: str
) -> None:
    items = [issue(n, *labels) for n in order]
    chosen = pick(tracker(*items, path=(), under={GROUND_RULES: list(order)}), NOW)
    assert (chosen.number, chosen.rule) == (order[0], rule)


# The profile and the code stay tied.


def profile_section(heading: str) -> str:
    lines = PROFILE.read_text().splitlines()
    start = lines.index(heading) + 1
    end = next((i for i in range(start, len(lines)) if lines[i].startswith("## ")), len(lines))
    return "\n".join(lines[start:end])


def test_the_queue_section_names_the_command_and_the_labels_the_picker_reads() -> None:
    queue = profile_section("## Queue")
    assert f"`{COMMAND}`" in queue
    for label in (*SKIPPED, *HOLDS, "slice", "leftover", "ready", "epic"):
        assert f"`{label}`" in queue, label
    assert "`Thin slice`" in queue
    assert "`Review leftovers: <area>`" in queue
    assert (REPO / "platform" / "next_item.py").is_file()


def test_the_queue_steps_name_slice_then_the_other_sub_issues_then_leftover() -> None:
    steps = [line for line in profile_section("## Queue").splitlines() if re.match(r"\d+\. ", line)]
    assert [int(line.split(".")[0]) for line in steps] == list(range(1, len(steps) + 1))

    def step_naming(words: str) -> int:
        found = [i for i, line in enumerate(steps) if words in line]
        assert len(found) == 1, f"expected one Queue step naming {words!r}: {steps}"
        return found[0]

    roadmap = step_naming("titled `Roadmap`")
    slice_step = step_naming("step of the path, in path order")
    leftover = step_naming("labelled `leftover`")
    other = step_naming("the first pickable other sub-issue, in epic order")
    off_path = step_naming("other sub-issue labelled `slice`, off the path")
    assert roadmap < slice_step < off_path < other < leftover
    assert "in path order" in steps[slice_step]
    for later in (off_path, other, leftover):
        assert re.match(rf"{later + 1}\. Else[ ,]", steps[later])
        assert "in epic order then sub-issue order" in steps[later]
    for after_slice in (other, leftover):
        assert (
            "once the slice has no open item or every open one waits on the owner"
            in steps[after_slice]
        )


def test_the_queue_section_says_a_slice_held_by_anything_but_the_owner_stops_the_pick() -> None:
    queue = profile_section("## Queue")
    assert "Steps 2 and 3 take only the slice's items" in queue
    assert f"`none: {SLICE_WAITS.split(';')[0]};" in queue
    assert "does not turn to off-slice work or leftovers while a slice item waits on" in queue
    assert "takes steps 4 and 5 only when every open slice item waits on the owner" in queue
    assert f"`{SLICE_ON_OWNER} (…)`" in queue
    lines = queue.splitlines()
    holds = [line for line in lines if line.startswith("Owner holds: ")]
    assert len(holds) == 1
    for words in (*(f"`{label}`" for label in (*OWNER_HOLDS, *HOLDS)), "read through the chain"):
        assert words in holds[0], words
    others = [line for line in lines if line.startswith("Read as waiting on something else: ")]
    assert len(others) == 1
    for words in ("a live claim", "`needs-gcp`", "`blocked`", "another repository", "a cycle"):
        assert words in others[0], words


# The queue-rule line of ARCHITECTURE.md, pinned by phrases in the order of the profile's steps.

ARCHITECTURE = REPO / "ARCHITECTURE.md"
QUEUE_LINE_START = "- **The unattended runs' queue rule is code that wakes run, "
# Each Queue step of the profile, by the phrase the existing step test reads, beside the phrase
# that states it on the line; the line's phrases must appear in this order.
QUEUE_LINE_ORDER = (
    ("step of the path, in path order", "its path table's open steps in row order"),
    (
        "other sub-issue labelled `slice`, off the path",
        "then any other open `slice` issue in epic order, then any outside every epic by number",
    ),
    (
        "once the slice has no open item or every open one waits on the owner",
        "only once the slice has no open item, or every open one waits on the owner",
    ),
    ("the first pickable other sub-issue, in epic order", "the epics' other sub-issues in order"),
    ("labelled `leftover`", "then one area's `Review leftovers: <area>` issue as one item"),
)
QUEUE_LINE_HOLD = (
    "while the slice has an open item, none is pickable and one waits on something other than "
    "the owner, the pick is no item"
)
QUEUE_LINE_OWNER = (
    "a `needs-owner` or `owner-machine` label, a held PR that closes it, or an open blocker that "
    "itself waits on the owner, read through the chain, and nothing else holding it"
)
QUEUE_LINE_REJECTED = (
    "off-slice work while a slice item waits on something other than the owner",
    "holding the queue while the slice waits only on the owner, which the owner turned down",
)


def queue_rule_line(text: str) -> str:
    found = [
        line
        for line in text.splitlines()
        if line.startswith(QUEUE_LINE_START) and "`platform/next_item.py`" in line
    ]
    assert len(found) == 1, found
    return found[0]


def queue_line_faults(line: str, profile_steps: list[str]) -> list[str]:
    """What the line gets wrong against the profile's numbered steps, by the pinned phrases."""
    faults: list[str] = []
    at = -1
    for step_words, line_words in QUEUE_LINE_ORDER:
        if not any(step_words in step for step in profile_steps):
            faults.append(f"no profile step names {step_words!r}")
        found = line.find(line_words, at + 1)
        if found < 0:
            faults.append(f"the line does not name {line_words!r} after the step before")
        else:
            at = found
    for words in (QUEUE_LINE_HOLD, QUEUE_LINE_OWNER, *QUEUE_LINE_REJECTED):
        if line.count(words) != 1:
            faults.append(f"the line does not name {words!r} once")
    hold, rejected = line.find(QUEUE_LINE_HOLD), line.find("rejected:")
    if not (at < hold < rejected):
        faults.append("the hold is not stated after the order and before what is rejected")
    if any(line.find(words) < rejected for words in QUEUE_LINE_REJECTED):
        faults.append("a rejected clause is not under `rejected:`")
    return faults


def profile_steps() -> list[str]:
    return [line for line in profile_section("## Queue").splitlines() if re.match(r"\d+\. ", line)]


def test_the_architecture_queue_line_states_the_profiles_order_and_hold() -> None:
    assert queue_line_faults(queue_rule_line(ARCHITECTURE.read_text()), profile_steps()) == []


# Earlier wordings of the line, as (current, earlier) replacements, each of which the pin refuses.
SLICE_LABELLED_FIRST = (
    (
        "the thin slice's items come first, one set that both its pick steps and its hold read "
        "(`slice_items`): its path table's open steps in row order whatever their labels, since "
        "the path is owner input, then any other open `slice` issue in epic order, then any "
        "outside every epic by number",
        "the thin slice's `slice` items come first, its path table's steps in row order and then "
        "any other in epic order",
    ),
)
HOLD_WHATEVER_HELD = (
    (
        "only once the slice has no open item, or every open one waits on the owner",
        "only once the slice has no open item",
    ),
    (QUEUE_LINE_HOLD, "while the slice has an open item and none is pickable, the pick is no item"),
    (
        "off-slice work while a slice item waits on something other than the owner",
        "off-slice work whenever every slice step was held",
    ),
)


@pytest.mark.parametrize(
    "earlier", [SLICE_LABELLED_FIRST, HOLD_WHATEVER_HELD], ids=["slice label first", "any hold"]
)
def test_an_earlier_wording_of_the_queue_line_is_refused(
    earlier: tuple[tuple[str, str], ...],
) -> None:
    reverted = queue_rule_line(ARCHITECTURE.read_text())
    for current, old in earlier:
        assert reverted.count(current) == 1, current
        reverted = reverted.replace(current, old)
    assert queue_line_faults(reverted, profile_steps())


def test_the_queue_line_pin_refuses_a_step_out_of_order_or_a_hold_dropped() -> None:
    line = queue_rule_line(ARCHITECTURE.read_text())
    leftovers, others = QUEUE_LINE_ORDER[4][1], QUEUE_LINE_ORDER[3][1]
    swapped = line.replace(leftovers, "<swap>").replace(others, leftovers).replace("<swap>", others)
    assert queue_line_faults(swapped, profile_steps())
    assert queue_line_faults(line.replace(QUEUE_LINE_HOLD, "the pick is no item"), profile_steps())
    no_step = [step for step in profile_steps() if "labelled `leftover`" not in step]
    assert queue_line_faults(line, no_step)


def test_the_pickable_line_names_every_skip_label_and_the_stacking_rule() -> None:
    lines = profile_section("## Queue").splitlines()
    pickable = [line for line in lines if line.startswith("Pickable: ")]
    assert len(pickable) == 1
    for label in SKIPPED:
        assert f"`{label}`" in pickable[0], label
    assert (
        "one carrying `owner-merges` or `needs-local-verify`, never a speculative one"
        in (pickable[0])
    )
    assert "Blocked by in this repository and closed" in pickable[0]


def test_an_owner_machine_items_pr_carries_the_hold_that_merge_reads() -> None:
    """An `owner-machine` item's PR is held by a label on the PR, where `merge.sh` reads holds."""
    lines = profile_section("## Queue").splitlines()
    rule = [line for line in lines if line.startswith("An open PR for an `owner-machine` item ")]
    assert len(rule) == 1
    for words in (
        "carries `needs-local-verify` on the PR itself",
        "treats it as held, so wakes leave it",
        "`merge.sh` holds on it",
        "§ Local resume",
    ):
        assert words in rule[0], words
    assert "needs-local-verify" in HOLDS
    merge_policy = profile_section("## Merge policy")
    assert "an `owner-machine` item's PR carries `needs-local-verify`" in merge_policy


def test_the_command_names_the_picker_script() -> None:
    assert COMMAND.endswith(" platform/next_item.py")


# The live snapshot, from a fake `gh api`.

HERE = "<this repository>"  # filled in by FakeGitHub with the repository each path names


class FakeGitHub:
    """Answers the REST paths `build_tracker` reads, as GitHub pages them, and records each. A
    `repository_url` or head repository of HERE becomes the repository the path names."""

    def __init__(self, routes: Mapping[str, list[dict[str, Any]] | dict[str, Any]]) -> None:
        self.routes = routes
        self.asked: list[str] = []

    def __call__(self, path: str) -> Any:
        self.asked.append(path)
        assert "graphql" not in path
        bare, _, query = path.partition("?")
        parts = bare.split("/")
        here, bare = "/".join(parts[1:3]), "/".join(parts[3:])  # past `repos/<owner>/<name>/`
        params = dict(part.split("=", 1) for part in query.split("&") if part)
        answer = self.routes.get(bare)
        if answer is None:
            raise TrackerError(f"no route {bare}")
        if isinstance(answer, dict):
            return self.fill(answer, here)
        page, size = int(params["page"]), int(params["per_page"])
        return [self.fill(item, here) for item in answer[(page - 1) * size : page * size]]

    @staticmethod
    def fill(item: dict[str, Any], here: str) -> dict[str, Any]:
        item = dict(item)
        if item.get("repository_url") == HERE:
            item["repository_url"] = f"https://api.github.com/repos/{here}"
        head = item.get("head")
        if isinstance(head, dict) and head.get("repo") == HERE:
            item["head"] = {**head, "repo": {"full_name": here}}
        return item


def raw(
    number: int,
    *labels: str,
    title: str = "",
    body: str = "",
    state: str = "open",
    author: str = "OWNER",
    repo: str = HERE,
) -> dict[str, Any]:
    return {
        "number": number,
        "title": title or f"Item {number}",
        "state": state,
        "labels": [{"name": label} for label in labels],
        "body": body,
        "author_association": author,
        "repository_url": repo if repo == HERE else f"https://api.github.com/repos/{repo}",
    }


def raw_pr(number: int, body: str, head: str, author: str = "OWNER", repo: Any = HERE) -> Any:
    return {
        **raw(number, title="a change", body=body, author=author),
        "head": {"ref": head, "repo": repo},
    }


def live_routes() -> dict[str, Any]:
    filler = [raw(800 + i, "data") for i in range(100)]  # a full first page
    path = (AGENT_STEP, AGENT_STEP_LATER)
    open_issues = [
        raw(ROADMAP, title="Roadmap"),
        raw(GROUND_RULES, "epic", title="Ground rules"),
        raw(AGENT, "epic", title="Agent"),
        raw(SLICE_ISSUE, "epic", title="Thin slice: one question", body=path_body(path)),
        raw(OTHER, title="Autopilot digest", body="Mode: full\nOwner lane: none\n"),
        raw(LEFTOVERS, LEFTOVER, "ready", title="Review leftovers: platform"),
        raw(AGENT_STEP, SLICE, "ready", body=blocked_in_body(BLOCKER)),
        raw(AGENT_STEP_LATER, SLICE, "ready"),
        {**raw(960), "pull_request": {}},
        *filler,
    ]
    claim = claimed(1)
    return {
        "issues": open_issues,
        "pulls": [raw_pr(961, "Refs nothing", "claude/x")],
        f"issues/{ROADMAP}/sub_issues": [
            raw(GROUND_RULES, "epic"),
            raw(AGENT, "epic"),
            raw(SLICE_ISSUE, "epic"),
        ],
        f"issues/{GROUND_RULES}/sub_issues": [raw(LEFTOVERS, LEFTOVER, "ready")],
        f"issues/{AGENT}/sub_issues": [
            raw(AGENT_STEP, SLICE, "ready"),
            raw(AGENT_STEP_LATER, SLICE, "ready"),
        ],
        f"issues/{SLICE_ISSUE}/sub_issues": [],
        f"issues/{AGENT_STEP}/comments": [],
        f"issues/{AGENT_STEP}/dependencies/blocked_by": [],
        f"issues/{AGENT_STEP_LATER}/comments": [
            {
                "body": claim.body,
                "created_at": f"{claim.created_at:%Y-%m-%dT%H:%M:%SZ}",
                "author_association": "OWNER",
            }
        ],
        f"issues/{AGENT_STEP_LATER}/dependencies/blocked_by": [],
        f"issues/{LEFTOVERS}/comments": [],
        f"issues/{LEFTOVERS}/dependencies/blocked_by": [],
        f"issues/{BLOCKER}": raw(BLOCKER, state="closed"),
    }


def test_the_live_snapshot_is_read_page_by_page_and_picks_by_the_rule() -> None:
    github = FakeGitHub(live_routes())
    t = build_tracker(REPO_NAME, github)
    assert all(p.startswith(f"repos/{REPO_NAME}/") for p in github.asked)
    assert all(
        "per_page=100&page=" in p for p in github.asked if not p.endswith(f"/issues/{BLOCKER}")
    )
    assert f"repos/{REPO_NAME}/issues?state=open&per_page=100&page=2" in github.asked
    assert t.epics == (GROUND_RULES, AGENT, SLICE_ISSUE)
    assert t.sub_issues[AGENT] == (AGENT_STEP, AGENT_STEP_LATER)
    assert t.owner_lane == "none"
    assert 960 not in t.issues  # a PR in the issues listing is no issue
    assert t.issues[BLOCKER].state == "closed"  # the body's blocker, read on its own
    assert len(t.issues[AGENT_STEP_LATER].comments) == 1
    assert t.pulls[0].head_repo == REPO_NAME and t.pulls[0].author_association == "OWNER"
    # The first step's blocker is closed, so it is picked; with it open, the later step is
    # claimed, so nothing is: the slice's open steps hold the leftovers issue back.
    assert pick(t, NOW).number == AGENT_STEP
    routes = live_routes() | {f"issues/{BLOCKER}": raw(BLOCKER)}
    chosen = pick(build_tracker(REPO_NAME, FakeGitHub(routes)), NOW)
    assert chosen.number is None
    assert chosen.rule.startswith(SLICE_WAITS)


def test_a_live_slice_issue_outside_every_epic_is_read_and_picked() -> None:
    """Its comments and blockers are read like a sub-issue's, so its claim is seen."""
    orphan = 970
    routes = live_routes() | {f"issues/{BLOCKER}": raw(BLOCKER)}
    routes["issues"] = [*routes["issues"], raw(orphan, SLICE, "ready")]
    routes[f"issues/{orphan}/comments"] = []
    routes[f"issues/{orphan}/dependencies/blocked_by"] = []
    github = FakeGitHub(routes)
    chosen = pick(build_tracker(REPO_NAME, github), NOW)
    assert (chosen.number, chosen.rule) == (orphan, RULE_SLICE_OFF_PATH)
    assert any(p.split("?")[0].endswith(f"issues/{orphan}/comments") for p in github.asked)


def test_the_live_relation_blocker_is_read() -> None:
    """An open blocker only the relation names holds the first step."""
    routes = live_routes()
    routes[f"issues/{AGENT_STEP}/dependencies/blocked_by"] = [raw(BLOCKER + 1)]
    t = build_tracker(REPO_NAME, FakeGitHub(routes))
    assert t.issues[AGENT_STEP].blocked_by == (BLOCKER + 1,)
    assert t.issues[BLOCKER + 1].state == "open"
    chosen = pick(t, NOW)
    assert chosen.number is None
    assert dict(chosen.skipped)[AGENT_STEP] == f"blocked by {ref(BLOCKER + 1)}, open"


def owner_held_routes() -> dict[str, Any]:
    """Both steps off the candidates: the first waits on the owner and is blocked, by the
    relation, by an issue that waits on the owner; the later one is `owner-machine`."""
    routes = live_routes()
    labels = {AGENT_STEP: (SLICE, "needs-owner"), AGENT_STEP_LATER: (SLICE, "owner-machine")}
    routes["issues"] = [
        raw(r["number"], *labels[r["number"]]) if r["number"] in labels else r
        for r in routes["issues"]
    ]
    routes[f"issues/{AGENT_STEP}/dependencies/blocked_by"] = [raw(BLOCKER + 1, "needs-owner")]
    routes[f"issues/{AGENT_STEP_LATER}/comments"] = []
    routes[f"issues/{BLOCKER + 1}/comments"] = []
    routes[f"issues/{BLOCKER + 1}/dependencies/blocked_by"] = [raw(BLOCKER + 2, "needs-gcp")]
    routes[f"issues/{BLOCKER + 2}/comments"] = []
    routes[f"issues/{BLOCKER + 2}/dependencies/blocked_by"] = []
    return routes


def test_the_live_snapshot_reads_what_the_owner_hold_needs_beyond_the_candidates() -> None:
    """The slice items and their blockers, transitively, are read though no label leaves them
    pickable; a blocker two links down that needs GCP keeps the hold."""
    github = FakeGitHub(owner_held_routes())
    t = build_tracker(REPO_NAME, github)
    asked = {p.split("?")[0].removeprefix(f"repos/{REPO_NAME}/") for p in github.asked}
    for n in (AGENT_STEP, AGENT_STEP_LATER, BLOCKER + 1, BLOCKER + 2):
        assert f"issues/{n}/comments" in asked, n
        assert f"issues/{n}/dependencies/blocked_by" in asked, n
    assert t.issues[BLOCKER + 1].blocked_by == (BLOCKER + 2,)
    assert t.unread == frozenset()
    hold_kept(pick(t, NOW), AGENT_STEP, AGENT_STEP_LATER)
    routes = owner_held_routes()
    routes[f"issues/{BLOCKER + 1}/dependencies/blocked_by"] = []
    chosen = pick(build_tracker(REPO_NAME, FakeGitHub(routes)), NOW)
    assert chosen.number == LEFTOVERS
    assert chosen.rule.startswith(SLICE_ON_OWNER)


def test_a_live_owner_hold_that_cannot_be_read_keeps_the_hold() -> None:
    routes = owner_held_routes()
    routes[f"issues/{BLOCKER + 1}/dependencies/blocked_by"] = []
    del routes[f"issues/{AGENT_STEP_LATER}/comments"]
    t = build_tracker(REPO_NAME, FakeGitHub(routes))
    assert t.unread == frozenset({AGENT_STEP_LATER})
    chosen = pick(t, NOW)
    hold_kept(chosen, AGENT_STEP, AGENT_STEP_LATER)
    assert f"{ref(AGENT_STEP_LATER)}'s comments or blockers could not be read" in chosen.warnings[0]


def test_a_live_relation_blocker_in_another_repository_is_never_read_as_this_one() -> None:
    routes = live_routes()
    routes[f"issues/{AGENT_STEP}/dependencies/blocked_by"] = [
        raw(BLOCKER, state="closed", repo=FOREIGN_REPO)
    ]
    t = build_tracker(REPO_NAME, FakeGitHub(routes))
    assert t.issues[AGENT_STEP].blocked_by == ()
    assert t.issues[AGENT_STEP].foreign_blocked_by == (f"{FOREIGN_REPO}{ref(BLOCKER)}",)
    assert "in another repository" in dict(pick(t, NOW).skipped)[AGENT_STEP]


def test_a_live_sub_issue_in_another_repository_is_left_out() -> None:
    routes = live_routes()
    routes[f"issues/{AGENT}/sub_issues"] = [
        raw(AGENT_STEP_LATER, "ready", repo=FOREIGN_REPO),
        *routes[f"issues/{AGENT}/sub_issues"],
    ]
    t = build_tracker(REPO_NAME, FakeGitHub(routes))
    assert t.sub_issues[AGENT] == (AGENT_STEP, AGENT_STEP_LATER)
    assert t.issues[AGENT_STEP_LATER].labels == frozenset({SLICE, "ready"})


def test_live_prs_keep_their_author_and_head_repository() -> None:
    routes = live_routes()
    routes["pulls"] = [
        raw_pr(
            961,
            f"Closes {ref(AGENT_STEP)}",
            "patch-1",
            author="NONE",
            repo={"full_name": "a-fork/example-repo"},
        ),
        raw_pr(962, f"Closes {ref(AGENT_STEP)}", "patch-2", repo=None),
    ]
    t = build_tracker(REPO_NAME, FakeGitHub(routes))
    assert [(p.author_association, p.head_repo) for p in t.pulls] == [
        ("NONE", "a-fork/example-repo"),
        ("OWNER", ""),
    ]
    assert pick(t, NOW).number == AGENT_STEP
    routes["pulls"] = [raw_pr(963, f"Closes {ref(AGENT_STEP)}", "claude/x")]
    assert pick(build_tracker(REPO_NAME, FakeGitHub(routes)), NOW).number is None


@pytest.mark.parametrize("title", ["Roadmap", "Autopilot digest", "Thin slice: a second"])
def test_two_owner_input_issues_of_one_steering_title_are_an_error(title: str) -> None:
    routes = live_routes()
    routes["issues"] = [
        *routes["issues"],
        raw(970, title=title, body=path_body([GROUND_ITEM]), author="MEMBER"),
    ]
    with pytest.raises(TrackerError, match="more than one open issue titled"):
        pick(build_tracker(REPO_NAME, FakeGitHub(routes)), NOW)


@pytest.mark.parametrize("author", ["NONE", "CONTRIBUTOR", "FIRST_TIMER", ""])
def test_steering_issues_by_anyone_else_are_not_read(author: str) -> None:
    """A stranger's Roadmap, Digest naming a lane and Thin slice change nothing."""
    routes = live_routes()
    routes["issues"] = [
        raw(970, title="Roadmap", author=author),
        raw(971, title="Autopilot digest", body="Owner lane: none\n", author=author),
        raw(972, title="Thin slice: mine", body=path_body([AGENT_STEP_LATER]), author=author),
        *routes["issues"],
    ]
    t = build_tracker(REPO_NAME, FakeGitHub(routes))
    assert t.epics == (GROUND_RULES, AGENT, SLICE_ISSUE)
    assert pick(t, NOW).number == AGENT_STEP
    # The owner's Digest alone names a lane; a stranger's `none` does not clear it.
    lane = "Mode: full\nOwner lane: agent/**\n"
    routes["issues"] = [
        r
        if r["title"] != "Autopilot digest" or r["author_association"] != "OWNER"
        else {**r, "body": lane}
        for r in routes["issues"]
    ]
    t = build_tracker(REPO_NAME, FakeGitHub(routes))
    assert t.owner_lane == "agent/**"
    assert pick(t, NOW).number is None


def test_a_roadmap_by_anyone_else_alone_is_an_error() -> None:
    routes = live_routes()
    routes["issues"] = [
        {**r, "author_association": "NONE"} if r["title"] == "Roadmap" else r
        for r in routes["issues"]
    ]
    with pytest.raises(TrackerError, match="no open issue titled `Roadmap` by owner input"):
        build_tracker(REPO_NAME, FakeGitHub(routes))


def test_the_cli_prints_the_pick_and_exits_by_it(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["--explain"], get=FakeGitHub(live_routes())) == 0
    out = capsys.readouterr().out
    assert out.startswith(f"{ref(AGENT_STEP)} Item {AGENT_STEP} ({RULE_SLICE})")
    routes = live_routes()
    routes["issues"] = [r for r in routes["issues"] if r["number"] != ROADMAP]
    assert main([], get=FakeGitHub(routes)) == 1
    assert "Roadmap" in capsys.readouterr().err


def test_the_cli_says_none_when_nothing_is_pickable(capsys: pytest.CaptureFixture[str]) -> None:
    routes = live_routes()
    routes["issues"] = [
        {**r, "labels": [{"name": n["name"]} for n in r["labels"] if n["name"] != "ready"]}
        for r in routes["issues"]
    ]
    assert main([], get=FakeGitHub(routes)) == 3
    out = capsys.readouterr().out
    assert out == f"none: {SLICE_WAITS} (open: {ref(AGENT_STEP)}, {ref(AGENT_STEP_LATER)})\n"


def test_gh_is_called_once_for_one_page_through_rest(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[list[str]] = []

    def run(command: list[str], **_: Any) -> subprocess.CompletedProcess[str]:
        seen.append(command)
        return subprocess.CompletedProcess(command, 0, "[]", "")

    monkeypatch.setattr(subprocess, "run", run)
    assert gh_get("repos/a/b/issues?state=open&per_page=100&page=1") == []
    assert len(seen) == 1
    assert seen[0][:2] == ["gh", "api"]
    assert seen[0][-1] == "repos/a/b/issues?state=open&per_page=100&page=1"
    assert not any(arg.startswith("--paginate") or "graphql" in arg for arg in seen[0])


def test_a_stalled_gh_call_ends_the_pick_as_an_unreadable_tracker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bounds: list[object] = []

    def run(command: list[str], **options: Any) -> subprocess.CompletedProcess[str]:
        bounds.append(options.get("timeout"))
        raise subprocess.TimeoutExpired(command, options["timeout"])

    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(TrackerError, match=f"no answer in {GH_TIMEOUT_S} s"):
        gh_get("repos/a/b/issues?state=open&per_page=100&page=1")
    assert bounds == [GH_TIMEOUT_S]
    assert 0 < GH_TIMEOUT_S <= 120


@pytest.mark.parametrize(
    "url",
    [
        f"https://github.com/{REPO_NAME}.git",
        f"https://github.com/{REPO_NAME}",
        f"git@example.com:{REPO_NAME}.git",  # the ssh form, on a reserved example domain
        f"http://local_proxy@127.0.0.1:45000/git/{REPO_NAME}\n",
    ],
)
def test_the_repository_comes_from_the_origin_url(url: str) -> None:
    assert origin_repo(url) == REPO_NAME
