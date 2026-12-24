# ledger-lab

A finance data platform on real public books.
It lands three governments' spending records and US vehicle recalls, models them into governed data products and metrics, gives each persona only the access a test can prove, and puts an AI data agent in front that cites every figure.

<img width="1600" alt="ledger-lab architecture" src="docs/architecture.svg">

[`ARCHITECTURE.md`](ARCHITECTURE.md) shows how it fits together.

## What it is for

A lab for finance data agents on public books, not for decisions on real payments or people.
The agent answers only from governed queries run as the asking persona and changes no data; a proposed ledger change posts only on a named person's signed approval.
A payee who may be a person is replaced by a keyed hash before anything is written.

## Quick start

Needs Linux, [uv](https://docs.astral.sh/uv/), GNU make and git. `make check` also needs the shared agent rules collection beside this clone, or `LOADOUT=<path>`.

```bash
uv sync
make check
```

Build from the samples, then ask as the auditor:

```bash
uv run dbt build --project-dir models --profiles-dir models --vars '{source_rows: sample}'
uv run python -m agent.ask auditor "What share of the City of Chicago's fixed contract awards has been paid?"
```

The scripted default model lists the questions it knows.

## Repair desk

A second agent plans repairs for an invented car fleet; the ERP (Odoo) books only what a person signs. Needs Docker and a Claude key.

```bash
make desk         # starts Odoo, builds the samples, makes a signing key
export LEDGER_LAB_AGENT_MODEL=claude-haiku-5-5 LEDGER_LAB_ANTHROPIC_KEY=<key>
desk() { uv run --env-file platform/stack/.env.generated python -m workflow.repair logs/desk logs/desk/ledger_lab.duckdb "$@"; }
desk ask "The heating controls on Omar's Transit do nothing, and the windscreen won't clear."
desk sign <run> logs/desk/key.pem
```

## Common commands

| Command | What it does |
|---|---|
| `make contract`, `make metric-versions` | fail on a breaking contract or unversioned metric change |
| `make scan`, `make fresh-clone` | prove no secret, identifier or data is committed |
| `uv run python -m ingest.fetch <source>` | fetch, verify and land a source of `ingest/sources.yaml`; `nhtsa-*` files change daily: use samples |
| `uv run python -m ingest.chicago.options` | read how long Chicago's contracts may be extended (paid) |
| `make evals` | play the eval suites on a real model; `make eval-report RUN=<id>` shows a run |
| `make stack-up [PROFILE="erp orchestrator"]`, `make stack-down` | start, stop the stack |
| `uv run --env-file platform/stack/.env.generated python -m workflow.erp.post --entity chicago --year <y>` | post a built year's Chicago payments to the ERP |
| `uv run --env-file platform/stack/.env.generated python -m ingest.erp.extract --year <y>` | land a year's ERP lines for the `ledger` mart |
| `uv run python -m operations.recall <source> <audit log>` | recorded answers a corrected file changes |
| `uv run python -m operations.trail <audit log> <session> <page>` | a conversation drawn from source to booking |
| `make cost-check` | this month's GCP cost |

Targets that call GCP (`bigquery-*`, `*-live`, `warehouse-parity`, `catalog-publish`) run only in the lab's own environment (below).

## Configuration

`make check` needs none of these environment variables:

| Variable | Used for |
|---|---|
| `LEDGER_LAB_GCP_PROJECT` | the lab's GCP project; unset means no GCP calls |
| `LEDGER_LAB_BQ_LOCATION` | a free-tier US region |
| `LEDGER_LAB_LANDING` | where fetched files land: a folder (default `landing/`) or `gs://…` |
| `LEDGER_LAB_HASH_KEY` | key hashing people's names and approval runs |
| `LEDGER_LAB_DUCKDB_PATH` | local DuckDB file (default `models/target/ledger_lab.duckdb`) |
| `LEDGER_LAB_AGENT_MODEL` | `scripted` (default), or a comma-separated chain of ids ending `:free` or starting `claude-` |
| `OPENROUTER_API_KEY` | OpenRouter key (models, judge) |
| `LEDGER_LAB_ANTHROPIC_KEY` | key for Claude; not `ANTHROPIC_API_KEY`, which Claude Code reads |
| `LEDGER_LAB_BILLING_EXPORT` | the billing export view `make cost-check` reads |
| `LEDGER_LAB_AGENT_ACCOUNT` | the agent's service account, for `bigquery-*` |
| `OPENLINEAGE_URL` or `OPENLINEAGE__TRANSPORT__*` | where loads and `dbt-ol build` send lineage; unset, none |

A session is the lab's own GCP environment when `LEDGER_LAB_GCP_PROJECT` is set and `GCP_PROJECT` is not.

## Contributing

Run `make check` before you push.
Agents follow [`AGENTS.md`](AGENTS.md).

## Licence

Code: [MIT](LICENSE).
Data: licences in `ingest/sources.yaml`.
