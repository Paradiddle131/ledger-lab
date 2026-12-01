"""The next item an unattended wake takes, by the queue rule of `docs/agents/autopilot.md`.

`pick(tracker, now)` is pure: it reads a snapshot of the tracker and answers the item and the rule
that chose it, or no item and the reason. The order:
1. an issue the routine prompt names, when it is pickable;
2. the first pickable step of the slice's path, in the order of the rows of the path table in the
   body of the open issue titled starting `Thin slice`, whether or not it is labelled `slice`
   (the path is owner input; a step without the label is warned);
3. else the first pickable other issue labelled `slice` (one off the path, such as a leftover
   that blocks a step), in epic order then sub-issue order, then any outside every epic by number;
4. else, once the slice has no open item or every open one waits on the owner, the first
   pickable other sub-issue not labelled `leftover`, in epic order then sub-issue order;
5. else, on the same condition, the first pickable issue labelled `leftover`, in epic order then
   sub-issue order.
The slice's items (`slice_items`) are the open steps of its path and every other open issue
labelled `slice`, an epic and the slice issue itself aside: steps 2 and 3 take only these, and the
slice has an open item exactly while one of them is open. While it has one and none is pickable,
the pick turns to steps 4 and 5 only when every open slice item waits on the owner
(`waits_on_owner`), naming them with what each waits on; while any waits on something else (a live
claim, `needs-gcp`, `blocked`, a missing `ready`, an open PR not held, a blocker that does not wait
on the owner), the pick is no item, naming them.

An item waits on the owner when it has at least one owner hold and nothing else keeps it from
being pickable. Owner holds: a label in OWNER_LABELS; an open PR that closes it and is held (one
carrying a label in HOLD_LABELS, not speculative); an open blocker in this repository that itself
waits on the owner, read transitively. A missing `ready` is excused only by the item's own owner
label or held PR, since the profile swaps `ready` for `needs-owner`; a blocker that is closed, or
open with a held PR to stack on, holds nothing. Read as not waiting on the owner: a blocker in
another repository, one the snapshot lacks, one met again on the walk (a cycle), and an item whose
comments or blocked-by relation the live snapshot could not read (`Tracker.unread`).
The epics are the sub-issues of the open issue titled `Roadmap`, in order. An epic (label `epic`)
and the slice issue itself are never picked.

Pickable, as the autopilot skill's step 3 says, with the profile's labels: open; labelled `ready`
(`ready` with `research` too); none of SKIP_LABELS nor a label starting `blocked:`; no live claim;
no open PR that closes it; and every issue it is blocked by, under its body's `## Blocked by`
section or through GitHub's blocked-by relation, closed, or open with a held PR that closes it, to
stack on. A blocker in another repository leaves the item unpickable.

A claim is read as the skill's `claim.sh` reads a comment (its patterns, any author): the latest
comment whose body starts `claimed <time> <wake id>` or `still on it <time> <wake id>` (after an
optional `🤖 `), live while its time is under three hours old and no comment starting `handoff`
(after an optional `🤖 ` or `## `, any case) follows it.

Only owner input steers (OWNER, MEMBER or COLLABORATOR, the skill's § Labels): the `Roadmap`, the
`Thin slice` issue and the Digest are read only from issues such an author opened, and more than
one of any is an error; a PR counts only when its author is owner input and its head branch is in
this repository. A PR closes an issue when its body says so with one of GitHub's closing keywords
(`#<n>`, `<owner>/<repo>#<n>` or the issue's URL, this repository's only), or when its head branch
is the item branch `claude/<n>-<slug>` and it is not titled `[speculative: ...]` (a speculative PR
only refers to its issue). A held PR, one to stack on, carries `owner-merges` or
`needs-local-verify` and is not titled `[speculative: ...]`, which the skill never stacks on.

A Digest whose `Owner lane:` line names a lane (anything but `none`) stops the pick, and so do two
such lines, a line of the steering block at the top of the body that mentions the lane in another
form, or a line opening with it after bullet, bold or quote marks (`owner_lane`): this module does
not read the lane's maps and globs, so a wake then picks by the skill's step 3 by hand.

The CLI (COMMAND) builds the snapshot live through `gh api` REST calls, paged by hand with
`per_page=100&page=<n>`, each call bounded by GH_TIMEOUT_S, for the repository `git remote get-url
origin` names; it prints the pick, exiting 0, or `none: <reason>`, exiting 3; a tracker it cannot
read as the rule needs exits 1. It only reads.
"""

