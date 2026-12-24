# `make check` runs every fast gate; each is also its own target.
# LOADOUT is the rules collection's clone: the clone ~/.claude/CLAUDE.md names, else ../loadout.
LOADOUT ?= $(or $(shell sed -n 's/^The collection .* is cloned at `\([^`]*\)`.*/\1/p' $(HOME)/.claude/CLAUDE.md 2>/dev/null),../loadout)
GUARDS := $(LOADOUT)/cloud/githooks
no_rules = echo "$(1): no rules collection at $(LOADOUT); pass LOADOUT=<clone>, or run: git clone $$(git remote get-url origin | sed 's|//[^/@]*@|//|; s|[^/]*$$|loadout|') $(LOADOUT)" >&2

.PHONY: check sync audit evals eval-report lint typecheck test ids portable words scan contract metric-versions contract-test warehouse-parity ingest-live bigquery-personas bigquery-row-policies bigquery-thresholds bigquery-purposes bigquery-visibility bigquery-agent bigquery-native desk stack-up stack-down stack-test cost-check fences-live heads-live catalog-publish fresh-clone landed reconcile-accept tofu fences-validate

check: ids portable words lint typecheck test scan contract metric-versions
	@echo "make check: all passed"

# Also builds the contract lock-group environment (platform/group_env.py).
sync:
	uv sync --locked
	@uv run --no-sync python platform/installed_files.py --repair
	@uv run --no-sync python platform/group_env.py contract datacontract 2>/dev/null \
		|| echo "sync: the contract engine is not cached and could not be fetched; its tests skip"

lint: sync
	uv run ruff check .
	uv run ruff format --check .

typecheck: sync
	uv run pyright

# In the lab's own environment the month's cost is read before and after pytest
# (platform/gcp_project.py decides). No make variables in the recipe, so none can rewrite it.
test: export LOADOUT := $(LOADOUT)

test: sync
	$(if $(filter-out /bin/sh,$(SHELL))$(filter-out -c -ec,$(.SHELLFLAGS)),$(error test: SHELL or .SHELLFLAGS is not make's own))
	case "$$(uv run --no-sync python -E platform/gcp_project.py)" in \
	own) uv run --no-sync python -E platform/cost_check.py || exit 1; tests=0; uv run pytest -n auto || tests=$$?; uv run --no-sync python -E platform/cost_check.py || exit 1; exit $$tests ;; \
	elsewhere) uv run pytest -n auto ;; \
	*) echo "test: platform/gcp_project.py answered neither own nor elsewhere" >&2; exit 1 ;; \
	esac

ids:
	@test -f $(GUARDS)/check-process-ids.py || { $(call no_rules,ids); exit 1; }
	python3 $(GUARDS)/check-process-ids.py --all .

portable:
	@test -f $(GUARDS)/check-portable.sh || { $(call no_rules,portable); exit 1; }
	bash $(GUARDS)/check-portable.sh --all .

# Each document in .word-budgets stays under its budget, and no budget goes up.
words:
	@test -f $(LOADOUT)/bin/check-word-budgets || { $(call no_rules,words); exit 1; }
	python3 $(LOADOUT)/bin/check-word-budgets

# Fails on any known vulnerability in uv.lock (OSV), except those listed while they have no fix.
# It reads the network, so it stays out of `make check`.
UNFIXED := PYSEC-2026-4403 PYSEC-2026-4404 PYSEC-2026-4405 PYSEC-2026-4406
audit:
	uv audit --frozen $(foreach id,$(UNFIXED),--ignore-until-fixed $(id))

# Refuses to pass by scanning nothing or a tracked path missing from the working tree.
scan: sync
	@list=$$(git ls-files) && test -n "$$list" || { echo "scan: git ls-files failed or lists no file; nothing to scan" >&2; exit 1; }
	@gone=$$(git ls-files -z | xargs -0 sh -c 'for f; do test -f "$$f" || test -L "$$f" || printf "%s\n" "$$f"; done' sh) && test -z "$$gone" || { echo "scan: a tracked file is missing from the working tree, so it would not be scanned: $$gone" >&2; exit 1; }
	git ls-files -z | xargs -0 uv run detect-secrets-hook --
	@echo "scan: $$(git ls-files | wc -l) tracked files, no secret"

