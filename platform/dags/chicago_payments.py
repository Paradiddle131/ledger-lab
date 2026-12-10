"""The Chicago pipeline as one Airflow DAG: fetch, check, build, reconcile.

Each task runs the repo's own command in the orchestrator container (`make stack-up
PROFILE=orchestrator`); the DAG holds no data logic. `airflow dags test chicago_payments` runs it
once.
"""

from datetime import datetime

from airflow.providers.standard.operators.bash import BashOperator
from airflow.sdk import DAG

# The repo is mounted read-only; uv's environment, the landing and dbt's files live in the volume.
RUN = 'cd "${LEDGER_LAB_REPO:-/opt/ledger-lab}" && uv run --frozen --no-progress '
DBT = (
    RUN
    + "dbt build --project-dir models --profiles-dir models --indirect-selection cautious --select "
)

with DAG("chicago_payments", schedule=None, start_date=datetime(2026, 1, 1), catchup=False):
    # The Chicago set hashes payees against the landed register, which is fetched once.
    register = BashOperator(
        task_id="fetch_register",
        bash_command='test -e "$LEDGER_LAB_LANDING/gleif-legal-entities" || { '
        + RUN
        + "python -m ingest.fetch gleif-legal-entities; }",
    )
    fetch = BashOperator(task_id="fetch", bash_command=RUN + "python -m ingest.fetch chicago")
    quality = BashOperator(task_id="quality", bash_command=RUN + "python -m ingest.quality chicago")
    build = BashOperator(
        task_id="build",
        bash_command=DBT
        + "+chicago_contract_reconciliation --exclude chicago_contract_reconciliation",
    )
    reconcile = BashOperator(
        task_id="reconcile", bash_command=DBT + "chicago_contract_reconciliation"
    )
    register >> fetch >> quality >> build >> reconcile
