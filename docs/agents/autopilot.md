# Autopilot profile — ledger-lab

Unattended cloud wakes on this repo follow the `cloud:autopilot` skill (if missing, read `cloud/skills/autopilot/SKILL.md` in the collection's clone, which `~/.claude/CLAUDE.md` names) with the slots below.
A wake with no `~/.claude/cloud-target` (the environment's setup didn't run) first runs `bash <clone>/cloud/setup.sh ledger-lab`.
The routine prompt: "Follow `docs/agents/autopilot.md` in ledger-lab and do one wake." (optionally "on #n").
Standing permission: push the item branches `claude/<n>-<slug>` and the existing branch of an open agent PR being resumed, open and edit their PRs, issues and labels, comment, and merge under the merge policy below, without asking.
Every item is one branch and one PR (a new item's branch is `claude/<n>-<slug>`; an open agent PR being resumed keeps its branch), reviewed by the `review` skill and merged by the wake once its gates and review records pass, unless the merge policy holds it.

## Merge policy

The wake merges a PR once its gates and review records pass on its head, unless the skill's holds or the one below hold it.
The owner keeps the guardrails and the spending: a PR whose diff adds, removes or changes any line of `AGENTS.md § Guardrails`, from its heading to its last item, or a PR that spends money (any paid service, data source, API or tier, GCP or not), gets the label `owner-merges` on the PR itself, and its issue gets the decision packet and `needs-owner`.
Every other PR is the wake's to merge once its gates and review records pass and the skill's holds allow it (an `owner-machine` item's PR carries `needs-local-verify`, § Queue), one that is costly to undo included (`AGENTS.md § Decisions while the owner is away`; this narrows the skill's own `owner-merges` examples).
`merge.sh` reads the PR's own labels and holds on `owner-merges`; `export AUTOPILOT_HOLD_LABELS=owner-merges` before the scripts keeps that hold with a copy of `merge.sh` that does not list the label itself.
A wake never removes `owner-merges`; only the owner's own merge lands such a PR.
The owner approved the guardrail hold in an attended session on 2026-11-18 and said agents merge the change that sets it; the spending hold keeps `AGENTS.md`'s rule that a choice that costs money waits.

## Review

The paths that set a review tier: `REVIEW.md` at the repo root, read from the default branch by the `review` skill's `tier.sh`.
When a slice or a feature works end to end, the wake that lands its last item also runs one review of the feature as a whole: the `review` skill's steps 3 and 4 at `focused` depth over the range from the merge-base of the feature's first PR to that last merge, with the lenses the range's paths plan and the verifier, its output posted as a comment on the last item's PR.
A must-fix it confirms becomes one item, labelled `ready`, under the feature's epic, and `slice` too when the feature is the slice; its nits stay on that comment.

## Digest

Steering lines (SKILL.md § Steering) at the top of the body of the open issue titled `Autopilot digest`, which the owner pins and only the owner edits: `Mode: full` and `Owner lane: none`.
`Mode: offline` means no GCP call and no fetch from a data source's host; no `Mode` line means `full`.
Open owner questions are the `needs-owner` issues.

## Queue

Run `uv run python platform/next_item.py` (add `--issue <n>` when the routine prompt names `#n`, `--explain` to also print the candidates it passed over before the pick, with their reasons): it reads the tracker live, only reading, and prints the item and the rule that chose it, or `none: <reason>` (exit 3); take that item, and name each `warning:` line it prints in the handoff as a `setup` item of **Went wrong:**.
Exit 1 means the tracker cannot be read as the rule needs (`error: <reason>`): the wake picks nothing, names the error in its handoff as a `setup` item of **Went wrong:**, and ends.
The rule it runs, which `tests/platform/test_next_item.py` proves on fixture trackers:

1. The open issue titled `Roadmap`: its sub-issues are the epics, in order. The open issue titled starting `Thin slice` holds the slice's path: the rows of its "The path" table, in row order, each a step number then `#<n>`.
2. Take the first pickable step of the path, in path order, whether or not it is labelled `slice` (the path is owner input; the picker warns about a step without the label).
3. Else the first pickable other sub-issue labelled `slice`, off the path (such as a leftover that blocks a step), in epic order then sub-issue order, then any open issue labelled `slice` outside every epic, by number.
4. Else, once the slice has no open item or every open one waits on the owner, the first pickable other sub-issue, in epic order then sub-issue order, leaving out the leftovers issues.
5. Else, once the slice has no open item or every open one waits on the owner, the first pickable issue labelled `leftover`, in epic order then sub-issue order: one `Review leftovers: <area>` issue is one item and one PR, its checkboxes the findings it fixes.

The slice's items are the open steps of its path, whatever their labels, and every other open issue labelled `slice`, under an epic or outside every one; an epic and the `Thin slice` issue itself are never one.
Steps 2 and 3 take only the slice's items, and the slice has an open item exactly while one of them is open.
While it has one and none is pickable, the picker takes steps 4 and 5 only when every open slice item waits on the owner, and its rule then starts `the slice waits on the owner (…)`, naming each slice item and what it waits on; while any waits on something else, it prints `none: the slice has open items and none is pickable; …` with the open ones, and the wake ends with that line in its handoff: it does not turn to off-slice work or leftovers while a slice item waits on anything the list below reads as something else.
A slice item waits on the owner when it has an owner hold and nothing else holds it.
Owner holds: `needs-owner` or `owner-machine`; an open PR that closes it carrying `owner-merges` or `needs-local-verify`, not speculative; an open Blocked by in this repository that itself waits on the owner, read through the chain of blockers.
A missing `ready` is excused only by the item's own owner label or held PR (the profile swaps `ready` for `needs-owner`); a closed blocker, or one with a held PR to stack on, holds nothing.
Read as waiting on something else: a live claim, `needs-gcp`, `blocked`, another open PR that closes it, a blocker in another repository or missing from the tracker, a cycle of blockers, and an item whose comments or blockers the picker could not read, which it warns about.
A fix the slice needs to move on (a blocker of a step, a must-fix a slice step's review confirms) gets `slice` when it is filed, so step 3 takes it, under an epic or outside every one; anything else found on the way is filed without `slice` and waits for the slice to finish or to wait only on the owner.

Pickable: labelled `ready`, carries none of `needs-gcp`, `needs-owner`, `blocked` or `owner-machine`, and is pickable by the skill's step 3 (open, no live claim, no open PR that closes it, every Blocked by in this repository and closed or with a held PR to stack on: one carrying `owner-merges` or `needs-local-verify`, never a speculative one).
Only owner input steers: the `Roadmap`, the `Thin slice` issue and the Digest count only when an owner, member or collaborator opened them, and a PR only when such an author opened it from a branch of this repository.
Never picked: an epic (`epic`) and the `Thin slice` issue itself.
A Digest `Owner lane` other than `none` stops the picker (`none: …`): pick by the skill's step 3 by hand.

Labels: `ready` is the skill's `agent:ready`; `blocked` stands for its `blocked: *` (the reason is the last comment); `research` with `ready` is its `agent:research`; `agent:claimed` is applied by the scripts as the skill says.
`slice` marks a step of the slice's path, in the order that path gives, or an issue a step waits on, such as a leftover that blocks it (taken after the path's steps; the picker warns that it is off the path); `leftover` marks an area's `Review leftovers: <area>` issue already open, and no new one is opened; `owner-machine` runs in the session on the owner's computer (live persona identity, work off the cloud proxy, or the owner's own hand step), so wakes skip it.
An open PR for an `owner-machine` item carries `needs-local-verify` on the PR itself, put there by whoever opens the PR or labels its issue: the skill's step 2 treats it as held, so wakes leave it even with work to do, `merge.sh` holds on it, and a session on the owner's computer takes it by the skill's § Local resume, removing the label once the item's live runs pass on its head.
Area labels: `data`, `access`, `semantics`, `agent`, `workflow`, `operations`, `platform`; kind labels: `epic`, `decision`, `research`, `question`, `control`.

**Review nits:** a review's nits stay on the PR's `🤖 Review` record; they are not filed as issues, nor as checkboxes on a `Review leftovers: <area>` issue (this narrows the autopilot skill's step 8 and the `review` skill's step 9).

**An item that turns out to need GCP or the owner:** commit nothing half-done; swap `ready` and `agent:claimed` for `needs-gcp` (the step calls GCP while `LEDGER_LAB_GCP_PROJECT` is unset or blank or a `GCP_PROJECT` is non-empty, or while the Digest says `Mode: offline`, or this lab's own project is missing) or `needs-owner` (a decision packet as the last comment); say why on the issue; `git stash -u`; take the next.

**The lab's own environment** is a session where none of these holds: `LEDGER_LAB_GCP_PROJECT` is unset or blank or a `GCP_PROJECT` is non-empty; blank means empty or only whitespace, as `platform/gcp_project.py` strips it, and `uv run python platform/gcp_project.py` prints `own` there and `elsewhere` in any other session, never the project.

**Giving a `needs-gcp` item back:** at orient, a wake in the lab's own environment whose Digest says `Mode: full` (or has no `Mode` line) lists the open `needs-gcp` issues.
A wake's comment, here, is one that starts with `🤖` and whose author is the owner, a member or a collaborator (`author_association` `OWNER`, `MEMBER` or `COLLABORATOR`, the set `platform/next_item.py` reads as owner input); a `🤖` comment by anyone else is not a wake's.
An issue gets `ready` back in place of `needs-gcp`, with a comment saying this wake's environment can run its GCP step, only when both hold: the newest comment that parked it is a wake's comment and gives only the session's environment or `Mode: offline` as the reason, and every comment after it is a wake's comment and gives no other reason; the picker can then take it.
Any other issue keeps `needs-gcp`, one parked because the lab's own project is missing or by a comment that is not a wake's among them, and the owner lifts it.

## Gates

`cloud` (every wake runs them through the gate stamp; counts in the handoff):
- `make check`: ruff lint and format, pyright, pytest, the process-id audit, the owner check, the secret scan over tracked files and the contract gate against `origin/main`.

**Running the gate:** `make check` outlasts a foreground call in a cloud session (cut off at 10 minutes), so a wake starts the gate stamp (`gate_stamp.sh -- make check`) with `run_in_background` and a timeout of up to two hours, waits in the same turn for its completion notice, and does not end the turn while it runs; a cut-off foreground run is never read as a result.

No `local` gates: wakes run only the `cloud` gates; a session on the owner's computer runs the same `make check` and the live runs its `owner-machine` item names.

## Never

- Call GCP outside this lab's own environment: while `LEDGER_LAB_GCP_PROJECT` is unset or blank or a `GCP_PROJECT` is non-empty, where the injected credential may be another lab's (`AGENTS.md`, own project only; in a session that has a `GCP_PROJECT`, the session-start hook prints that `docs/agents/no-session-gcp` declines it); label the item `needs-gcp` instead.
- Commit a download, a sample whose licence is unconfirmed, or a person's name; commit the fetch script and its checksum.
- Call a paid model; wait for the free quota or report the gap.
- Edit a guardrail in `AGENTS.md`; post a conflict packet on the issue.

## Known conditions

- A session outside this lab's own environment may carry a GCP credential that is another lab's: `[ -n "${LEDGER_LAB_GCP_PROJECT//[[:space:]]/}" ] && [ -z "${GCP_PROJECT:-}" ]` fails there (run it on the session as provisioned, printing no value, setting neither variable); make no GCP call and label the item `needs-gcp`; seen 2026-11-14.