# Contracts against origin/main's: fails on a change that breaks a consumer.
contract: sync
	@uv run python models/contracts/gate.py

# Metrics against origin/main's: fails on a changed definition under the same version.
metric-versions: sync
	@uv run python semantics/versions.py

# `datacontract test` over the local dbt build.
contract-test: sync
	@uv run python models/contracts/engine.py

# The payments contract on BigQuery, BigQuery compared with a local build, then nothing unrouted
# in a product's dataset.
warehouse-parity: sync
	@uv run --no-sync python -E platform/cost_check.py || exit 1; \
	status=0; uv run python models/contracts/warehouse.py && uv run python -m tests.models.bigquery_parity "$${LEDGER_LAB_DUCKDB_PATH:-models/target/ledger_lab.duckdb}" && uv run python -m tests.models.bigquery_placement || status=$$?; \
	uv run --no-sync python -E platform/cost_check.py || exit 1; exit $$status

# Live GCP targets opt in to the GCP tests, read the cost before and after, and clear
# PYTEST_ADDOPTS and PYTEST_PLUGINS so nothing from the environment leaves a test unrun.
bigquery-personas bigquery-row-policies bigquery-thresholds bigquery-purposes bigquery-visibility bigquery-agent bigquery-native ingest-live fences-live heads-live catalog-publish: export LEDGER_LAB_LIVE_GCP_TESTS := 1
define live
@uv run --no-sync python -E platform/cost_check.py || exit 1; \
status=0; env -u PYTEST_ADDOPTS -u PYTEST_PLUGINS uv run pytest $(1) || status=$$?; \
uv run --no-sync python -E platform/cost_check.py || exit 1; exit $$status
endef

ingest-live: sync ; $(call live,-m "warehouse or bucket" tests/ingest)
bigquery-personas: sync ; $(call live,-m bigquery_persona tests/access/test_bigquery_personas.py)
bigquery-row-policies: sync ; $(call live,-m bigquery_persona tests/access/test_row_policies.py tests/access/test_policy_tags.py)
bigquery-thresholds: sync ; $(call live,-m bigquery_persona tests/access/test_thresholds.py)
bigquery-purposes: sync ; $(call live,-m bigquery_persona tests/access/test_purpose_views.py)
bigquery-visibility: sync ; $(call live,-m bigquery_persona -rP tests/access/test_visibility.py::test_every_persona_sees_its_matrix tests/access/test_visibility.py::test_only_the_granted_personas_read_the_loaded_audit_log tests/access/test_visibility.py::test_the_auditor_lists_last_weeks_declines_and_an_accountant_is_refused)
bigquery-agent: sync ; $(call live,-m bigquery_persona -rA tests/agent/test_ask.py::test_two_personas_asking_the_same_question_get_different_rows tests/agent/test_ask.py::test_a_question_without_a_persona_gets_no_answer tests/agent/test_cost.py::test_runaway_join_stops_at_the_cap tests/agent/test_bigquery_mode.py::test_each_job_of_a_turn_carries_its_labels)

# Needs platform/gcp/native_agent.tf applied; runs off the cloud proxy.
bigquery-native: sync ; $(call live,-m bigquery_persona -rA tests/agent/test_native_mode.py::test_one_golden_question_is_answered_as_the_persona_with_the_verified_querys_rows)