import argparse
import json
import re
import subprocess
import sys
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from itertools import chain
from typing import Any

COMMAND = "uv run python platform/next_item.py"

ROADMAP_TITLE = "Roadmap"
SLICE_TITLE_PREFIX = "Thin slice"
DIGEST_TITLE = "Autopilot digest"
READY = "ready"
EPIC = "epic"
SLICE = "slice"
LEFTOVER = "leftover"
SKIP_LABELS = ("needs-gcp", "needs-owner", "blocked", "owner-machine")
OWNER_LABELS = ("needs-owner", "owner-machine")
HOLD_LABELS = ("owner-merges", "needs-local-verify")
OWNER_INPUT = frozenset({"OWNER", "MEMBER", "COLLABORATOR"})
CLAIM_LIFE = timedelta(hours=3)
GH_TIMEOUT_S = 60

RULE_NAMED = "named by the prompt"
RULE_SLICE = "the first pickable step of the slice's path, in path order"
RULE_SLICE_OFF_PATH = "no step of the path pickable: the first pickable slice item off the path"
SLICE_EMPTY = "the slice has no open item"
FIRST_EPIC_ITEM = "the first pickable other sub-issue in epic order"
FIRST_LEFTOVER = "nor any other sub-issue pickable: the first leftovers issue"
RULE_EPIC = f"{SLICE_EMPTY}: {FIRST_EPIC_ITEM}"
RULE_LEFTOVER = f"{SLICE_EMPTY}, {FIRST_LEFTOVER}"
SLICE_WAITS = "the slice has open items and none is pickable; off-slice work waits for the slice"
SLICE_ON_OWNER = "the slice waits on the owner"

_CLAIM = re.compile(r"(?:🤖 )?(?:claimed|still on it) ([0-9T:Z-]+) [0-9a-f]+")
_HANDOFF = re.compile(r"(?:🤖 |## )?handoff", re.IGNORECASE)
_CLOSING = re.compile(
    r"\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?):?\s+"
    r"(?:https?://github\.com/([\w.-]+/[\w.-]+)/issues/(\d+)|(?:([\w.-]+/[\w.-]+))?#(\d+))\b",
    re.IGNORECASE,
)
_URL_REF = re.compile(r"https?://github\.com/([\w.-]+/[\w.-]+)/(?:issues|pull)/(\d+)\b")
_REPO_REF = re.compile(r"(?<![\w/.-])([\w.-]+/[\w.-]+)#(\d+)\b")
_BARE_REF = re.compile(r"(?<![\w/])#(\d+)\b")
_LANE = re.compile(r"Owner lane:(.*)")
_HEADING = re.compile(r"#{1,6}\s")
_PATH_ROW = re.compile(r"\|\s*(\d+)\s*\|\s*#(\d+)\b")


@dataclass(frozen=True)
class Comment:
    body: str
    created_at: datetime
    author_association: str


@dataclass(frozen=True)
class Issue:
    number: int
    title: str
    state: str = "open"
    labels: frozenset[str] = frozenset()
    body: str = ""
    # GitHub's blocked-by relation, this repository's issues by number and another's as
    # `<owner>/<repo>#<n>`; the body's `## Blocked by` section is read from `body`.
    blocked_by: tuple[int, ...] = ()
    comments: tuple[Comment, ...] = ()
    author_association: str = ""
    foreign_blocked_by: tuple[str, ...] = ()


@dataclass(frozen=True)
class PullRequest:
    number: int
    title: str
    body: str = ""
    head: str = ""
    labels: frozenset[str] = frozenset()
    author_association: str = ""
    head_repo: str = ""


@dataclass(frozen=True)
class Tracker:
    """What the pick reads. `issues` holds every open issue and every issue a candidate is blocked
    by, open or closed; a blocker it lacks makes its candidate unpickable."""

    repo: str
    epics: tuple[int, ...]
    sub_issues: Mapping[int, tuple[int, ...]]
    issues: Mapping[int, Issue]
    pulls: tuple[PullRequest, ...] = ()
    owner_lane: str | None = None
    # Issues whose comments or blocked-by relation the live snapshot could not read; none is
    # read as waiting on the owner.
    unread: frozenset[int] = frozenset()


