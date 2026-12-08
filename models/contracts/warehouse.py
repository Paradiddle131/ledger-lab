"""`datacontract test` of the payments contract against BigQuery.

The copy names the lab's project by placeholder; the connection opens it only when the CLI's
settings name no other. The engine gets only `ENGINE_NAMES`; queries are capped at `CAP` bytes.

Run `uv run python models/contracts/warehouse.py`; exits 1 when the contract fails or cannot run.
"""

import importlib.util
import os
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import yaml

REPO = Path(__file__).resolve().parents[2]
CONTRACT = REPO / "models/contracts/payments.odcs.yaml"
CLI = "datacontract-cli[bigquery]==1.2.9"
DATASET = "intermediate"
CAP = 1_000_000_000
PROJECT_PLACEHOLDER = "lab-project-from-the-environment"
SEAM = REPO / "platform/gcp_project.py"
# GCP_PROJECT stays so the engine's own lab_project() refuses in another lab's session.
ENGINE_NAMES = frozenset(
    {
        "PATH",
        "HOME",
        "TMPDIR",
        "UV",
        "UV_CACHE_DIR",
        "UV_SYSTEM_CERTS",
        "UV_NATIVE_TLS",
        "UV_PYTHON_INSTALL_DIR",
        "XDG_CACHE_HOME",
        "XDG_CONFIG_HOME",
        "XDG_DATA_HOME",
        "HTTPS_PROXY",
        "https_proxy",
        "HTTP_PROXY",
        "http_proxy",
        "ALL_PROXY",
        "all_proxy",
        "NO_PROXY",
        "no_proxy",
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        "REQUESTS_CA_BUNDLE",
        "CURL_CA_BUNDLE",
        "GCP_PROJECT",
        "LEDGER_LAB_GCP_PROJECT",
        "CLOUDSDK_AUTH_ACCESS_TOKEN",
    }
)
# Each must exist on the CLI's settings object and hold no value.
GETTERS = (
    "get_bigquery_account_info_json_path",
    "get_bigquery_billing_project",
    "get_bigquery_dataset",
    "get_bigquery_impersonation_account",
    "get_bigquery_kms_key_name",
    "get_bigquery_location",
    "get_bigquery_project",
)
TYPES = {
    "VARCHAR": "STRING",
    "BIGINT": "INT64",
    "BOOLEAN": "BOOL",
    "DATE": "DATE",
    "DECIMAL(28,6)": "NUMERIC",
}


def lab_project() -> str:
    """The lab's project, read from the seam file so the engine reads it the same way."""
    spec = importlib.util.spec_from_file_location("gcp_project", SEAM)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load {SEAM.name}")
    seam = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(seam)
    return seam.lab_project(os.environ)


def bigquery_type(prop: Any) -> str:
    """BigQuery's type for a contract column; ValueError when the column cannot be copied."""
    if not isinstance(prop, dict):
        raise ValueError("a column that is no mapping")
    name = prop.get("name", "a column")
    if "properties" in prop or "items" in prop:
        raise ValueError(f"{name}: nested columns, which the copy does not translate")
    declared = prop.get("physicalType")
    if declared is None:
        raise ValueError(f"{name}: no physicalType")
    if not isinstance(declared, str) or declared not in TYPES:
        raise ValueError(f"{name}: no BigQuery type for {declared!r}")
    return TYPES[declared]


def for_bigquery(contract: dict[str, Any], location: str) -> dict[str, Any]:
    """The contract with BigQuery as its one server; ValueError when there is nothing to copy."""
    copy = dict(contract)
    copy["servers"] = [
        {
            "server": "bigquery",
            "type": "bigquery",
            "project": PROJECT_PLACEHOLDER,
            "dataset": DATASET,
            "customProperties": [{"property": "location", "value": location}],
        }
    ]
    declared = contract.get("schema")
    if not isinstance(declared, list) or not declared:
        raise ValueError("the contract has no schema to copy")
    schemas = []
    for schema in declared:
        columns = schema.get("properties") if isinstance(schema, dict) else None
        if not isinstance(columns, list) or not columns:
            raise ValueError("a schema entry has no columns to copy")
        properties = [prop | {"physicalType": bigquery_type(prop)} for prop in columns]
        schemas.append(schema | {"properties": properties})
    copy["schema"] = schemas
    return copy