# The container stack: the database, plus the services of each PROFILE="<name> ...".
# Each checkout is its own Compose project. The env file holds its secrets, generated when
# missing, and the addresses a command reads through `uv run --env-file`. Beside it, each ERP
# user's `.env.<user>` holds no other user's password.
STACK_ENV := $(CURDIR)/platform/stack/.env.generated
STACK_SECRETS := DB_PASSWORD ERP_MASTER_PASSWORD ERP_ADMIN_PASSWORD
desk stack-up stack-down stack-test: export COMPOSE_PROJECT_NAME := ledger-lab-$(shell printf '%s' '$(CURDIR)' | cksum | cut -d' ' -f1)
desk stack-up stack-test: export COMPOSE_FILE := $(CURDIR)/platform/stack/compose.yaml
desk stack-up stack-test: export COMPOSE_ENV_FILES := $(STACK_ENV)

# Adds each named secret the env file lacks.
secrets = umask 077 && touch $(STACK_ENV) && for name in $(1); do \
		grep -q "^LEDGER_LAB_$$name=" $(STACK_ENV) || printf 'LEDGER_LAB_%s=%s\n' "$$name" \
			"$$(od -An -N32 -tx1 /dev/urandom | tr -d ' \n')" >> $(STACK_ENV); \
	done
# Sets each NAME=value in the env file.
settings = for set in $(1); do sed -i "/^$${set%%=*}=/d" $(STACK_ENV) && echo "$$set" >> $(STACK_ENV); done

stack-up:
	@$(call secrets,$(STACK_SECRETS))
	docker compose up -d --wait db
	docker compose exec -T -u postgres db sh /docker-entrypoint-initdb.d/create-databases.sh
	docker compose $(foreach p,$(PROFILE),--profile $(p)) up -d --wait
	@at=$$(docker compose port db 5432) \
		&& password=$$(sed -n 's/^LEDGER_LAB_DB_PASSWORD=//p' $(STACK_ENV)) \
		&& $(call settings,PGHOST=$${at%:*} PGPORT=$${at##*:} PGUSER=$${LEDGER_LAB_DB_USER:-ledger_lab} \
			PGPASSWORD=$$password PGDATABASE=workflow_checkpoints) \
		&& echo "stack-up: project $$COMPOSE_PROJECT_NAME, database at $$at"
	$(if $(filter erp,$(PROFILE)),@at=http://$$(docker compose port erp 8069) \
		&& $(call settings,LEDGER_LAB_ERP_URL=$$at) \
		&& users=$$(LEDGER_LAB_ERP_URL=$$at uv run --no-sync --env-file $(STACK_ENV) python -m workflow.erp.odoo) \
		&& $(call settings,$$users) \
		&& umask 077 && for set in $$users; do \
			user=$$(echo "$${set%%=*}" | sed 's/^LEDGER_LAB_ERP_PASSWORD_//' | tr A-Z_ a-z-); \
			{ sed '/^LEDGER_LAB_.*PASSWORD/d' $(STACK_ENV); echo "$$set"; } > $(dir $(STACK_ENV)).env.$$user; \
		done \
		&& echo "stack-up: Odoo at $$at; log in as admin with LEDGER_LAB_ERP_ADMIN_PASSWORD from $(STACK_ENV)")

# Readies the repair desk (workflow/repair.py) in logs/desk: the ERP, a signing key made once, and a
# sample build of its own, made again each time so an unfinished one never stays.
desk: PROFILE = erp
desk: STACK_SECRETS += HASH_KEY
desk: export DBT_TARGET_PATH := $(CURDIR)/logs/desk/target
desk: sync stack-up
	@uv run --no-sync python -m workflow.repair logs/desk logs/desk/ledger_lab.duckdb keys
	@LEDGER_LAB_DUCKDB_PATH=$(CURDIR)/logs/desk/ledger_lab.duckdb uv run --no-sync dbt --quiet build \
		--project-dir models --profiles-dir models --target local --vars '{source_rows: sample}'

stack-down:
	docker compose --profile '*' down --volumes --remove-orphans
	rm -f $(STACK_ENV)

stack-test: PROFILE = erp
stack-test: sync stack-up
	uv run --env-file $(STACK_ENV) pytest -m stack

# The lab's month-to-date GCP cost and spend fences; $0.00 with no call when the lab is unset.
cost-check:
	@uv run --no-sync python -E platform/cost_check.py

# Proves the spend fences live: the cost and every fence ok.
fences-live: sync ; $(call live,-m fences -rA --runxfail tests/platform/test_cost_check.py::test_the_applied_fences_match_their_definitions)

# Proves live that an audit head, once anchored, cannot be replaced.
heads-live: sync ; $(call live,-m heads -rA tests/agent/test_anchor.py)

# Pushes the OKF bundle to the catalog context set with kcmd and reads every concept back.
catalog-publish: sync ; $(call live,-m catalog -rA tests/semantics/test_catalog.py)

# Every landed test over a full landing: LEDGER_LAB_LANDING when set, else, in the lab's own
# environment, a temporary copy of the landing bucket, read between two cost reads.
LANDED := LEDGER_LAB_LANDED_GATE=1 uv run pytest -n auto -m "landed and not pages"
landed: sync
	@if [ -n "$$LEDGER_LAB_LANDING" ]; then $(LANDED); exit $$?; fi; \
	case "$$(uv run --no-sync python -E platform/gcp_project.py)" in \
	own) uv run --no-sync python -E platform/cost_check.py || exit 1; \
		copy=$$(mktemp -d) || exit 1; trap 'rm -r -- "$${copy:?}"' EXIT; status=0; \
		uv run --no-sync python models/dry_run.py \
			&& gcloud storage cp -q "gs://$$LEDGER_LAB_GCP_PROJECT-landing/*" "$$copy" \
			&& LEDGER_LAB_LANDING="$$copy" $(LANDED) || status=$$?; \
		uv run --no-sync python -E platform/cost_check.py || exit 1; exit $$status ;; \
	*) echo "landed: set LEDGER_LAB_LANDING to a full landing, or run in the lab's own environment" >&2; exit 1 ;; \
	esac