@dataclass(frozen=True)
class Pick:
    """The item and the rule that chose it, or no item (`number` None) and the reason in `rule`."""

    number: int | None
    rule: str
    stack_on: tuple[int, ...] = ()
    skipped: tuple[tuple[int, str], ...] = ()
    warnings: tuple[str, ...] = ()


class TrackerError(RuntimeError):
    """The tracker cannot be read as the queue rule needs it."""


def owned(issues: Iterable[Issue], titled: Callable[[str], bool], what: str) -> Issue | None:
    """The one open issue an owner-input author opened whose title `titled` accepts; more than
    one is an error, and one anyone else opened is not read."""
    found = [
        issue
        for issue in issues
        if issue.state == "open" and issue.author_association in OWNER_INPUT and titled(issue.title)
    ]
    if len(found) > 1:
        numbers = ", ".join(f"#{issue.number}" for issue in found)
        raise TrackerError(f"more than one open issue titled {what} by owner input: {numbers}")
    return found[0] if found else None


def slice_issue(tracker: Tracker) -> Issue | None:
    """The open issue titled starting `Thin slice`, opened by owner input."""
    return owned(
        tracker.issues.values(),
        lambda title: title.startswith(SLICE_TITLE_PREFIX),
        f"`{SLICE_TITLE_PREFIX}…`",
    )


def owner_lane(body: str) -> str | None:
    """The Digest's `Owner lane:` value, or None with no such line. A line it cannot read, which
    mentions the lane in the steering lines at the top of the body or opens with it in another
    form (a bullet, bold), or two lane lines, answer `unreadable: <line>`, which stops the pick."""
    lines = body.splitlines()
    top: list[str] = []
    for line in lines:
        if line.strip():
            top.append(line)
        elif top:
            break
    values: list[str] = []
    for line in lines:
        read = _LANE.fullmatch(line)
        if read:
            values.append(read.group(1).strip())
            continue
        opening = re.sub(r"^[\s>*_+-]+", "", line).lower()
        if opening.startswith("owner lane") or (line in top and "owner lane" in line.lower()):
            return f"unreadable: {line.strip()}"
    if len(values) > 1:
        return "unreadable: more than one `Owner lane:` line"
    return values[0] if values else None


def _ref(repo: str, other: str, number: str) -> tuple[int | None, str | None]:
    """A reference as this repository's issue number, or as another repository's issue."""
    if other.lower() == repo.lower():
        return int(number), None
    return None, f"{other}#{number}"


def slice_path(body: str) -> tuple[int, ...]:
    """The issue numbers of the path table's rows, in row order: the first table after the line
    that names `The path`, each data row a step number then a cell starting `#<n>`."""
    lines = body.splitlines()
    start = next((i for i, line in enumerate(lines) if "The path" in line), None)
    if start is None:
        raise TrackerError("the slice issue's body names no `The path` table")
    rows: list[str] = []
    for line in lines[start + 1 :]:
        stripped = line.strip()
        if stripped.startswith("|"):
            rows.append(stripped)
        elif rows:
            break
    if len(rows) < 3:
        raise TrackerError("the slice issue's path table has no rows")
    numbers: list[int] = []
    for row in rows[2:]:  # the header and its separator first
        read = _PATH_ROW.match(row)
        if not read:
            raise TrackerError(f"a path row is not `| <step> | #<n> …`: {row}")
        number = int(read.group(2))
        if number in numbers:
            raise TrackerError(f"the path lists #{number} twice")
        numbers.append(number)
    return tuple(numbers)


