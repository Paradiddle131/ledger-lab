# Architecture

ledger-lab turns real public spending records into governed data products, and puts an AI data agent in front of them that answers only what the asker may see.
Decisions live on the tracker and in pull requests.

## Data flow

```
publishers ──fetch + verify──> landing ──load──> warehouse ──dbt──> data products ──> metrics ──> agent
 (public files)   ingest/      (files)  ingest/   (landed)  models/   (marts)        semantics/   agent/
                                                                                       ▲
                                                 access/ decides who sees which rows and columns
```

1. **Ingest.** `ingest/fetch.py` downloads each `ingest/sources.yaml` source, checks its pinned SHA-256, runs its step (reshape, hash people's names) and lands a file.
2. **Load.** `ingest/load.py` loads the landing bucket's files into BigQuery's `landed` dataset.
3. **Model.** A dbt project in `models/` builds staging, intermediate, reference and mart layers. Marts are the data products: `payments`, `ledger`, `group_totals` and `budget_against_outturn`.
4. **Govern.** `semantics/` defines the finance metrics (MetricFlow), a glossary and verified queries. `access/` compiles who may read what.
5. **Answer.** `agent/` takes a question from a persona, runs governed metric queries as that persona, and cites every figure it answers with.

Loads and `dbt-ol` builds send OpenLineage events where `OPENLINEAGE_*` points (`ingest/lineage.py`); the GCP catalog's automatic lineage and quality scans are not free.

## Sources

Three public bodies give three currencies and fiscal calendars to consolidate:

| Entity | Data | Currency |
|---|---|---|
| City of Chicago | contracts and payments | USD |
| UK Department for Transport | monthly spending over £25,000 | GBP |
| Dutch central government | budget against outturn | EUR |

Reference data: ECB euro rates, GLEIF register (to tell organisations from people), and SEC financial statements.

## Components

| Folder | What it holds | Runs on |
|---|---|---|
| `ingest/` | fetch kit, per-source steps, person hashing, bucket landing and BigQuery loads | the session; Cloud Storage |
| `models/` | dbt models, seeds, tests, data contracts (`models/contracts/`) | DuckDB locally, BigQuery in the lab project |
| `semantics/` | MetricFlow metrics, glossary and verified queries, metric version gate | over the dbt build; the catalog glossary |
| `access/` | personas, grants, purposes, aggregates, policy tags, visibility matrix, access review | DuckDB per-persona files; BigQuery policies |
| `agent/` | the data agent, its audit log, sessions, tool policy, evals | the session; BigQuery; a free hosted model |
| `workflow/` | the approval workflow: an agent proposes, a named person decides, only a signed approval posts (LangGraph interrupt; ADK's confirmation names no approver) | session and audit log; PostgreSQL and the ERP (Odoo) in the stack; a free model drafts accruals |
| `operations/` | release manifest and eval gate, drills, backup and restore, evidence pack, drift rows | data and a check; the stack |
| `controls/` | the controls catalogue, each control tied to the tests that prove it | data only |
| `platform/` | GCP definitions (OpenTofu), container stack with its Airflow DAGs (`platform/dags/`), cost and project checks | GCP free tier; Docker |
| `tests/` | pytest suites | the session |

## Two engines, one model

Every model runs on DuckDB in-process, so the platform builds with nothing to start.
The same dbt project targets BigQuery when the session is the lab's own GCP environment (`models/profiles.yml`).
`make warehouse-parity` compares the two builds and fails on a product dataset table its catalogue omits.

## Access

Personas (`access/personas.yaml`) are the people and agents who use the data: entity accountants, a group controller, an auditor, an approver and others.
Grants give each persona products, entities and purposes; policy tags guard personal columns, which masked readers read from a masked copy; aggregate grants allow only groups above a minimum size.
On DuckDB, `access/compile.py` builds a database file per persona that holds only what it may read, and tests act as each persona against it.
On BigQuery the same catalogues generate service accounts, row access policies, policy tags and views, declared in `platform/gcp/`.
`access/visibility.yaml` states what each persona must and must not see; tests check both engines against it.

## The agent

`agent/ask.py` is the one entry point. For each turn it:

- loads the persona and its session (PostgreSQL, 30-day retention);
- asks the model for a plan, then runs each metric query only if the Cedar tool policy (`agent/policy/`) allows it, as the persona;
- renders figures from query results itself, so the model's text holds no digits;
- withholds an answer that carries a link, an address, or words only untrusted input introduced;
- writes a hash-chained audit record before answering.

The model is scripted for tests, or a fallback chain of free hosted models ending in Claude (`agent/claude.py`), or Claude alone; `agent/model.py` refuses anything else, and each eval verdict names the model that gave it.
A native mode asks BigQuery's own data agent as the persona.
Evals in `agent/evals/` play a golden set and adversarial cases through `agent/ask.py`; each run is kept, anchored where the agent can only create (`agent/anchor.py`), and copied to BigQuery `audit_log` (`agent/audit_load.py`).

## Rules that shape the design

- **Zero cost.** Free-tier GCP services and regions, free models first, Claude Haiku on credits as their fallback or its own run beside them. `platform/cost_check.py` reads the cost around every GCP step and fails on any; budget, quotas and kill switch are in `platform/gcp/`.
- **The lab's own project only.** `platform/gcp_project.py` alone names the GCP project, from `LEDGER_LAB_GCP_PROJECT`. A session that also carries `GCP_PROJECT` is someone else's: nothing calls GCP there.
- **Public repository.** No data, secret or identifier is committed; configuration comes from the environment. `make scan` and `make fresh-clone` check it.
- **People are hashed.** A payee who may be a person is replaced by a keyed hash before anything is written.
- **Verified, licensed sources.** A source lands only if its checksum matches the pin, and each source names its licence.

## Testing

`make check` runs lint, types, the test suite and the repository checks, all offline.
GCP tests run only through their `make` targets in the lab's own environment.
`REVIEW.md` lists the sensitive areas, which keep every test.
