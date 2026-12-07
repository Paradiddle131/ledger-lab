"""The queue rule of `docs/agents/autopilot.md`, run by `platform/next_item.py` on fixture trackers.

Every tracker here is invented and offline; the live snapshot is read through a fake `gh api`.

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

from collections.abc import Iterable, Mapping
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from next_item import (
    FIRST_EPIC_ITEM,
    FIRST_LEFTOVER,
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
    owner_lane,
    pick,
    slice_path,
)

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


def test_once_every_slice_item_is_closed_a_roadmap_item_comes_before_the_leftovers() -> None:
    """The leftovers issue sits before the ordinary item in the first epic."""
    done = replace(AGENT_SLICE, state="closed")
    chosen = pick(tracker(LEFTOVERS_ISSUE, GROUND, done), NOW)
    assert (chosen.number, chosen.rule) == (GROUND_ITEM, RULE_EPIC)


def test_with_nothing_else_pickable_the_leftovers_of_one_area_are_one_item() -> None:
    held = replace(GROUND, labels=GROUND.labels | {"blocked"})
    chosen = pick(tracker(LEFTOVERS_ISSUE, held, path=()), NOW)
    assert (chosen.number, chosen.rule) == (LEFTOVERS, RULE_LEFTOVER)
    assert GROUND_ITEM in dict(chosen.skipped)


def test_path_order_wins_over_epic_order() -> None:
    """The access epic comes first, but the path lists the agent step first."""
    chosen = pick(tracker(ACCESS_SLICE, AGENT_SLICE, path=(AGENT_STEP, ACCESS_STEP)), NOW)
    assert chosen.number == AGENT_STEP
    chosen = pick(tracker(ACCESS_SLICE, AGENT_SLICE, path=(ACCESS_STEP, AGENT_STEP)), NOW)
    assert chosen.number == ACCESS_STEP


@pytest.mark.parametrize("label", ["needs-gcp", "blocked: org"])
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
        ((claimed(4),), False),
        ((claimed(1), handoff(0.5)), False),
        ((claimed(1, association="NONE"),), True),
    ],
    ids=["an hour old", "expired", "handed off", "a claim by any author counts"],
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


def test_a_blocker_in_the_body_section_holds_the_item_while_open() -> None:
    item = replace(AGENT_SLICE, body=blocked_in_body(BLOCKER))
    blocker = issue(BLOCKER, title="The step before", state="open")
    chosen = pick(
        tracker(item, blocker, AGENT_SLICE_LATER, path=(AGENT_STEP, AGENT_STEP_LATER)), NOW
    )
    assert chosen.number == AGENT_STEP_LATER


def test_a_closed_blocker_in_the_relation_does_not_hold_the_item() -> None:
    item = replace(AGENT_SLICE, blocked_by=(BLOCKER,))
    blocker = issue(BLOCKER, state="closed")
    chosen = pick(
        tracker(item, blocker, AGENT_SLICE_LATER, path=(AGENT_STEP, AGENT_STEP_LATER)), NOW
    )
    assert chosen.number == AGENT_STEP


def test_a_blocker_the_snapshot_lacks_holds_the_item() -> None:
    item = replace(AGENT_SLICE, blocked_by=(BLOCKER,))
    chosen = pick(tracker(item), NOW)
    assert chosen.number is None
    assert "lacks" in dict(chosen.skipped)[AGENT_STEP]


@pytest.mark.parametrize(
    "line",
    [
        f"- {FOREIGN_REPO}{ref(BLOCKER)} upstream",
    ],
    ids=["short reference"],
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


@pytest.mark.parametrize(
    ("closing", "stacks"),
    [
        (pr(970, f"Closes {ref(BLOCKER)}", "owner-merges"), True),
        (pr(970, f"Fixes {ref(BLOCKER)}", title="[speculative: a = b]"), False),
        (pr(970, f"Closes {ref(BLOCKER)}"), False),
        (pr(970, f"Closes {ref(BLOCKER)}", "owner-merges", author="NONE"), False),
    ],
    ids=[
        "owner-merges",
        "speculative, never stacked on",
        "not held",
        "held, by an outsider",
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
        (f"Fixes {FOREIGN_REPO}{ref(AGENT_STEP)}", "claude/elsewhere", False),
        (f"Refs {ref(AGENT_STEP)}", "claude/elsewhere", False),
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
        (pr(970, f"Refs {ref(AGENT_STEP)}", title="a = b", head=f"claude/{AGENT_STEP}-a"), True),
    ],
    ids=["speculative on the item branch", "not speculative"],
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
        pr(970, f"Closes {ref(AGENT_STEP)}", head_repo="a-fork/example-repo"),
    ],
    ids=["an outsider", "from a fork"],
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


def test_a_named_issue_comes_first_when_pickable() -> None:
    t = tracker(AGENT_SLICE, GROUND)
    assert (pick(t, NOW, GROUND_ITEM).number, pick(t, NOW, GROUND_ITEM).rule) == (
        GROUND_ITEM,
        RULE_NAMED,
    )
    held = replace(GROUND, labels=GROUND.labels | {"needs-gcp"})
    chosen = pick(tracker(AGENT_SLICE, held), NOW, GROUND_ITEM)
    assert (chosen.number, chosen.rule) == (AGENT_STEP, RULE_SLICE)
    assert chosen.warnings


@pytest.mark.parametrize("lane", [None, "none"])
def test_no_owner_lane_lets_the_pick_run(lane: str | None) -> None:
    assert pick(tracker(AGENT_SLICE, lane=lane), NOW).number == AGENT_STEP


def test_an_owner_lane_stops_the_pick() -> None:
    chosen = pick(tracker(AGENT_SLICE, lane="the agent epic — agent/**"), NOW)
    assert chosen.number is None
    assert "Owner lane" in chosen.rule


@pytest.mark.parametrize(
    "body",
    [
        "Mode: full\n- Owner lane: none\n",
        "Mode: full\nThe Owner lane is the agent epic\n",
    ],
    ids=["a bullet", "prose in the steering lines"],
)
def test_an_owner_lane_line_that_cannot_be_read_stops_the_pick(body: str) -> None:
    lane = owner_lane(body)
    assert lane is not None and lane.startswith("unreadable: ")
    chosen = pick(tracker(AGENT_SLICE, lane=lane), NOW)
    assert chosen.number is None
    assert "Owner lane" in chosen.rule


TABLE_HEAD = "<summary>The path</summary>\n\n| # | Step |\n|---|---|\n"


@pytest.mark.parametrize(
    "body",
    [
        "no table here",
        f"{TABLE_HEAD}| 1 | {ref(957)} a |\n| 2 | {ref(957)} b |\n",
    ],
    ids=["no table", "twice"],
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


@pytest.mark.parametrize("association", ["NONE"])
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
    assert chosen.warnings
    held = replace(AGENT_SLICE, labels=AGENT_SLICE.labels | {"needs-gcp"})
    t = replace(t, issues=dict(t.issues) | {AGENT_STEP: held})
    assert pick(t, NOW).number is None
    done = replace(AGENT_SLICE, state="closed")
    t = replace(t, issues=dict(t.issues) | {AGENT_STEP: done})
    assert pick(t, NOW).number == LEFTOVERS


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
        (owner_held("owner-machine"), [], "labelled `owner-machine`"),
        (
            owner_held(),
            [pr(970, "", "owner-merges", head=STEP_BRANCH)],
            f"PR {ref(970)} is held",
        ),
    ],
    ids=[
        "needs-owner in place of ready",
        "owner-machine alone",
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


def test_a_step_blocked_by_an_issue_waiting_on_the_owner_waits_on_the_owner() -> None:
    """The blocker is no slice item; the walk reads it through two links."""
    first = issue(BLOCKER, "platform", "needs-owner")
    middle = issue(BLOCKER + 1, "platform", "ready", blocked_by=(BLOCKER,))
    step = replace(AGENT_SLICE, body=blocked_in_body(BLOCKER + 1))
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
        (owner_held("needs-owner"), [GCP_STEP], []),
        (owner_held(), [], []),
        (owner_held(ready=True), [], [pr(970, "", head=STEP_BRANCH)]),
    ],
    ids=[
        "a live claim beside needs-owner",
        "another slice item needs GCP",
        "not ready, no owner label",
        "ready, an open PR not held",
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
    ],
    ids=["one that does not close it", "one by an outsider"],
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
        ([issue(BLOCKER, "platform")], {"blocked_by": (BLOCKER,)}),
        ([issue(BLOCKER, "platform", "needs-gcp")], {"blocked_by": (BLOCKER,)}),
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
        "a blocker not ready",
        "a blocker needing GCP",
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
    ],
    ids=["other sub-issues", "leftovers"],
)
def test_two_candidates_of_one_tier_under_one_epic_go_in_sub_issue_order(
    order: tuple[int, int], labels: tuple[str, ...], rule: str
) -> None:
    items = [issue(n, *labels) for n in order]
    chosen = pick(tracker(*items, path=(), under={GROUND_RULES: list(order)}), NOW)
    assert (chosen.number, chosen.rule) == (order[0], rule)


# The queue-rule line of ARCHITECTURE.md, pinned by phrases in the order of the profile's steps.

# Each Queue step of the profile, by the phrase the existing step test reads, beside the phrase
# that states it on the line; the line's phrases must appear in this order.


# Earlier wordings of the line, as (current, earlier) replacements, each of which the pin refuses.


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