def blocked_by_section(body: str, repo: str) -> tuple[tuple[int, ...], tuple[str, ...]]:
    """The issues the body's `## Blocked by` section references, up to the next heading, HTML
    block or rule: this repository's by number, and another repository's (`<owner>/<repo>#<n>` or
    its URL) as `<owner>/<repo>#<n>`."""
    numbers: list[int] = []
    foreign: list[str] = []
    inside = False
    for line in body.splitlines():
        stripped = line.strip()
        if re.fullmatch(r"##\s+Blocked by\s*", stripped, re.IGNORECASE):
            inside = True
            continue
        if inside and (
            _HEADING.match(stripped) or stripped.startswith("<") or stripped.startswith("---")
        ):
            inside = False
        if not inside:
            continue
        for pattern in (_URL_REF, _REPO_REF):
            for other, number in pattern.findall(stripped):
                local, elsewhere = _ref(repo, other, number)
                if local is not None:
                    numbers.append(local)
                if elsewhere is not None:
                    foreign.append(elsewhere)
            stripped = pattern.sub(" ", stripped)
        numbers += [int(n) for n in _BARE_REF.findall(stripped)]
    return tuple(dict.fromkeys(numbers)), tuple(dict.fromkeys(foreign))


def closes(pr: PullRequest, repo: str) -> frozenset[int]:
    """The issues of `repo` an open PR closes: a closing keyword in its body before `#<n>`,
    `<owner>/<repo>#<n>` or the issue's URL, this repository's only, or its head branch
    `claude/<n>-<slug>` unless it is a speculative PR, which only refers to its issue."""
    numbers: set[int] = set()
    for url_repo, url_number, short_repo, short_number in _CLOSING.findall(pr.body):
        other, number = (url_repo, url_number) if url_number else (short_repo, short_number)
        if not other or other.lower() == repo.lower():
            numbers.add(int(number))
    branch = re.match(r"claude/(\d+)-", pr.head)
    if branch and not speculative(pr):
        numbers.add(int(branch.group(1)))
    return frozenset(numbers)


def counted(pr: PullRequest, repo: str) -> bool:
    """Whether the PR counts: opened by owner input from a branch of this repository."""
    return pr.author_association in OWNER_INPUT and pr.head_repo.lower() == repo.lower()


def speculative(pr: PullRequest) -> bool:
    return pr.title.startswith("[speculative:")


def held(pr: PullRequest) -> bool:
    """Whether a blocked item may stack on the PR: held by a label, and not speculative."""
    return bool(pr.labels & set(HOLD_LABELS)) and not speculative(pr)


def live_claim(issue: Issue, now: datetime) -> datetime | None:
    """The time of the issue's live claim, or None."""
    claim: datetime | None = None
    for comment in sorted(issue.comments, key=lambda c: c.created_at):
        read = _CLAIM.match(comment.body)
        if read:
            try:
                claim = datetime.fromisoformat(read.group(1))
            except ValueError:
                claim = comment.created_at
            if claim.tzinfo is None:
                claim = claim.replace(tzinfo=UTC)
        elif _HANDOFF.match(comment.body):
            claim = None
    if claim is not None and now - claim < CLAIM_LIFE:
        return claim
    return None


def _skip_label(labels: frozenset[str]) -> str | None:
    for label in sorted(labels):
        if label in SKIP_LABELS or label.startswith("blocked:"):
            return label
    return None


def unpickable(
    number: int, tracker: Tracker, now: datetime, slice_number: int | None
) -> tuple[str | None, tuple[int, ...]]:
    """Why the issue is not pickable (None when it is), and the held PRs it would stack on."""
    issue = tracker.issues.get(number)
    if issue is None:
        return "not among the open issues", ()
    if issue.state != "open":
        return "closed", ()
    if EPIC in issue.labels:
        return "an epic", ()
    if number == slice_number:
        return "the slice issue itself", ()
    if READY not in issue.labels:
        return f"not labelled `{READY}`", ()
    label = _skip_label(issue.labels)
    if label:
        return f"labelled `{label}`", ()
    claim = live_claim(issue, now)
    if claim:
        return f"claimed at {claim:%Y-%m-%dT%H:%MZ}, under three hours ago", ()
    pulls = [pr for pr in tracker.pulls if counted(pr, tracker.repo)]
    closing = {pr.number: closes(pr, tracker.repo) for pr in pulls}
    open_prs = [pr for pr in pulls if number in closing[pr.number]]
    if open_prs:
        return f"an open PR closes it: #{open_prs[0].number}", ()
    in_body, foreign_in_body = blocked_by_section(issue.body, tracker.repo)
    foreign = (*foreign_in_body, *issue.foreign_blocked_by)
    if foreign:
        return f"blocked by {foreign[0]}, in another repository", ()
    stack: list[int] = []
    for blocker in dict.fromkeys((*in_body, *issue.blocked_by)):
        if blocker == number:
            continue
        known = tracker.issues.get(blocker)
        if known is None:
            return f"blocked by #{blocker}, whose state the snapshot lacks", ()
        if known.state == "open":
            holding = [pr for pr in pulls if blocker in closing[pr.number] and held(pr)]
            if not holding:
                return f"blocked by #{blocker}, open", ()
            stack.append(holding[0].number)
    return None, tuple(stack)