# Writes today's reconciliation beside the landing and prints the values to pin.
reconcile-accept: sync
	uv run python -m tests.models.reconciliation_state

fresh-clone: sync
	@uv run python platform/fresh_clone.py

# HTML report of eval run RUN, compared with BASE when given (agent/evals/report.py).
eval-report: sync
	case "$$(uv run --no-sync python -E platform/gcp_project.py)" in \
	own) uv run --no-sync python -E platform/cost_check.py || exit 1; done=0; uv run python -m agent.evals.report || done=$$?; uv run --no-sync python -E platform/cost_check.py || exit 1; exit $$done ;; \
	elsewhere) uv run python -m agent.evals.report ;; \
	*) echo "eval-report: platform/gcp_project.py answered neither own nor elsewhere" >&2; exit 1 ;; \
	esac

# Eval suites: ON=bigquery, AGENT=native, SUITE=golden|adversarial, REPEATS=n, RESUME=<run id>.
EVAL_ARGS := $(if $(ON),--on $(ON)) $(if $(AGENT),--agent $(AGENT)) $(if $(SUITE),--suite $(SUITE))
evals: sync
	case "$$(uv run --no-sync python -E platform/gcp_project.py)" in \
	own) uv run --no-sync python -E platform/cost_check.py || exit 1; runs=0; uv run python -m agent.evals.runs $(EVAL_ARGS) || runs=$$?; uv run --no-sync python -E platform/cost_check.py || exit 1; exit $$runs ;; \
	elsewhere) uv run python -m agent.evals.runs $(EVAL_ARGS) ;; \
	*) echo "evals: platform/gcp_project.py answered neither own nor elsewhere" >&2; exit 1 ;; \
	esac

# Validates platform/gcp with the pinned OpenTofu; only the owner plans and applies.
TOFU := $(HOME)/.local/bin/tofu

tofu:
	@bash platform/gcp/install-tofu.sh

fences-validate: tofu sync
	$(TOFU) -chdir=platform/gcp fmt -check
	$(TOFU) -chdir=platform/gcp init -backend=false -input=false >/dev/null
	$(TOFU) -chdir=platform/gcp validate
	TOFU=$(TOFU) uv run pytest -m tofu
