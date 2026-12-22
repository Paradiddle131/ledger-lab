# ledger-lab

A finance data platform on real public books. Read [`README.md`](README.md) and [`ARCHITECTURE.md`](ARCHITECTURE.md) before any change.

Ways of working: [ways](https://github.com/<owner>/<collection>/tree/main/ways) (on cloud, the loadout clone's `ways/`); this file wins where more specific.

## Guardrails
The owner decides these; when evidence conflicts with one, post a conflict packet and work on the rest ([ways/guardrails.md](https://github.com/<owner>/<collection>/blob/main/ways/guardrails.md)).
- **$0.00:** every GCP step uses free-tier services only, in the regions their free tier names, with the cost read before and after; never raise a quota, cap or budget (BigQuery's daily query cap and the visibility check's 1 GB query cap are the owner's: never change them); any cost above zero goes first in the handoff and stops GCP work, unless under what the owner accepted for that month (`ACCEPTED` in `platform/cost_check.py`).
- **Own project only:** a GCP call (`gcloud`, `bq`, `gsutil`, a client library, `*.googleapis.com`) is made only in this lab's own environment, which the owner configures to set `LEDGER_LAB_GCP_PROJECT` and no `GCP_PROJECT`, on the project the owner created and that variable names, with the credential that environment injects; a session changes neither `LEDGER_LAB_GCP_PROJECT` nor `GCP_PROJECT` from what its environment provides (no setting, emptying, unsetting or un-exporting) for a command that calls GCP; in any other session the `GCP_PROJECT` and the injected credential may belong to another lab and no GCP call is made; work that needs GCP there is labelled `needs-gcp`.
- **Free models first:** free models, except Claude Haiku on the owner's credits under the Console's spend limit (fallback or own run) and Liquid d1.3 as eval judge under its price cap.
- **Public from the first commit:** no data, secret, key, project id, account name, email or owner login in any file; configuration comes from the environment; a fresh clone holds no secret, no identifier and no data.
- **Real data by script:** sources are fetched by a script that verifies a recorded checksum; downloads stay outside git (`.gitignore`).
- **Individuals hashed:** a vendor or payee who is a person is replaced by a keyed hash (key from the environment) before anything is written, landing included.
- **Licences first:** a source's licence is confirmed, with its link on the source's issue, before any sample of it is committed.
- **The repo says what it does:** README and docs describe the system and how to run it, never why the owner built it.

## Decisions while the owner is away
- A choice that costs money or changes a guardrail waits: post a decision packet on its issue, label it `needs-owner`, take the next item.
- Any other choice is yours, reversible or not: put the options and your recommendation on its issue, take it, and state the outcome in the PR body.

## Docs
- `ARCHITECTURE.md` is the map: change it only when a component, data flow or design rule changes.
- No history or decision records in files: reasons, dates and measurements go on the issue and PR.
- Point to the file that does or proves something; never restate it.
- A module docstring says what it is for and how to use it; docstrings and comments add only what code cannot show (contract, trap, reason), within `tests/test_code_prose.py`.
- A table, column or metric description keeps only what stops a wrong query, within the same test; evidence goes on the PR.

## Work
- Unattended sessions follow [`docs/agents/autopilot.md`](docs/agents/autopilot.md).
- Merge only by loadout's `review` skill, else leave the PR open.
- Roadmap, progress and research live on the tracker as epics and sub-issues.
- A new top-level folder ships real content and its `ARCHITECTURE.md` row together.
- The catalogues are data: change `access/*.yaml` or `controls/catalogue.yaml` with its schema and tests; mark a control implemented in the PR adding its proving test.

## Commands
- `uv sync`, then `make check`: every fast gate, each also its own target.
