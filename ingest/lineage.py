"""Sends OpenLineage events where the environment says, so the backend is configuration.

`OPENLINEAGE_URL` names a server (Marquez, a catalog); `OPENLINEAGE__TRANSPORT__TYPE=file` with
`..._LOG_FILE_PATH` and `..._APPEND=true` appends JSON lines; events name the project, so keep
the file out of the tree or under the ignored `logs/`. Only these variables count: with
none set, nothing is sent. dbt sends its own when run as `dbt-ol`, from the same variables.
"""

import os
import sys
from datetime import UTC, datetime

from openlineage.client import OpenLineageClient
from openlineage.client.event_v2 import InputDataset, Job, OutputDataset, Run, RunEvent, RunState
from openlineage.client.uuid import generate_new_uuid

NAMESPACE = "ledger-lab"
PRODUCER = "urn:ledger-lab:ingest"


def configured() -> bool:
    return any(
        value and (key == "OPENLINEAGE_URL" or key.startswith("OPENLINEAGE__TRANSPORT"))
        for key, value in os.environ.items()
    )


def loaded(bucket: str, file: str, project: str, table: str) -> None:
    """One load job: a landed file in, its warehouse table out, named as dbt-ol names BigQuery."""
    if not configured():
        return
    try:
        OpenLineageClient().emit(event(bucket, file, project, table))
    except Exception as error:  # noqa: BLE001 - lineage is a side channel: a load never fails on it
        print(f"lineage: not sent for {table}: {error}", file=sys.stderr)


def event(bucket: str, file: str, project: str, table: str) -> RunEvent:
    return RunEvent(
        eventType=RunState.COMPLETE,
        eventTime=datetime.now(UTC).isoformat(),
        run=Run(runId=str(generate_new_uuid())),
        job=Job(namespace=NAMESPACE, name=f"load.{table}"),
        producer=PRODUCER,
        inputs=[InputDataset(namespace=f"gs://{bucket}", name=file)],
        outputs=[OutputDataset(namespace="bigquery", name=f"{project}.{table}")],
    )
