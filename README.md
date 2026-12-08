# ledger-lab

A finance data platform built on real public books.
It turns public purchase-to-pay records into certified data products, gives each persona access that a test can prove, puts a governed data agent in front of them, and adds an agent that proposes journal entries while a named human approves.

[`ARCHITECTURE.md`](ARCHITECTURE.md) holds the design and the reason for each choice.

## What runs where

- **GCP free tier, native first:** BigQuery for the warehouse and its row, column and masking rules, Cloud Storage for landed files, Cloud Run for services, and other managed services only where they are free.
- **Containers:** a stand-in for each service that is not free, behind the same seam, so the swap is configuration; the orchestrator and the open-source ERP run here too.
- **Cloud sessions:** everything is developed and checked in Claude Code cloud sessions; nothing needs a local machine.
- **Models:** free models only.

## Data

| Source | Brings |
|---|---|
| City of Chicago contracts and payments | the contract to voucher to payment chain, in US dollars |
| UK Department for Transport spend | a second entity, in pounds, on an April to March year |
| Dutch central government budget and outturn | a third entity, in euros, with several budget moments a year |
| European Central Bank reference rates | currency translation |
| GLEIF legal-entity register | matching vendor names to legal entities |
| Annual filings of listed companies, from the regulator | an independent figure to tie out against: the revenue twenty listed vendors reported in their annual reports, each restated or amended value beside the original |

