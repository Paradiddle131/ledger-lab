# ledger-lab

A finance data platform built on real public books.
It lands public spending records from three governments, models them into governed data products and metrics, gives each persona only the access a test can prove, and puts an AI data agent in front of them that cites every figure it gives.

Read [`ARCHITECTURE.md`](ARCHITECTURE.md) for how the parts fit together.

## Quick start

You need Linux with [uv](https://docs.astral.sh/uv/), GNU make and git. Three checks (`make ids`, `make portable`, `make words`) also need a clone of the shared agent rules collection; pass it as `LOADOUT=<path>` if the Makefile does not find it.

```bash
uv sync           # pinned Python and tools
make check        # lint, types, tests, repository checks: all offline
```

Everything builds and tests locally on DuckDB. Nothing needs a cloud account until you work on the GCP parts.

Build the models from the committed sample rows, then play the agent's evals with its scripted model:

```bash
uv run dbt build --project-dir models --profiles-dir models --vars '{source_rows: sample}'
make evals
```

The agent has no command line of its own yet; `agent/ask.py`'s `ask()` is its entry point.

## Common commands

| Command | What it does |
|---|---|
| `make test` | the test suite, in parallel |
| `make lint`, `make typecheck` | ruff and pyright |
| `make contract` | fails on a data contract change that breaks a consumer (needs `origin/main` fetched) |
| `make metric-versions` | fails on a metric definition change without a new version |
| `make scan`, `make fresh-clone` | prove no secret, identifier or data is committed |
| `uv run python -m ingest.fetch <source>` | download, verify and land one source from `ingest/sources.yaml` |
| `make evals` | play the agent's golden set and adversarial cases; `make eval-report RUN=<id>` shows a run |
| `make stack-up [PROFILE=erp]`, `make stack-down` | start or stop the container stack (Docker), with the ERP set up |
| `uv run python -m workflow.erp.post --entity chicago --year <y>` | post a built year of Chicago's payments to the ERP as paid vendor bills; reruns create nothing |
| `uv run python -m ingest.erp.extract --year <y>` | land a year's ERP bill and payment lines for the `ledger` mart |
| `make cost-check` | print this month's GCP cost and spend fences |

Targets named `bigquery-*`, `ingest-live`, `warehouse-parity` and `fences-live` call GCP and run only in the lab's own environment (below).

## Configuration

All configuration comes from environment variables; none are needed for `make check`. The main ones:

| Variable | Used for |
|---|---|
| `LEDGER_LAB_GCP_PROJECT` | the lab's GCP project; unset means no GCP calls |
| `LEDGER_LAB_BQ_LOCATION` | BigQuery location, one of the free-tier US regions |
| `LEDGER_LAB_LANDING` | where fetched files land: a folder (default `landing/`) or `gs://…` |
| `LEDGER_LAB_HASH_KEY` | key for hashing people's names during ingest |
| `LEDGER_LAB_DUCKDB_PATH` | local DuckDB file (default `models/target/ledger_lab.duckdb`) |
| `LEDGER_LAB_AGENT_MODEL` | the agent's model: `scripted` (default) or a free hosted model id ending `:free` |
| `OPENROUTER_API_KEY` | key for the hosted model |
| `LEDGER_LAB_EVAL_RUNS` | where eval runs are kept (default `eval-runs/`) |
| `LEDGER_LAB_BILLING_EXPORT` | the billing export view `make cost-check` reads |
| `LEDGER_LAB_AGENT_ACCOUNT` | the agent's service account, for the live `bigquery-*` targets |
| `OPENLINEAGE_URL`, or `OPENLINEAGE__TRANSPORT__TYPE=file`, `…__LOG_FILE_PATH` (in a `logs/` you create) and `…__APPEND=true` | where loads and `dbt-ol build` send lineage, naming the project; unset, loads send none |

A session is the lab's own GCP environment when `LEDGER_LAB_GCP_PROJECT` is set and `GCP_PROJECT` is not; `uv run python platform/gcp_project.py` prints `own` or `elsewhere`.

## Layout

```
ingest/     fetch, verify, hash and land sources; load them into BigQuery
models/     dbt project: staging, intermediate, marts, reconciliations, contracts
semantics/  metrics, glossary, verified queries
access/     personas, grants, policies, visibility
agent/      the data agent and its evals
controls/   the controls catalogue
platform/   GCP definitions, container stack, cost and project checks
tests/      pytest suites
```

## Contributing

Work is tracked as issues on GitHub; open one before a large change.
Run `make check` before you push.
Agents working here follow [`AGENTS.md`](AGENTS.md).

## Licence

Code: [MIT](LICENSE).
Data keeps its publishers' licences; each source in `ingest/sources.yaml` names its licence.
