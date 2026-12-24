# Autopilot profile — ledger-lab

Unattended cloud wakes follow the `cloud:autopilot` skill with the slots below.
A wake with no `~/.claude/cloud-target` (setup did not run, so no skill or shared rule is loaded) first runs `bash ../loadout/cloud/setup.sh ledger-lab` and reads `../loadout/cloud/skills/autopilot/SKILL.md`.
The routine prompt: "Follow `docs/agents/autopilot.md` in ledger-lab and do one wake." (optionally "on #n").
Standing permission: push the item branches and a resumed agent PR's branch, open and edit their PRs, issues and labels, comment, and merge under the merge policy below.

## Merge policy

The owner merges a PR that changes `AGENTS.md § Guardrails` or spends money; the wake labels it `owner-merges` and never removes that label.
An `owner-machine` item's PR carries `needs-local-verify`.
Every other PR is the wake's to merge once its gates and review records pass.
CI on main skips `make landed`: when the PR and main both changed `models/` or `ingest/`, update the PR and redo both records.

## Digest

Steering lines at the top of the open issue titled `Autopilot digest`, which only the owner edits: `Mode: full` and `Owner lane: none`.
`Mode: offline` means no GCP call and no fetch from a data source's host; no `Mode` line means `full`.

## Queue

1. The epics under the open issue titled `Roadmap`, in order: each epic's sub-issues in order.
2. Any other `ready` issue, oldest first.

Labels: `ready` is the skill's `agent:ready`; `blocked` stands for its `blocked: *`; `owner-machine` work runs only on the owner's computer, so wakes skip it.

## Environment holds

`needs-gcp`: the item calls GCP and `uv run python platform/gcp_project.py` prints `elsewhere`, or the Digest says `Mode: offline`.
A wake where it prints `own` and the mode is `full` gives such an item back to `ready` when the hold's only reason was the environment.

## Gates

`cloud`: the review skill's `ci_wait.py` (CI runs `make check`); where `platform/gcp_project.py` prints `own`, also `make landed` beside it; where Docker runs (start `dockerd` if needed), then `make stack-test` and `make stack-down`, never beside `make landed` or a full pytest: together they run out of a session's 16 GB.

## Never

- Commit a person's name, even in a licensed sample, a fixture or a note.