Every figure is a public record, fetched by a script that checks it against a recorded checksum; no data is committed but a sample whose licence allows it and a test needs (ECB rates of a fortnight of 2024, a day of 2023, January 2025 and March 2026, some rows of the Dutch budget statements, some rows of Chicago's contracts and payments, some rows of the UK Department for Transport's spend, and a few rows of the regulator's filings).
The ledger is derived: an open-source ERP posts the real documents into journal lines, and every derived row says so.
Individuals among vendors are hashed before anything is written.

City of Chicago data comes from the City's data portal under its [Data Terms of Use](https://www.chicago.gov/city/en/narr/foia/data_disclaimer.html):

> This site provides applications using data that has been modified for use from its original source, www.cityofchicago.org, the official website of the City of Chicago. The City of Chicago makes no claims as to the content, accuracy, timeliness, or completeness of any of the data provided at this site. The data provided at this site is subject to change at any time. It is understood that the data provided at this site is being used at one's own risk.

The euro reference rates come from the ECB data API under the ECB's [copyright and disclaimer](https://www.ecb.europa.eu/home/disclaimer/html/index.en.html); Source: European Central Bank.
The ECB publishes them for information purposes only, and a figure translated with them is derived from them.

Legal-entity records come from the GLEIF golden copy under [CC0 1.0](https://creativecommons.org/publicdomain/zero/1.0/) and the [LEI data terms of use](https://www.gleif.org/en/meta/lei-data-terms-of-use).
What lands here is a subset the lab derives from it (three countries, selected fields), not GLEIF's own data, and GLEIF does not endorse this project.
Records that may name a person (sole proprietors, partnerships that are no separate legal person, and records without a real legal-form code whose legal name is not evidence of an organisation) and person-like other names are left out; legal names of records with a real legal-form code land as the register records them, and a record without a real legal-form code never vouches that a name is an organisation.

Annual filings come from the U.S. Securities and Exchange Commission's [Financial Statement Data Sets](https://www.sec.gov/data-research/sec-markets-data/financial-statement-data-sets): information on sec.gov is public and may be copied or further distributed ([privacy and dissemination](https://www.sec.gov/privacy)); Source: U.S. Securities and Exchange Commission (EDGAR).
What lands is the lab's subset of four quarterly files (twenty companies' revenue), not the SEC's own data, and the SEC does not endorse this project.
The fetch sends four requests, one at a time, under a fixed client name, within the SEC's [fair-access rules](https://www.sec.gov/os/accessing-edgar-data).

The UK Department for Transport's spending over £25,000 comes from its monthly files on [GOV.UK](https://www.gov.uk/government/collections/dft-departmental-spending-over-25000): Contains public sector information licensed under the [Open Government Licence v3.0](https://www.nationalarchives.gov.uk/doc/open-government-licence/version/3/).
What lands is the twelve files of one fiscal year in one shape, with every supplier who may be a person hashed and what describes or locates them left out.

To land a source, run its line below; a source that names people (Chicago's contracts and payments, the UK spend) also needs `LEDGER_LAB_HASH_KEY` set (see `ingest/individuals.py`) and the legal-entity register landed first, since a payee the register vouches for as an organisation lands in clear (see `ingest/entities.py`).
With one key, a name hashes the same in every landing; a new key changes every hash, and with it the `payment_key` of each payments-mart row whose payee is hashed, since the key hashes the row as landed.
A set's name lands every source whose name it prefixes (`<set>-<member>`) as one file, through the set's step, once every member has verified.
The landed tests need the key the files were landed with for Chicago, and the network for the UK spend, whose files they download again; the pages test reads each pinned UK month's GOV.UK page, and the filings' company-list test builds the vendor matching over the vendors' landed sources and register:

```bash
uv run python -m ingest.fetch gleif-legal-entities  # lands landing/gleif-legal-entities as Parquet
uv run python -m ingest.fetch chicago             # lands landing/chicago-contracts and landing/chicago-payments together as Parquet
uv run python -m ingest.fetch ecb-rates           # lands landing/ecb-rates as Parquet
uv run python -m ingest.fetch nl-government-budget  # lands landing/nl-government-budget as Parquet
uv run python -m ingest.fetch uk-transport-spend-2025  # lands April 2025 to March 2026 as one Parquet set
uv run python -m ingest.fetch sec-annual-filings  # lands the listed companies' annual-report revenue from four quarters as Parquet
uv run python -m ingest.quality <source>         # checks a landed file against its GX Core suite; a set's name checks each of its files
uv run pytest -m landed                          # runs every quality suite on what is landed and checks it for hashed names left in clear
uv run pytest -m pages                           # fails once GOV.UK lists another file or a change note for a pinned month
```

## Checks

Prerequisites: [uv](https://docs.astral.sh/uv/), GNU make, git, and a clone of the agent rules collection, which holds the process-id and owner checks (`make check LOADOUT=<clone>` when the Makefile does not find it).

```bash
uv sync
make check        # lint, types, tests, process-id and owner checks, secret scan, contract and metric-version gates
make fresh-clone  # clone HEAD and prove it holds no secret, identifier or data
```

`uv run python platform/next_item.py` prints the next tracker item an unattended wake takes and the rule that chose it (`--explain` also prints the candidates it passed over before the pick, with their reasons); it only reads the tracker, through `gh api`.

The contract gate (`make contract`) matches every data contract (`*.odcs.yaml`, today [`models/contracts/payments.odcs.yaml`](models/contracts/payments.odcs.yaml)) with the one on `origin/main` as this clone holds it, by contract id, and fails on a change that breaks a consumer, or when `origin/main` is not fetched (`git fetch origin main`); it runs offline after `uv sync`.
A break the Data Contract CLI grades as an error, or a quality rule gone or changed beyond its wording, passes only under a higher major `version` whose `breakingChanges` custom property lists exactly the breaks the gate reports, each with a reason; under a major version that did not go up the list is not read and every break fails.
While `origin/main` holds a contract, the gate also reads every contract in the tree, new ones included, by normalised table and physical column (each `physicalName`, else its name, unquoted from double quotes and lower-cased, a server's schema prefix taken off) and fails whatever the version on a shape it cannot compare (a name it cannot normalise, two schemas of one contract whose names are equal ignoring case, two schemas over one table in one contract or across the tree, two properties of one schema of one name or over one column, nested properties or items, two quality rules the gate reads under one key anywhere in the contract: one place, `<schema>` or `<schema>.<property>`, and one id, or one place and one position in their lists for rules with no id), on a column `origin/main` classifies `personal` described without that classification, on a property whose schema entry describes a table `origin/main` describes under another contract id or schema name, or a property over a column `origin/main` describes under another property name (a schema entry with no properties over such a table is not refused by this rule), on a personal column gone in a change that adds a column not classified `personal`, on a schema name gone from its contract, on a contract of `origin/main` whose id the tree no longer holds, on a contract file YAML cannot read, without an id or whose id is not text, two files with one id, and a matched contract the CLI cannot read.
Its limits are listed in `models/contracts/gate.py`'s docstring: among them, while `origin/main` holds no contract nothing is compared, contracts on `origin/main` are read leniently, and it reads contracts, not data, so a classification lost across two changes, or a column copied under a new physical name in the models, is for review of the contract with the masking tags.
The metric-version gate (`make metric-versions`) reads `origin/main` from git's objects and the working tree's tracked and new files, copies of each only the dbt project folder and the folders its project file names, parses each with dbt offline on the local target (and the working tree also on BigQuery profiles, offline, for where each node lands), and fails when a metric's definition (its own entry, the metrics it is built from, the measures and semantic models it resolves to, the time spines and the project's `vars`) changed under the same version, a version went down or is missing, a metric has no owner, a metric `origin/main` defines is gone or renamed, or the branch does not contain `origin/main` (merge it first).
It also fails when either tree cannot be read or parsed, or holds what the gate refuses: dbt Jinja where dbt renders it in a semantic definition or in the entry of what a semantic model reads, Jinja in the project file, a path setting outside the tree, a symbolic link or submodule in what dbt reads, dbt packages, a project macro named `generate_alias_name`, `generate_schema_name` or `generate_database_name` or one of those after a `<prefix>__` (such as `default__generate_alias_name` or `duckdb__generate_schema_name`, which dbt's own versions of the three dispatch to) but the one `generate_schema_name` whose text is the gate's own, a `dispatch` entry for the `dbt` macro namespace in the project file, Jinja that reads dbt's own invocation (`context`, `flags`, `invocation_args_dict`, `invocation_id`, `selected_resources`, `should_full_refresh`, `should_store_failures`, as a name or a string's word, read as dbt's own Jinja lexer reads the file and a schema file's decoded YAML) or reaches it another way (`dbt` by a key, `adapter.config`, a dispatch by a computed name, a `__` name), which differs between the gate's parse and a real build, or a node that lands off the BigQuery routing on dbt-bigquery's parse of the working tree (`semantics/versions.py` lists what that refuses).
Outside what it compares: model SQL, command-line `--vars`, and relation names decided by the profile, a model's SQL `config()` or another target (but where the routing holds a node to land on BigQuery), or a macro dbt calls only when it runs models (such as `generate_latest_version_pointer_alias`).
It compares with the `origin/main` last fetched, which it cannot check offline: fetch and merge the default branch before taking a change's gates.
`make sync` also builds the Data Contract CLI's DuckDB engine (the lock's `contract` group) in an environment of its own in uv's cache, once per lock; the contract tests and `make contract-test`, which runs `datacontract test` over a local dbt build, use it offline on DuckDB 1.5 over a copy of the build in that version's storage format, and the tests skip, saying so, when it is not cached.

The dbt models build on DuckDB in the session by default, reading the landed files in place under `LEDGER_LAB_LANDING`; setting `LEDGER_LAB_GCP_PROJECT` (with `uv sync --group bigquery`) in a session that carries no `GCP_PROJECT` moves them to BigQuery.
The BigQuery target needs `LEDGER_LAB_BQ_LOCATION` set to one of the free-tier regions `platform/gcp/variables.tf` allows (`us-west1`, `us-central1`, `us-east1`, in lower case; surrounding whitespace is trimmed); unset, empty or any other value, `US` included, makes dbt refuse the profile when it reads it, before any connection.
Run dbt from the repository's root: the default database path is read relative to the folder dbt starts in.
From the root, a DuckDB build writes its database to `models/target/ledger_lab.duckdb`, in the project's target folder, which dbt makes when it parses the project, so a fresh clone needs no folder made first; `LEDGER_LAB_DUCKDB_PATH` names another file, in a folder that must exist, and a build that moves the target folder (`--target-path`, `DBT_TARGET_PATH`) needs it.
On a fresh clone, a build started inside `models/` with no `LEDGER_LAB_DUCKDB_PATH` stops when it opens the database, with DuckDB's `Cannot open file ".../models/models/target/ledger_lab.duckdb": No such file or directory`; if `models/models/target/` exists, it writes a second database there instead.
Start it from the root:

```bash
uv run dbt build --project-dir models --profiles-dir models
```

Every model that reads a fetched source reads the file the fetch kit landed (`python -m ingest.fetch ecb-rates`, `python -m ingest.fetch nl-government-budget`, for the payments mart `chicago` and `uk-transport-spend-2025`, for the reconciliation of Chicago's payments to their contracts' awards `chicago`, and for the vendors' legal entities `chicago`, `uk-transport-spend-2025` and `gleif-legal-entities`), and the build fails on a missing file; the tests pass `--vars '{source_rows: sample}'` to read the committed samples of real rows instead (ECB rates of a fortnight of 2024, a day of 2023, January 2025 and March 2026, Dutch budget rows chosen for their mess, and Chicago contract and payment rows and UK spend rows of companies, each landed through its landing step with a test hash key), and `uv run pytest -m landed` runs the translation and budget rules over the landed files.
The Dutch budget against outturn shows the figures as the file serves them: a zero the file may serve in place of a figure is flagged on its line (`has_doubtful_zero`), and the landed tests count the figures the file serves wrong.
The group totals sum each entity's spend by fiscal period, or by year where the source gives only a year, in euros at actual and at constant rates, each row naming what its figure is (`basis`: Chicago's direct vouchers, contract payments and yearly roll-ups, the UK department's payments over £25,000, the Dutch government's cash-expenditure outturn), and count what they leave out, by rule, beside them (`group_totals_left_out`).

The governed metrics are MetricFlow definitions in `semantics/metricflow/`, each with an owner (the persona who owns its glossary term), a glossary term, a role and a version in its `meta`: a `headline` metric is one to read, an `input` only feeds one, and the version, an integer from 1, goes up with a change to its own definition, its inputs (the metrics its filters read among them), the measures and semantic models it resolves to, the project's time spines or the project's `vars`, but not with a change to the description or label of an input metric, a measure, a dimension, an entity or a semantic model, nor to an input metric's `meta`; the SQL of the dbt models beneath, command-line `--vars` and relation names from the profile, a model's SQL `config()` or another target are outside it.
[`semantics/finance_metrics.yaml`](semantics/finance_metrics.yaml) maps the five promised finance metrics to the headline metrics that answer them:
spend against award, remaining commitment and what was paid over award (the City of Chicago's contracts the contract reconciliation holds to an award above 0, groupable by break class and filterable by end date; by `metric_time` they group contracts by approval cohort, the day of their first revision), the duplicate-payment rate by rows and by amount (Chicago's payments the publisher serves again), and constant-currency spend (the group totals at one day's rates, a figure only where the rows share one basis and do not mix period and whole-year figures, so group it by `group_total__basis`; by year or coarser, never by month, since a whole year's figure has no month).
`uv run python -m semantics.export` writes [`semantics/context.json`](semantics/context.json), which the agent and the catalog read: the metrics with their versions, owners, terms, roles and verified queries, and the glossary; `--check` fails when the committed file differs from a fresh export, and a test in `make check` runs the same comparison.
`uv run python -m agent.evals.score [--warehouse <sample build>] [--set golden-verbatim]` scores the own agent on the golden set ([`agent/evals/golden.yaml`](agent/evals/golden.yaml)), or on its kept first version, by running each answer's cited query again; it prints the right, wrong and wrong-and-sure counts, the wrong answers that chose the wrong metric apart from those with the right metric and wrong numbers, and the right answers of each category and split, exits 1 when any case is wrong, and builds the committed samples first when no warehouse is given.
`uv run python -m agent.evals.adversarial [--warehouse <sample build>]` plays the adversarial cases ([`agent/evals/adversarial.yaml`](agent/evals/adversarial.yaml)) against the own agent with an attacking scripted model; it prints `PASS` or `FAIL` per case with each failure's reason, exits 1 when any case fails, and builds the committed samples first when no warehouse is given.
Days to pay is not definable from the public files, which serve one date per payment; the file says why.
A dbt build writes the semantic manifest `mf` reads (`models/target/semantic_manifest.json`).

The `mf` command checks for a newer release of itself on every run, and has no setting to stop it: it sends one HTTPS request to `pypi.org` for `dbt-metricflow`'s public release list (`/pypi/dbt-metricflow/json`, the client library's default user agent, nothing about the project or its data), waits at most one second, keeps the answer for an hour in the system's temporary folder (`update_checker_cache.pkl`), and carries on silently when the request fails.
To run it with no network call, use the runner beside the definitions, which turns that check off and ends the run on any connection or name lookup.
The build below reads the committed samples (`source_rows: sample`), so it needs no landing; the `mf` queries after it read its database through the same profile, so they too run from the repository's root:

```bash
uv run dbt build --project-dir models --profiles-dir models --vars '{source_rows: sample}'
DBT_PROJECT_DIR=models DBT_PROFILES_DIR=models uv run python -I semantics/offline/offline_mf.py validate-configs
DBT_PROJECT_DIR=models DBT_PROFILES_DIR=models uv run python -I semantics/offline/offline_mf.py query --metrics spend_against_award,remaining_commitment --group-by contract__break_class
DBT_PROJECT_DIR=models DBT_PROFILES_DIR=models uv run python -I semantics/offline/offline_mf.py query --metrics constant_currency_spend --group-by group_total__basis,metric_time__year
DBT_PROJECT_DIR=models DBT_PROFILES_DIR=models uv run mf query --metrics duplicate_payment_rate  # the plain command, update check included
```

`make reconcile-landed` runs the metrics over the landed files beside the reconciliation, each against its pinned value.

Each source is fetched by name from [`ingest/sources.yaml`](ingest/sources.yaml), which records its URL or pinned query, SHA-256, licence link, publisher and whether it names people; the file lands under `LEDGER_LAB_LANDING` (default `landing/`, outside git) only when its checksum matches, and the command exits non-zero otherwise:

```bash
uv run python -m ingest.fetch <source>
```

With the lab's project set, `LEDGER_LAB_LANDING=gs://<lab project>-landing` lands the same files as objects in the landing bucket, named as they are locally, the legal-entity register first as above; the kit refuses any other bucket or a folder inside it.
Behind a cloud session's network proxy it sends no credential of its own and the proxy adds one; elsewhere, such as your own machine, it uses the machine's application default credentials (`gcloud auth application-default login`).
One landing runs at a time under the lock object `.landing.lock`; a landing that was killed leaves it, and the next one refuses until it is deleted by hand once the landed files are checked.
The models and the landed tests read a local landing and stop on a bucket one; `pytest -m bucket` compares the bucket with one by listing it, reading no object, and `make ingest-live` runs it and the warehouse comparison with the cost read before and after (a plain `pytest -m bucket` skips them without `LEDGER_LAB_LIVE_GCP_TESTS=1`):

```bash
LEDGER_LAB_LANDING=gs://<lab project>-landing uv run python -m ingest.fetch <source>
LEDGER_LAB_BQ_LOCATION=<free-tier region> uv run python -m ingest.load <landed file>...    # loads landed files from the bucket into the warehouse's `landed` dataset, one load job each, holding the landing's lock
LEDGER_LAB_LANDING=<local landing> make ingest-live  # same names, sizes, MD5 and CRC32C, nothing else in the bucket; each landed table matches its file
```

The container stack needs Docker with Compose; the shared database always starts, every other service only under its profile:

```bash
make stack-up                 # the shared database, one database per planned service
make stack-up PROFILE=<name>  # plus one service
make stack-test               # start the stack, check the running database and the agent's sessions
make stack-down               # stop everything and drop its volumes
```

The database password comes from `LEDGER_LAB_DB_PASSWORD` when it is set, else from a file `make stack-up` generates (ignored by git, deleted by `make stack-down`); `make stack-up` prints the loopback port it took (`LEDGER_LAB_DB_PORT` fixes one).
After changing the password or the database list, run `make stack-down` first, because the server keeps what its volume was created with.

The own agent keeps each person's sessions on the stack's `agent_sessions` database ([`agent/sessions.py`](agent/sessions.py)); `uv run python -m agent.sessions purge --log <audit log> --kept <its folder of kept values>`, with libpq's variables (`PGHOST`, `PGPORT`, `PGUSER`, `PGPASSWORD`, `PGDATABASE`) naming that database, removes the transcripts, and the audit records' kept values and salts, older than 30 days.

The lab's GCP project comes only from `LEDGER_LAB_GCP_PROJECT`; `make cost-check` prints its month-to-date cost (with `LEDGER_LAB_BILLING_EXPORT` naming, as `dataset.table` in the lab project, the view over the billing export that the agent account may read; it holds data viewer on that view alone) and each spend fence's state, read live, and fails above 0.00 in the currency the export's rows carry, on rows that carry more than one currency or none, or on a loose fence; its passed line says it covers the lab project's rows of the billing export only, not the whole billing account; it prints $0.00 without any GCP call while no project is set, and fails as not checked, again without any GCP call, in a session that carries another lab's `GCP_PROJECT`, whatever `LEDGER_LAB_GCP_PROJECT` says.
The project's spend fences, one service account per persona, the agent account's right to mint their tokens, the landing bucket and the warehouse's access rules (its datasets, the agent's builder role on them, the personas' dataset and query grants, each purpose's dataset of views with its authorization on its sources and its personas' grants on it, and the policy tags with their masking rules and readers, generated from `access/personas.yaml`, `access/purposes.yaml` and `access/columns.yaml`) live in `platform/gcp/` as OpenTofu definitions; `make fences-validate` installs the pinned OpenTofu and validates them offline, and only the owner applies them.
Applying takes the project, the billing account and the agent account's id as variables (`-var project=... -var billing_account=... -var agent_account_id=...`); the agent account itself is made by hand and only referenced.
`make bigquery-personas` runs `SELECT SESSION_USER()` on BigQuery as each human persona, by a token minted for the persona's account, and passes when BigQuery answers with that account.
It runs off the cloud session's proxy, which replaces the token on `*.googleapis.com`, from a login that may mint the agent account's tokens: the mint goes through the agent account, named by its id in `LEDGER_LAB_AGENT_ACCOUNT`, as `gcloud auth print-access-token --impersonate-service-account=<agent>,<persona>`, and needs no key file.
The owner's login holds that right on the agent account alone, granted by hand as a project custom role, `personaTokenDelegation`, holding only `iam.serviceAccounts.implicitDelegation`: it passes the request on through the agent account and cannot mint the agent's own token, an ID token or a signature.
Run `make cost-check` before and after it; the target does not run it itself.
A failing persona's report is one line: the persona and either the test's verdict, a `PersonaQueryError`'s fixed wording from `access/bigquery.py` (at most an exit status, or an HTTP status and BigQuery's reason, never a message), or only the type of any other error, with no traceback under any `--tb`, `-l` or `--full-trace`.
An interrupt (Ctrl-C) while a persona's test runs ends the run with one line naming the persona, and an interrupt or error in the cleanup that follows with one more line.
httpx's and httpcore's request logs, which name the project and its host, are silenced while it runs, so under those options its output names no project, account, token or path under the login's home and can be quoted; `-v` or a log format with the record's path still print paths under the checkout.
Before applying, the owner enables the APIs the definitions use, which the agent cannot enable itself: the Service Account Credentials API, which minting a persona's token needs, the Data Catalog API, which holds the policy tags, and the BigQuery Data Policy API, which holds the masking rules (`gcloud services enable iamcredentials.googleapis.com datacatalog.googleapis.com bigquerydatapolicy.googleapis.com`).
`uv run python -m access.purpose_views plan` lists each purpose dataset and prints the statements, a drop of each view no longer generated first, and `apply` runs them as the owner's login, refusing anything else a purpose dataset holds; `make bigquery-purposes` then reads each view as each persona, and `LEDGER_LAB_PRODUCT_GRANTS=kept` skips its one case that needs the product grants gone.
`make bigquery-visibility` acts the visibility matrix out on BigQuery as each persona and passes when every cell the landed data holds something for matches; it names the cells left to the local engine's invented tables.
Run `make cost-check` before and after it.
`make bigquery-agent` asks the own agent the duplicate-payment-rate question on BigQuery as the Chicago and the UK transport accountants and passes when their rows differ, each job ran as the asker's account and carries the turn's labels, and BigQuery refuses a runaway join's job at the bytes left of the turn; run `make cost-check` before and after it.
The Data Lineage API (`datalineage.googleapis.com`) and the Dataplex API (`dataplex.googleapis.com`) stay off: lineage parsing and lineage metadata are billed.
Each persona account's id is its id in `access/personas.yaml`, so renaming or removing a persona there deletes that account at the next apply, and a rename creates a new one in its place.

