# Autopilot profile — ledger-lab

Unattended cloud wakes on this repo follow the `cloud:autopilot` skill (if missing, read `cloud/skills/autopilot/SKILL.md` in the collection's clone, which `~/.claude/CLAUDE.md` names) with the slots below.
A wake with no `~/.claude/cloud-target` (the environment's setup didn't run) first runs `bash <clone>/cloud/setup.sh ledger-lab`.
The routine prompt: "Follow `docs/agents/autopilot.md` in ledger-lab and do one wake." (optionally "on #n").
Standing permission: push the item branches and the branch of an open agent PR being resumed, open and edit their PRs, issues and labels, comment, and merge under the merge policy below, without asking.

## Merge policy

The owner merges a PR that changes `AGENTS.md § Guardrails`, a grant (`access/`, IAM in `platform/gcp/`) or spends money; the wake labels it `owner-merges` and never removes that label.
An `owner-machine` PR carries `needs-local-verify`.
Every other PR is the wake's to merge once its gates and review records pass.

## Digest

Steering lines at the top of the open issue titled `Autopilot digest`, which only the owner edits: `Mode: full` and `Owner lane: none`.
`Mode: offline` means no GCP call and no fetch from a data source's host; no `Mode` line means `full`.

## Queue

1. The epics under the open issue titled `Roadmap`, in order: each epic's sub-issues in order.
2. Any other `ready` issue, oldest first.

Labels: `ready` is the skill's `agent:ready`; `blocked` stands for its `blocked: *`; `owner-machine` work runs only on the owner's computer, so wakes skip it.
Review nits stay on the PR's review record, unfiled.

## Environment holds

`needs-gcp`: the item calls GCP and `uv run python platform/gcp_project.py` prints `elsewhere`, or the Digest says `Mode: offline`.
A wake where it prints `own` and the mode is `full` gives such an item back to `ready` when the hold's only reason was the environment.

## Gates

`cloud`: `make check`; where `platform/gcp_project.py` prints `own`, also `make landed`; where Docker runs (start `dockerd` if needed), also `make stack-test`, then `make stack-down`.

## Never

- Call GCP outside this lab's own environment (`AGENTS.md`, own project only); label the item `needs-gcp` instead.
- Commit a download, a sample whose licence is unconfirmed, or a person's name.
- Call a paid model; wait for the free quota or report the gap.
- Edit a guardrail in `AGENTS.md`; post a conflict packet on the issue.
