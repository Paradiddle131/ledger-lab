# Architecture

ledger-lab turns real public spending records into governed data products, and puts an AI data agent in front of them that answers only what the asker may see.

## Data flow

```
publishers ──fetch + verify──> landing ──load──> warehouse ──dbt──> data products ──> metrics ──> agent
 (public files)   ingest/      (files)  ingest/   (landed)  models/   (marts)        semantics/   agent/
                                                                                       ▲
                                                 access/ decides who sees which rows and columns
```

1. **Ingest.** `ingest/fetch.py` downloads each `ingest/sources.yaml` source, checks its pinned SHA-256, runs its step (reshape, hash people's names, remove personal data from free text) and lands a file.
2. **Load.** `ingest/load.py` loads the landing bucket's files into BigQuery's `landed` dataset.
3. **Model.** dbt in `models/` builds staging, intermediate, reference and mart layers. Marts are data products: `payments`, `payroll`, `ledger`, `group_totals`, `budget_against_outturn`, `vehicle_safety`.
4. **Govern.** `semantics/` defines finance metrics (MetricFlow), glossary and verified queries. `access/` compiles who may read what.
5. **Answer.** `agent/` takes a persona's question, runs governed metric queries as that persona, and cites every figure it answers with.

Loads and `dbt-ol` builds send OpenLineage events where `OPENLINEAGE_*` points (`ingest/lineage.py`).

## Sources

Three public bodies, three currencies and fiscal calendars:

| Entity | Data | Currency |
|---|---|---|
| City of Chicago | contracts, payments, payroll, appropriations | USD |
| UK Department for Transport | monthly spending over £25,000 | GBP |
| Dutch central government | budget against outturn | EUR |

Reference data: ECB euro rates, the GLEIF register (organisations versus people), SEC financial statements.
Vehicle safety, outside the entities: complaints and recalls from the US road safety agency (NHTSA).

## Components

| Folder | What it holds | Runs on |
|---|---|---|
| `ingest/` | fetch kit, per-source steps, person hashing, bucket landing and BigQuery loads | the session; Cloud Storage |
| `models/` | dbt models, seeds, tests, data contracts (`models/contracts/`) | DuckDB locally, BigQuery in the lab project |
| `semantics/` | metrics (MetricFlow, Ossie), glossary, verified queries (OKF), version gate, actions (Ossie draft) | over the dbt build; the catalog |
| `access/` | personas, grants, purposes, aggregates, policy tags, visibility matrix, access review | DuckDB per-persona files; BigQuery policies |
| `agent/` | the data agent, its audit log, sessions, tool policy, evals | the session; BigQuery; a free hosted model |
| `workflow/` | the approval workflow: an agent proposes, a named person decides, only a signed approval posts (LangGraph interrupt; ADK's confirmation names no approver); the repair desk | session and audit log; PostgreSQL and the ERP (Odoo) in the stack; a free model drafts accruals, Claude repair plans |
| `operations/` | release manifest and eval gate, drills, backup and restore, evidence pack, drift rows, stack digest | data and a check; the stack |
| `controls/` | the controls catalogue, each control tied to the tests that prove it | data only |
| `platform/` | GCP definitions (OpenTofu), container stack with its Airflow DAGs (`platform/dags/`), cost and project checks | GCP free tier; Docker |
| `tests/` | pytest suites | the session |

## Two engines, one model

Every model runs on DuckDB in-process.
The same dbt project targets BigQuery in the lab's own environment (`models/profiles.yml`).
`make warehouse-parity` compares the two builds.

## Access

Personas (`access/personas.yaml`) are the people and agents who use the data, from entity accountants to an auditor.
Grants give each persona products, entities and purposes; policy tags guard personal columns, which masked readers read from a masked copy; aggregate grants allow groups above a minimum size, one headcount per pay-period series.
On DuckDB, `access/compile.py` builds a database file per persona holding only what it may read.
On BigQuery the same catalogues generate service accounts, row access policies, policy tags and views, declared in `platform/gcp/`.
`access/visibility.yaml` states what each persona must and must not see; tests check both engines against it.

## The agent

`agent/ask.py` is its entry point. Each turn it:

- loads the persona and its session (PostgreSQL, 30 days);
- asks the model for a plan, then runs each metric query only if the Cedar tool policy (`agent/policy/`) allows it, as the persona;
- renders figures from query results, so model text holds no digits;
- withholds an answer holding a link, address or words only untrusted input brought, after one retry;
- writes a hash-chained audit record first.

The model is scripted for tests, a chain of free hosted models ending in Claude (`agent/claude.py`), or Claude alone; `agent/model.py` refuses others.
Native mode asks BigQuery's data agent.
Evals in `agent/evals/` are one Inspect AI task (`agent/evals/task.py`) of golden, held-out (own query hidden) and adversarial cases, each turn an ATIF trajectory (`agent/evals/trajectory.py`); runs are kept, anchored where the agent only creates (`agent/anchor.py`), and copied to `audit_log` (`agent/audit_load.py`).

The repair desk (`workflow/desk.py`, on ADK) turns a request about the company's cars into one plan to sign, with its own read-only queries as the asker and a question back when unclear. A second agent (`workflow/checker.py`) objects or not; it cannot change the plan. `workflow/desk_jobs.py` and `workflow/checker_cases.py` score them.

## Rules that shape the design

- **Zero cost.** Free-tier GCP services and regions, free models first, Claude Haiku on credits as fallback or own run, d1.3 judging evals. `platform/cost_check.py` reads the cost around every GCP step; budget, quotas and kill switch are in `platform/gcp/`.
- **The lab's own project only.** `platform/gcp_project.py` alone names the GCP project, from `LEDGER_LAB_GCP_PROJECT`. A session that also carries `GCP_PROJECT` is someone else's: nothing calls GCP there.
- **Public repository.** No data, secret or identifier is committed; configuration comes from the environment. `make scan` and `make fresh-clone` check it.
- **People are hashed.** A payee who may be a person is replaced by a keyed hash before anything is written.
- **Verified, licensed sources.** A source lands only if its checksum matches the pin, and each source names its licence.

## Testing

`make check` runs lint, types, tests and repository checks offline; CI (`.github/`) runs it per PR, and signs releases.
GCP tests run only through their `make` targets in the lab's own environment.
`REVIEW.md` lists the sensitive areas.