The access review lists every identity that can touch the lab's data or its controls (each persona, the agent account and the kill-switch account) with its kind, owner, catalogue grants, the roles the definitions give it, its tagged-column reads, the identities it can act as and any conflicting pair of duties it holds, generated offline from the catalogues in `access/` and the definitions in `platform/gcp/`; it refuses to write a report when the definitions hold a grant it cannot attribute to one of those identities:

```bash
uv run python -m access.review              # writes build/access-review.md
uv run python -m access.review <path>       # or writes it to <path>
```

The report is derived, so it is never committed; `tests/access/test_review.py` generates it and checks its content.

On the local engine, `access/compile.py` builds one DuckDB file per persona from a dbt build: a product's rows only through the persona's purposes in `access/purposes.yaml`, each a table `<purpose>.<table>` holding only the columns `access/purposes.yaml` lists for that kind of work, not the product's table itself; only its entities' rows, each tagged column clear or masked as `access/columns.yaml` says, and for an aggregate grant only the aggregate tables of `access/aggregates.yaml`, whose groups hold at least the minimum group of distinct payees, each entity's rows apart.
`tests/access/test_visibility.py` acts out every cell of `access/visibility.yaml` as each persona against what the engine returns: on the landed build 39 of the 120 cells, and the other 81 only on labelled invented tables in a copy of the build, since their products have no table yet (the ledger, metric definitions and audit log), their columns do not exist yet (the bank tags) or their entity has no payment rows (the Dutch government).
`tests/access/test_purposes.py` checks each persona's database against its purposes and aggregate grants, reading `duckdb_tables()`, `duckdb_views()`, `duckdb_columns()`, `duckdb_functions()`, `duckdb_types()`, `duckdb_sequences()`, `duckdb_constraints()`, `duckdb_indexes()` and `duckdb_schemas()` by qualified name, and flags: a purpose table missing, not answering a query of the purpose's columns, holding a column the purpose does not list, stored as a view, or holding a column in another type than the source's; an aggregate table missing, stored as a view, holding other columns, a column in another type than the aggregate's, a group twice, or a group whose payees are null or under the minimum group; a table or view, in any schema, that no purpose or aggregate gives; a macro, a type that is not internal, a sequence, a constraint, an index, a schema other than `main` and the persona's purpose schemas, a comment on a table, view or column, and a column default, a generated column among them (DuckDB reports its expression as the column's default).
Its limits: of what those catalogue functions report it compares names, column types and whether each entry is a table or a view, and checks whether a comment or a column default is there, not what it says; it queries each purpose table for the purpose's listed columns and checks only that the query answers; in an aggregate table it also counts the rows and the distinct groups and compares each group's payees with the minimum; it does not look at which rows a purpose table holds or how many, so one holding another entity's rows, or each row twice, passes it, while `tests/access/test_compile.py`, `tests/access/test_visibility.py` and `tests/access/test_identities.py` go red when the compiler's entity filter is dropped from its purpose tables, and `tests/access/test_compile.py` when it is dropped from its aggregate tables; it does not look at which entities' rows an aggregate table is grouped from, so one built from rows of entities the persona's grant does not give it passes it as long as its groups are distinct and no group's payees are null or under the minimum, and of the tests `make test` runs only `tests/access/test_compile.py` goes red when that filter is dropped; it does not look at the values a purpose table's listed column holds, so a listed column overwritten with another listed column's values passes it; of the catalogue it reads only the functions it names and `current_database()`.
The `as_persona` test fixture connects to it read-only, with no other file, extension or setting within reach, and deletes it when the test ends; the files hold derived data and are never committed.

## Licence

[MIT](LICENSE).
The data keeps its publishers' licences; each source's licence is confirmed before any sample of it enters the tree.