def _owner_held_prs(number: int, tracker: Tracker) -> tuple[list[int], list[int]]:
    """The counted open PRs that close the issue: the held ones and the others, by number."""
    held_prs: list[int] = []
    others: list[int] = []
    for pr in tracker.pulls:
        if counted(pr, tracker.repo) and number in closes(pr, tracker.repo):
            (held_prs if held(pr) else others).append(pr.number)
    return held_prs, others


def waits_on_owner(
    number: int,
    tracker: Tracker,
    now: datetime,
    slice_number: int | None,
    seen: frozenset[int] = frozenset(),
) -> str | None:
    """What the open issue waits on when it waits on the owner alone, or None: see the module's
    docstring. `seen` holds the issues above it on the blocker walk; meeting one again is a cycle,
    read as not waiting on the owner."""
    issue = tracker.issues.get(number)
    if (
        issue is None
        or issue.state != "open"
        or EPIC in issue.labels
        or number == slice_number
        or number in tracker.unread
    ):
        return None
    owner_labels = sorted(issue.labels & set(OWNER_LABELS))
    other_label = _skip_label(issue.labels - set(OWNER_LABELS))
    if other_label or live_claim(issue, now):
        return None
    held_prs, other_prs = _owner_held_prs(number, tracker)
    if other_prs:
        return None
    if READY not in issue.labels and not (owner_labels or held_prs):
        return None
    in_body, foreign_in_body = blocked_by_section(issue.body, tracker.repo)
    if foreign_in_body or issue.foreign_blocked_by:
        return None
    holds = [f"labelled `{label}`" for label in owner_labels]
    holds += [f"PR #{n} is held" for n in held_prs]
    for blocker in dict.fromkeys((*in_body, *issue.blocked_by)):
        if blocker == number:
            continue
        known = tracker.issues.get(blocker)
        if known is None or blocker in seen:
            return None
        if known.state != "open" or _owner_held_prs(blocker, tracker)[0]:
            continue  # closed, or a held PR to stack on: no hold
        if waits_on_owner(blocker, tracker, now, slice_number, seen | {number}) is None:
            return None
        holds.append(f"blocked by #{blocker}, which waits on the owner")
    return ", ".join(holds) or None


def _sub_issues(tracker: Tracker) -> Iterator[int]:
    for epic in tracker.epics:
        yield from tracker.sub_issues.get(epic, ())


def slice_items(
    tracker: Tracker, path: Sequence[int], slice_number: int | None
) -> tuple[tuple[int, ...], tuple[int, ...]]:
    """The slice's items, the one set both its pick steps and its hold read: on the path, its open
    steps in row order whatever their labels; off it, every other open issue labelled `slice`,
    the epics' sub-issues in epic then sub-issue order, then any outside every epic by number. An
    epic and the slice issue itself are never one."""

    def item(n: int) -> bool:
        issue = tracker.issues.get(n)
        return (
            issue is not None
            and issue.state == "open"
            and EPIC not in issue.labels
            and n != slice_number
        )

    on_path = tuple(n for n in path if item(n))
    placed = list(_sub_issues(tracker))
    elsewhere = sorted(n for n in tracker.issues if n not in placed)
    off_path = tuple(
        dict.fromkeys(
            n
            for n in (*placed, *elsewhere)
            if n not in path and item(n) and SLICE in tracker.issues[n].labels
        )
    )
    return on_path, off_path


