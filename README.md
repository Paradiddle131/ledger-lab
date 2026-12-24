# ledger-lab

An AI agent that answers questions about public money, on the real books of Chicago, the UK and the Netherlands.
It is a lab: don't use it for decisions on real payments or people.

<img width="1200" alt="A money question and a car repair, step by step" src="docs/overview.svg">

## Where a figure comes from

With the full data loaded, ask how much of the money in Chicago's payment records sits on repeated lines, and the agent says 6.75%.
Behind that:

```
chicago-payments                     the city's file, known by its SHA-256
└─ payments                          474,939 lines, 14,831 of them repeats
   └─ duplicate-payment-amount-rate  a query checked in advance, run as the asker
      └─ 0.06753366261250895         the cell the model pointed at
         └─ 6.75%                    what code printed
```

The model's only part was choosing the query and pointing at the cell. A reply with digits it typed itself is withheld.

Each answer is logged with its queries and source files.
Once a corrected file is loaded and the models are rebuilt, one command runs those queries again and lists the answers that change.

How the parts fit: [`ARCHITECTURE.md`](ARCHITECTURE.md).

<img width="1600" alt="ledger-lab architecture" src="docs/architecture.svg">

## Quick start

Needs Linux, [uv](https://docs.astral.sh/uv/), GNU make and git. `make check` also needs the shared agent rules collection cloned beside this one, or `LOADOUT=<path>`.

```bash
uv sync
make check
```

Build the samples, then ask as the auditor:

```bash
uv run dbt build --project-dir models --profiles-dir models --vars '{source_rows: sample}'
uv run python -m agent.ask auditor "What share of the City of Chicago's fixed contract awards has been paid?"
```

The default model lists the questions it knows.

<details>
<summary>Repair desk, commands and configuration</summary>

### Repair desk

An agent plans repairs for an invented car fleet; the ERP (Odoo) books only what a person signs. Needs Docker and a Claude key.

```bash
make desk         # starts Odoo, builds the samples, makes a signing key
export LEDGER_LAB_AGENT_MODEL=claude-haiku-5-5 LEDGER_LAB_ANTHROPIC_KEY=<key>
desk() { user=fleet-manager; case $1 in sign|resume) user=fleet-approver;; esac
  uv run --env-file platform/stack/.env.$user python -m workflow.repair logs/desk logs/desk/ledger_lab.duckdb "$@"; }
desk ask "The heating controls on Omar's Transit do nothing, and the windscreen won't clear."
desk sign <run> logs/desk/key.pem
```

### Common commands

| Command | What it does |
|---|---|
| `uv run python -m ingest.fetch <source>` | land a source of `ingest/sources.yaml`; `nhtsa-*` change daily: use samples |
| `make evals` | run the evals; `make eval-report RUN=<id>` shows one |
| `make stack-up [PROFILE="erp orchestrator"]`, `make stack-down` | the Docker stack |
| `uv run python -m operations.recall <source> <audit log>` | recorded answers a corrected file changes |
| `uv run python -m operations.trail <audit log> <session> <page>` | one conversation, source file to booking; samples show no file |

### Configuration

Environment variables; `make check` needs none:

| Variable | Used for |
|---|---|
| `LEDGER_LAB_GCP_PROJECT` | the lab's GCP project |
| `LEDGER_LAB_BQ_LOCATION` | a free-tier US region |
| `LEDGER_LAB_LANDING` | landing folder (default `landing/`) or `gs://…` |
| `LEDGER_LAB_HASH_KEY` | key hashing people's names and approval runs |
| `LEDGER_LAB_DUCKDB_PATH` | local DuckDB file (default `models/target/ledger_lab.duckdb`) |
| `LEDGER_LAB_AGENT_MODEL` | `scripted` (default), or a comma-separated chain of `:free` or `claude-` ids |
| `OPENROUTER_API_KEY` | OpenRouter key (models, judge) |
| `LEDGER_LAB_ANTHROPIC_KEY` | Claude key; Claude Code reads `ANTHROPIC_API_KEY` |
| `LEDGER_LAB_BILLING_EXPORT` | `make cost-check`'s billing export view |
| `LEDGER_LAB_AGENT_ACCOUNT` | the agent's service account, for `bigquery-*` |

Targets that call GCP run only where `LEDGER_LAB_GCP_PROJECT` is set and `GCP_PROJECT` is not.

</details>

## Contributing

Run `make check` before you push; agents follow [`AGENTS.md`](AGENTS.md).

## Licence

Code: [MIT](LICENSE).
Data: licences in `ingest/sources.yaml`.
The City of Chicago's terms ask for this notice:

> This site provides applications using data that has been modified for use from its original source, www.cityofchicago.org, the official website of the City of Chicago.
> The City of Chicago makes no claims as to the content, accuracy, timeliness, or completeness of any of the data provided at this site.
> The data provided at this site is subject to change at any time.
> It is understood that the data provided at this site is being used at one's own risk.