def restrict(con: Any) -> Any:
    """Cap billed bytes per query; read results over REST, as the proxy does not carry gRPC."""
    con.client.default_query_job_config.maximum_bytes_billed = CAP
    con.storage_client = None
    type(con.client)._ensure_bqstorage_client = lambda self, *args, **kwargs: None
    return con


def engine_environment(env: Mapping[str, str]) -> dict[str, str]:
    return {k: v for k, v in env.items() if k in ENGINE_NAMES}


def engine_command(uv: str) -> list[str]:
    """`uv run` of Python with the CLI in a throwaway environment; no dotenv file is read."""
    return [uv, "run", "--isolated", "--no-project", "--no-env-file", "--with", CLI, "python"]


def missing(config: Any) -> list[str]:
    return [name for name in GETTERS if not callable(getattr(config, name, None))]


def overrides(config: Any) -> list[str]:
    """The `get_bigquery_*` getters of `config` that hold a value, which would override the copy."""
    found = {
        n for n in dir(config) if n.startswith("get_bigquery_") and callable(getattr(config, n))
    }
    return [name for name in sorted(found | set(GETTERS)) if getattr(config, name)() is not None]


def engine(contract_file: str) -> int:
    """Runs in the CLI's environment; prints checks without reasons, which can name the project."""
    from datacontract.data_contract import DataContract
    from datacontract.engines.ibis.connections import connect

    project = lab_project()
    token = os.environ.get("CLOUDSDK_AUTH_ACCESS_TOKEN", "")
    resolve = connect._bigquery_credentials
    open_bigquery = connect._connect_bigquery

    def credentials(config: Any) -> Any:
        if token:
            from google.oauth2.credentials import Credentials

            return Credentials(token=token)
        return resolve(config)

    def opened(ibis: Any, server: Any, config: Any) -> Any:
        if server.project != PROJECT_PLACEHOLDER:
            raise RuntimeError("the contract copy names a project; it must hold the placeholder")
        absent = missing(config)
        if absent:
            raise RuntimeError(f"the CLI's settings lack the getters this run checks: {absent}")
        overridden = overrides(config)
        if overridden:
            raise RuntimeError(f"the CLI's settings override the copy's server: {overridden}")
        # Read again later for the column types' INFORMATION_SCHEMA query.
        server.project = project
        return restrict(open_bigquery(ibis, server, config))

    connect._bigquery_credentials = credentials
    connect._connect_bigquery = opened
    run = DataContract(data_contract_file=contract_file, server="bigquery").test()
    for check in run.checks or []:
        print(f"{check.result}: {check.name}")
    print(f"result: {run.result}")
    return 0 if run.has_passed() else 1


def main() -> int:
    sys.path.insert(0, str(REPO))
    from ingest.load import location

    where = location(os.environ)
    project = lab_project()
    contract = yaml.safe_load(CONTRACT.read_text())
    with tempfile.TemporaryDirectory(prefix="contract-bigquery-") as folder:
        copy = Path(folder) / "payments.odcs.yaml"
        copy.write_text(yaml.safe_dump(for_bigquery(contract, where), sort_keys=False))
        uv = os.environ.get("UV") or shutil.which("uv") or "uv"
        run = subprocess.run(  # noqa: S603
            [*engine_command(uv), str(Path(__file__)), "--engine", str(copy)],
            capture_output=True,
            text=True,
            check=False,
            cwd=folder,
            env=engine_environment(os.environ),
        )
    print(run.stdout.replace(project, "<project>"))
    if run.returncode != 0 and not run.stdout.strip():
        print(f"warehouse contract test: the engine exited {run.returncode}", file=sys.stderr)
    return run.returncode


if __name__ == "__main__":
    if sys.argv[1:2] == ["--engine"]:
        sys.exit(engine(sys.argv[2]))
    sys.exit(main())