def pick(tracker: Tracker, now: datetime, named: int | None = None) -> Pick:
    """The next item by the queue rule; see the module's docstring."""
    lane = (tracker.owner_lane or "").strip()
    if lane and lane.lower() != "none":
        return Pick(
            None,
            f"the Digest names an Owner lane ({lane}), which this picker does not read: pick by "
            "the skill's step 3 by hand",
        )
    the_slice = slice_issue(tracker)
    slice_number = the_slice.number if the_slice else None
    path = slice_path(the_slice.body) if the_slice else ()
    warnings: list[str] = []
    if the_slice is None:
        warnings.append(f"no open issue titled `{SLICE_TITLE_PREFIX}…`: no slice path")
    labelled = sorted(
        n for n, issue in tracker.issues.items() if issue.state == "open" and SLICE in issue.labels
    )
    for n in labelled:
        if n not in path:
            warnings.append(f"#{n} is labelled `{SLICE}` but not on the slice path")
    for n in sorted(tracker.unread):
        warnings.append(f"#{n}'s comments or blockers could not be read: not read as owner-held")
    skipped: dict[int, str] = {}

    def first(candidates: Iterable[int], wanted: Callable[[Issue], bool], rule: str) -> Pick | None:
        for n in candidates:
            if n in skipped:
                continue
            issue = tracker.issues.get(n)
            if issue is not None and not wanted(issue):
                continue
            reason, stack = unpickable(n, tracker, now, slice_number)
            if reason is None:
                return Pick(n, rule, stack, tuple(skipped.items()), tuple(warnings))
            skipped[n] = reason
        return None

    if named is not None:
        chosen = first([named], lambda _: True, RULE_NAMED)
        if chosen:
            return chosen
        warnings.append(f"the named #{named} is not pickable: {skipped[named]}")
    for n in path:
        issue = tracker.issues.get(n)
        if issue is not None and issue.state == "open" and SLICE not in issue.labels:
            warnings.append(f"#{n} is on the slice path but not labelled `{SLICE}`")
    on_path, off_path = slice_items(tracker, path, slice_number)
    chosen = first(on_path, lambda _: True, RULE_SLICE) or first(
        off_path, lambda _: True, RULE_SLICE_OFF_PATH
    )
    if chosen:
        return chosen
    open_items = sorted({*on_path, *off_path})
    rule_epic, rule_leftover, nothing = RULE_EPIC, RULE_LEFTOVER, "nothing pickable"
    if open_items:
        waits = {n: waits_on_owner(n, tracker, now, slice_number) for n in open_items}
        if any(why is None for why in waits.values()):
            listed = ", ".join(f"#{n}" for n in open_items)
            return Pick(
                None, f"{SLICE_WAITS} (open: {listed})", (), tuple(skipped.items()), tuple(warnings)
            )
        held_items = "; ".join(f"#{n}: {why}" for n, why in waits.items())
        on_owner = f"{SLICE_ON_OWNER} ({held_items})"
        rule_epic = f"{on_owner}: {FIRST_EPIC_ITEM}"
        rule_leftover = f"{on_owner}, {FIRST_LEFTOVER}"
        nothing = f"{on_owner}, and nothing off the slice is pickable"
    chosen = first(
        _sub_issues(tracker), lambda issue: LEFTOVER not in issue.labels, rule_epic
    ) or first(_sub_issues(tracker), lambda issue: LEFTOVER in issue.labels, rule_leftover)
    if chosen:
        return chosen
    return Pick(None, nothing, (), tuple(skipped.items()), tuple(warnings))


# The live snapshot, through `gh api` REST calls only.

Get = Callable[[str], Any]


def origin_repo(url: str) -> str:
    """`<owner>/<name>` from an origin URL: https, ssh or the cloud proxy's form."""
    cleaned = re.sub(r"\.git$", "", url.strip().rstrip("/"))
    read = re.search(r"[:/]([^/:]+/[^/:]+)$", cleaned)
    if not read:
        raise TrackerError("the origin remote names no `<owner>/<name>`")
    return read.group(1)


def gh_get(path: str) -> Any:
    try:
        ran = subprocess.run(  # noqa: S603
            ["gh", "api", "-H", "Accept: application/vnd.github+json", path],  # noqa: S607
            capture_output=True,
            text=True,
            check=False,
            timeout=GH_TIMEOUT_S,
        )
    except subprocess.TimeoutExpired as stalled:
        raise TrackerError(f"gh api {path} gave no answer in {GH_TIMEOUT_S} s") from stalled
    if ran.returncode != 0:
        raise TrackerError(f"gh api {path} failed: {ran.stderr.strip()[:300]}")
    return json.loads(ran.stdout)


