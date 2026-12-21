"""Sends OpenLineage events where the environment says, so the backend is configuration.

Only `OPENLINEAGE_URL` (a server) or `OPENLINEAGE__TRANSPORT__*` (`TYPE=file`, `LOG_FILE_PATH`,
`APPEND=true`) count; with none, nothing is sent. Events name the project: keep files under the
ignored `logs/`. `dbt-ol` reads the same variables.
"""

import os
import sys
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime

import attr
import httpx
from openlineage.client import OpenLineageClient
from openlineage.client.event_v2 import InputDataset, Job, OutputDataset, Run, RunEvent, RunState
from openlineage.client.facet_v2 import symlinks_dataset
from openlineage.client.generated.base import DatasetFacet
from openlineage.client.uuid import generate_new_uuid

NAMESPACE = "ledger-lab"
PRODUCER = "urn:ledger-lab:ingest"


def configured() -> bool:
    return any(
        value and (key == "OPENLINEAGE_URL" or key.startswith("OPENLINEAGE__TRANSPORT"))
        for key, value in os.environ.items()
    )


@attr.define
class Checksum(DatasetFacet):
    """The SHA-256 a source's bytes matched before anything landed (`ingest/sources.yaml`), or
    an extracted file's own as it landed."""

    sha256: str

    @staticmethod
    def _get_schema() -> str:
        return "urn:ledger-lab:facet:checksum"


def send(event: RunEvent, what: str) -> None:
    if not configured():
        return
    try:
        OpenLineageClient().emit(event)
    except Exception as error:  # noqa: BLE001 - lineage is a side channel: no step fails on it
        print(f"lineage: not sent for {what}: {error}", file=sys.stderr)


def table(file: str) -> str:
    """The table the models read a landed file as, without the warehouse's own database name."""
    return f"landed.{file.replace('-', '_')}"


def fetched(name: str, downloads: Mapping[str, str], place: str, files: Iterable[str]) -> None:
    """One fetch: each verified download (URL: SHA-256) in, each landed file out. `place` is
    `file://<folder>` or `gs://<bucket>`; a file's symlink is the table the models read it as."""
    send(fetch_event(name, downloads, place, files), name)


def fetch_event(
    name: str, downloads: Mapping[str, str], place: str, files: Iterable[str]
) -> RunEvent:
    inputs = [
        InputDataset(
            namespace=f"{url.scheme}://{url.host}",
            name=url.path,
            facets={"checksum": Checksum(sha256)},
        )
        for url, sha256 in ((httpx.URL(u), h) for u, h in downloads.items())
    ]
    return _run(f"fetch.{name}", inputs, [_landed(place, file) for file in files])


def _landed(place: str, file: str, **facets: DatasetFacet) -> OutputDataset:
    symlink = symlinks_dataset.Identifier(NAMESPACE, table(file), "TABLE")
    facets["symlinks"] = symlinks_dataset.SymlinksDatasetFacet(identifiers=[symlink])
    return OutputDataset(namespace=place, name=file, facets=facets)


def _run(job: str, inputs: list[InputDataset], outputs: list[OutputDataset]) -> RunEvent:
    return RunEvent(
        eventType=RunState.COMPLETE,
        eventTime=datetime.now(UTC).isoformat(),
        run=Run(runId=str(generate_new_uuid())),
        job=Job(namespace=NAMESPACE, name=job),
        producer=PRODUCER,
        inputs=inputs,
        outputs=outputs,
    )


def posted(name: str, sources: Iterable[str], place: str, sha256: str) -> None:
    """One extract of a file posted from the landed `sources`' rows: those tables in, the file
    out with its checksum, so a figure from it traces to pinned bytes."""
    inputs = [InputDataset(namespace=NAMESPACE, name=table(s)) for s in sources]
    landed = _landed(place, name, checksum=Checksum(sha256))
    send(_run(f"extract.{name}", inputs, [landed]), name)


def loaded(bucket: str, file: str, project: str, table: str) -> None:
    """One load job: a landed file in, its warehouse table out, named as dbt-ol names BigQuery."""
    send(event(bucket, file, project, table), table)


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
