# ledger-lab

A finance data platform built on real public books.
It lands public spending records from three governments, models them into governed data products and metrics, gives each persona only the access a test can prove, and puts an AI data agent in front of them that cites every figure it gives.

<img width="1600" alt="ledger-lab architecture" src="docs/architecture.svg">

Read [`ARCHITECTURE.md`](ARCHITECTURE.md) for how the parts fit together.

## What it is for, and what it is not

A lab for testing finance data agents on public books, not for decisions on real payments or people.
The agent answers only from governed queries run as the asking persona and changes no data; a proposed ledger change posts only on a named person's signed approval.
A payee who may be a person is replaced by a keyed hash before anything is written.

## Quick start

You need Linux with [uv](https://docs.astral.sh/uv/), GNU make and git. Three checks (`make ids`, `make portable`, `make words`) also need a clone of the shared agent rules collection; pass it as `LOADOUT=<path>` if the Makefile does not find it.

```bash
uv sync           # pinned Python and tools
make check        # all fast gates
```

Everything builds and tests locally on DuckDB.

Build the models from the committed sample rows, then play the agent's evals with its scripted model:

```bash
uv run dbt build --project-dir models --profiles-dir models --vars '{source_rows: sample}'
make evals
```

The agent's entry point is `ask()` in `agent/ask.py`.

## Common commands

| Command | What it does |
|---|---|
| `make test` | the test suite, in parallel |
| `make lint`, `make typecheck` | ruff and pyright |
| `make contract` | fails on a data contract change that breaks a consumer (needs `origin/main` fetched) |
| `make metric-versions` | fails on a metric definition change without a new version |
| `make scan`, `make fresh-clone` | prove no secret, identifier or data is committed |
| `uv run python -m ingest.fetch <source>` | download, verify and land a source from `ingest/sources.yaml`; after publisher edits, re-pin its SHA-256, `ingest/quality/` counts and `make landed` pins |
| `make evals` | play the golden set and adversarial cases; `make eval-report RUN=<id>` shows a run, `python -m operations.drift <id>` its trend row |
| `make stack-up [PROFILE="erp orchestrator"]`, `make stack-down` | start or stop the Docker stack, with the ERP or Airflow |
| `uv run python -m workflow.erp.post --entity chicago --year <y>` | post a built year's Chicago payments to the ERP as paid bills |
| `uv run python -m ingest.erp.extract --year <y>` | land a year's ERP lines for the `ledger` mart |
| `make cost-check` | print this month's GCP cost and spend fences |

Targets named `bigquery-*`, `ingest-live`, `warehouse-parity`, `fences-live`, `heads-live` and `catalog-publish` call GCP and run only in the lab's own environment (below).
`catalog-publish` also needs Node 22.12 or later for Google's `kcmd`.

## Configuration

All configuration comes from environment variables; none are needed for `make check`. The main ones:

| Variable | Used for |
|---|---|
| `LEDGER_LAB_GCP_PROJECT` | the lab's GCP project; unset means no GCP calls |
| `LEDGER_LAB_BQ_LOCATION` | BigQuery location, one of the free-tier US regions |
| `LEDGER_LAB_LANDING` | where fetched files land: a folder (default `landing/`) or `gs://…` |
| `LEDGER_LAB_HASH_KEY` | key for hashing people's names during ingest |
| `LEDGER_LAB_DUCKDB_PATH` | local DuckDB file (default `models/target/ledger_lab.duckdb`) |
| `LEDGER_LAB_AGENT_MODEL` | `scripted` (default), or a comma-separated fallback chain of ids ending `:free` or starting `claude-` |
| `OPENROUTER_API_KEY` | OpenRouter key (models, judge) |
| `LEDGER_LAB_ANTHROPIC_KEY` | key for Claude; not `ANTHROPIC_API_KEY`, which Claude Code reads |
| `LEDGER_LAB_BILLING_EXPORT` | the billing export view `make cost-check` reads |
| `LEDGER_LAB_AGENT_ACCOUNT` | the agent's service account, for the live `bigquery-*` targets |
| `OPENLINEAGE_URL` or `OPENLINEAGE__TRANSPORT__*` (a file under a `logs/` you create) | where loads and `dbt-ol build` send lineage; unset, none |

A session is the lab's own GCP environment when `LEDGER_LAB_GCP_PROJECT` is set and `GCP_PROJECT` is not; `uv run python platform/gcp_project.py` prints `own` or `elsewhere`.

## Contributing

Run `make check` before you push.
Agents working here follow [`AGENTS.md`](AGENTS.md).

## Licence

Code: [MIT](LICENSE).
Data keeps its publishers' licences; each source in `ingest/sources.yaml` names its licence.