def pages(get: Get, path: str) -> list[dict[str, Any]]:
    """Every item of a listing, page by page, until a page holds fewer than a hundred."""
    joiner = "&" if "?" in path else "?"
    items: list[dict[str, Any]] = []
    for page in range(1, 101):
        answer = get(f"{path}{joiner}per_page=100&page={page}")
        if not isinstance(answer, list):
            raise TrackerError(f"{path} answered no list")
        items += answer
        if len(answer) < 100:
            return items
    raise TrackerError(f"{path} has more than a hundred pages")


def _issue(raw: Mapping[str, Any]) -> Issue:
    return Issue(
        number=int(raw["number"]),
        title=str(raw.get("title") or ""),
        state=str(raw.get("state") or ""),
        labels=frozenset(str(label["name"]) for label in raw.get("labels") or ()),
        body=str(raw.get("body") or ""),
        author_association=str(raw.get("author_association") or ""),
    )


def _repo_of(raw: Mapping[str, Any]) -> str:
    """The repository an issue in an answer belongs to, from its `repository_url`; empty when it
    names none, which no repository matches."""
    read = re.search(r"/repos/([^/]+/[^/]+)$", str(raw.get("repository_url") or ""))
    return read.group(1) if read else ""


def _time(text: str) -> datetime:
    return datetime.fromisoformat(text)


