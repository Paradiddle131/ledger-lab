# ledger-lab

A finance data platform on real public books; [`README.md`](README.md) says what it is, [`ARCHITECTURE.md`](ARCHITECTURE.md) holds the design and each choice's reason: read both before changing anything.

Ways of working: [ways](https://github.com/<owner>/<collection>/tree/main/ways) (on cloud, the `ways/` folder of the clone `~/.claude/CLAUDE.md` names); this file wins where it is more specific.

## Guardrails
The owner decides these; when evidence conflicts with one, post a conflict packet and keep working on the rest ([ways/guardrails.md](https://github.com/<owner>/<collection>/blob/main/ways/guardrails.md)). Everything else is a default: a choice in the architecture document.
- **$0.00:** every GCP step uses free-tier services only, in the regions their free tier names, with the cost read before and after; never raise a quota, cap or budget; any cost above zero stops GCP work and goes first in the handoff. Enforced in part: `make test` and `make bigquery-native` read the cost before and after through `platform/cost_check.py` (`make cost-check`; `tests/platform/test_cost_read_around_tests.py`), the spend fences `platform/gcp` declares are read by `platform/fences.py` (`tests/platform/test_fences.py`), and `agent/native.py` stops the native agent past its free window (`tests/agent/test_native_mode.py`); the cost read around any other GCP step, stopping on a cost and reporting it first, and the free-tier and region choice are text only.
- **Own project only:** a GCP call (`gcloud`, `bq`, `gsutil`, a client library, `*.googleapis.com`) is made only in this lab's own environment, which the owner configures to set `LEDGER_LAB_GCP_PROJECT` and no `GCP_PROJECT`, on the project the owner created and that variable names, with the credential that environment injects; a session changes neither `LEDGER_LAB_GCP_PROJECT` nor `GCP_PROJECT` from what its environment provides (no setting, emptying, unsetting or un-exporting) for a command that calls GCP; in any other session the `GCP_PROJECT` and the injected credential may belong to another lab and no GCP call is made; work that needs GCP there is labelled `needs-gcp`. Enforced in part: the code that asks `platform/gcp_project.py` (`make test`, `platform/cost_check.py`, `ingest/load.py`, `ingest/bucket.py`, `models/contracts/warehouse.py`) refuses outside the own environment (`tests/platform/test_gcp_project.py`), and `tests/platform/test_own_project_lines.py` holds this line's pinned phrases and the wake profile's conditions to it; a session's own `gcloud`, `bq`, `gsutil` or HTTP call, the other modules that call GCP, not changing the variables and the `needs-gcp` label are text only.
- **Free models only:** every model call uses a free model or free allowance; a spent free quota means wait or report the gap, never a paid model. Enforced by `agent/model.py`'s `model_from_config`, which accepts only the scripted model, and `agent/native.py`'s free window; waiting on a spent quota is text only.
- **Public from the first commit:** no data, secret, key, project id, account name, email or owner login in any file; configuration comes from the environment; a fresh clone holds no secret, no identifier and no data. Enforced by `make portable`, `make ids`, `make scan` (`tests/test_secrets.py`) and `make fresh-clone` (`platform/fresh_clone.py`, `tests/test_fresh_clone.py`); an account name other than an email or the owner's login is text only.
- **Real data by script:** sources are fetched by a script that verifies a recorded checksum; downloads stay outside git (`.gitignore`). Enforced by `ingest/fetch.py`, which refuses a download whose SHA-256 differs from `ingest/sources.yaml` (`tests/ingest/test_fetch.py`), and `platform/fresh_clone.py`, which refuses a data file in the tree.
- **Individuals hashed:** a vendor or payee who is a person is replaced by a keyed hash (key from the environment) before anything is written, landing included. Enforced by `ingest/individuals.py` (`tests/ingest/test_individuals.py`, and the landing tests under `tests/ingest/` for each source that names people).
- **Licences first:** a source's licence is confirmed, with its link on the source's issue, before any sample of it is committed. Enforced in part by `ingest/sources.schema.json`, which requires a licence link for every source; the link on the issue and the order are text only.
- **The repo says what it does:** README and docs describe the system and how to run it, never why the owner built it. (text only)

## Decisions while the owner is away
- A reversible choice is yours: put the options and your recommendation on its issue, take it, and land the outcome as an `ARCHITECTURE.md` line in the same PR.
- A choice that costs money or changes a guardrail waits: post a decision packet on its issue, label it `needs-owner`, take the next item.
- A choice that is costly to undo is yours like a reversible one: put the options and your recommendation on its issue, take it, and land the outcome as an `ARCHITECTURE.md` line in the same PR, through review.

## Work
- Unattended sessions pick, claim and land work by [`docs/agents/autopilot.md`](docs/agents/autopilot.md).
- Roadmap, progress, research and decisions live on the tracker as epics and sub-issues, never as files; `make ids` refuses a process id or a record file.
- A new top-level folder holds something real, and its `ARCHITECTURE.md` row changes in the same PR.
- The catalogues are data: change `access/personas.yaml` or `controls/catalogue.yaml` with its schema and tests; mark a control implemented in the PR that adds its proving test.

## Commands
- `uv sync`: the pinned Python and tools.
- `make check`: every fast gate (`lint`, `typecheck`, `test`, `ids`, `portable`, `scan` for secrets); each is also its own target.