def build_tracker(repo: str, get: Get, named: int | None = None) -> Tracker:
    """The snapshot `pick` reads, read live: every open issue, the Roadmap's epics and their
    sub-issues in order, the open PRs, the Digest's Owner lane, and, for each candidate that
    labels alone leave pickable, its comments, its blocked-by relation and its blockers' states;
    then the same for every open slice item and, transitively, its open blockers in this
    repository, which `waits_on_owner` reads. One of those last it cannot read is put in
    `unread` rather than failing the pick."""
    base = f"repos/{repo}"
    issues: dict[int, Issue] = {}
    for raw in pages(get, f"{base}/issues?state=open"):
        if "pull_request" not in raw:
            issue = _issue(raw)
            issues[issue.number] = issue
    pulls = tuple(
        PullRequest(
            number=int(raw["number"]),
            title=str(raw.get("title") or ""),
            body=str(raw.get("body") or ""),
            head=str((raw.get("head") or {}).get("ref") or ""),
            labels=frozenset(str(label["name"]) for label in raw.get("labels") or ()),
            author_association=str(raw.get("author_association") or ""),
            head_repo=str(((raw.get("head") or {}).get("repo") or {}).get("full_name") or ""),
        )
        for raw in pages(get, f"{base}/pulls?state=open")
    )
    roadmap = owned(issues.values(), lambda title: title == ROADMAP_TITLE, f"`{ROADMAP_TITLE}`")
    if roadmap is None:
        raise TrackerError(f"no open issue titled `{ROADMAP_TITLE}` by owner input")

    def children(number: int) -> tuple[int, ...]:
        """The sub-issues in order; one in another repository is left out, never read as this
        repository's issue of the same number."""
        found: list[int] = []
        for raw in pages(get, f"{base}/issues/{number}/sub_issues"):
            if _repo_of(raw).lower() != repo.lower():
                continue
            child = _issue(raw)
            issues.setdefault(child.number, child)
            found.append(child.number)
        return tuple(found)

    epics = children(roadmap.number)
    sub_issues = {epic: children(epic) for epic in epics}
    digest = owned(issues.values(), lambda title: title == DIGEST_TITLE, f"`{DIGEST_TITLE}`")
    lane = owner_lane(digest.body) if digest else None

    labels_only = Tracker(repo, epics, sub_issues, issues)
    the_slice = slice_issue(labels_only)
    path = slice_path(the_slice.body) if the_slice else ()
    candidates = dict.fromkeys(
        n
        for n in (
            *([named] if named is not None else []),
            *chain(*slice_items(labels_only, path, the_slice.number if the_slice else None)),
            *_sub_issues(labels_only),
        )
        if n in issues
        and issues[n].state == "open"
        and READY in issues[n].labels
        and EPIC not in issues[n].labels
        and _skip_label(issues[n].labels) is None
    )

    def details(issue: Issue) -> tuple[Issue, list[Issue]]:
        number = issue.number
        comments = tuple(
            Comment(
                body=str(raw.get("body") or ""),
                created_at=_time(str(raw["created_at"])),
                author_association=str(raw.get("author_association") or ""),
            )
            for raw in pages(get, f"{base}/issues/{number}/comments")
        )
        blockers: list[Issue] = []
        foreign: list[str] = []
        for raw in pages(get, f"{base}/issues/{number}/dependencies/blocked_by"):
            if _repo_of(raw).lower() == repo.lower():
                blockers.append(_issue(raw))
            else:  # another repository's issue, never read as this one's of the same number
                foreign.append(f"{_repo_of(raw) or '<unknown repository>'}#{raw['number']}")
        detailed = replace(
            issue,
            blocked_by=tuple(b.number for b in blockers),
            comments=comments,
            foreign_blocked_by=tuple(foreign),
        )
        return detailed, blockers

    read: set[int] = set()
    unread: set[int] = set()

    def read_details(numbers: Iterable[int], strict: bool) -> None:
        todo = [issues[n] for n in dict.fromkeys(numbers) if n not in read | unread]

        def attempt(issue: Issue) -> tuple[Issue, list[Issue]] | int:
            if strict:
                return details(issue)
            try:
                return details(issue)
            except TrackerError:
                return issue.number

        with ThreadPoolExecutor(max_workers=8) as pool:
            for answer in pool.map(attempt, todo):
                if isinstance(answer, int):
                    unread.add(answer)
                    continue
                detailed, blockers = answer
                issues[detailed.number] = detailed
                read.add(detailed.number)
                for blocker in blockers:
                    issues.setdefault(blocker.number, blocker)

    def read_missing(numbers: Iterable[int]) -> None:
        for blocker in sorted(set(numbers) - set(issues)):
            # One that cannot be read is left out: its candidate is then unpickable, saying so.
            with suppress(TrackerError):
                issues[blocker] = _issue(get(f"{base}/issues/{blocker}"))

    read_details(candidates, strict=True)
    read_missing(b for n in candidates for b in blocked_by_section(issues[n].body, repo)[0])
    # What `waits_on_owner` reads: the open slice items and their open blockers, transitively.
    frontier = [
        n
        for n in chain(*slice_items(labels_only, path, the_slice.number if the_slice else None))
        if issues[n].state == "open"
    ]
    while frontier:
        read_details(frontier, strict=False)
        blockers = [
            b
            for n in frontier
            if n in read
            for b in (*blocked_by_section(issues[n].body, repo)[0], *issues[n].blocked_by)
        ]
        read_missing(blockers)
        frontier = [
            b
            for b in dict.fromkeys(blockers)
            if b in issues and issues[b].state == "open" and b not in read | unread
        ]
    return Tracker(repo, epics, sub_issues, issues, pulls, lane, frozenset(unread))


def main(argv: Sequence[str] | None = None, get: Get = gh_get) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    parser.add_argument("--issue", type=int, help="the issue the routine prompt names")
    parser.add_argument(
        "--explain",
        action="store_true",
        help="also print the candidates passed over before the pick, with their reasons",
    )
    args = parser.parse_args(argv)
    try:
        url = subprocess.run(
            ["git", "remote", "get-url", "origin"],  # noqa: S607
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        tracker = build_tracker(origin_repo(url), get, args.issue)
        chosen = pick(tracker, datetime.now(UTC), args.issue)
    except (TrackerError, subprocess.CalledProcessError, KeyError, ValueError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    for warning in chosen.warnings:
        print(f"warning: {warning}", file=sys.stderr)
    if args.explain:
        for number, reason in chosen.skipped:
            print(f"skipped #{number}: {reason}")
    if chosen.number is None:
        print(f"none: {chosen.rule}")
        return 3
    title = tracker.issues[chosen.number].title
    stack = "".join(f"; stack on PR #{n}" for n in chosen.stack_on)
    print(f"#{chosen.number} {title} ({chosen.rule}{stack})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
