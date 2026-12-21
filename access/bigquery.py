"""Acting as a persona on BigQuery: an impersonated token, and capped queries with it.

The caller's gcloud token asks IAM Credentials for the persona's, with BigQuery's scope alone; both
live only in memory. Behind the cloud session's proxy the Authorization header is replaced, so
persona queries must run off it.
"""

import re
import shutil
import subprocess
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any, cast
from urllib.parse import quote

import httpx

AGENT_VARIABLE = "LEDGER_LAB_AGENT_ACCOUNT"
# BigQuery bills at least 10 MB per table read, so this admits a few small tables in the free tier.
MAX_BYTES_BILLED = 100_000_000
QUERY_TIMEOUT_MS = 30_000
ENDPOINT = "https://bigquery.googleapis.com/bigquery/v2/projects/{project}/queries"
MINT_ENDPOINT = "https://iamcredentials.googleapis.com/v1/projects/-/serviceAccounts/{account}:generateAccessToken"
BIGQUERY_SCOPE = "https://www.googleapis.com/auth/bigquery"
# Gemini Data Analytics (the native agent) documents this scope alone.
CLOUD_PLATFORM_SCOPE = "https://www.googleapis.com/auth/cloud-platform"
ACCOUNT_ID = re.compile(r"^[a-z][a-z0-9-]{4,28}[a-z0-9]$")

Runner = Callable[[Sequence[str]], subprocess.CompletedProcess[str]]


class PersonaQueryError(RuntimeError):
    """A persona's token could not be minted, or BigQuery refused or did not finish its query."""

    def __init__(self, message: str, status: int | None = None, reason: str | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.reason = reason

    @property
    def denied(self) -> bool:
        """BigQuery's own denial or absence; a rate limit's 403 proves nothing is held."""
        return (self.status, self.reason) in {(403, "accessDenied"), (404, "notFound")}


def service_account(account_id: str, project: str) -> str:
    return f"{account_id}@{project}.iam.gserviceaccount.com"


def agent_id(value: str, project: str) -> str:
    agent = value.strip()
    if "@" in agent:
        agent, _, domain = agent.partition("@")
        if domain != service_account("", project)[1:]:
            raise PersonaQueryError(f"{AGENT_VARIABLE} names an account outside the lab's project")
    if not ACCOUNT_ID.fullmatch(agent):
        raise PersonaQueryError(f"{AGENT_VARIABLE} is not a service account id")
    return agent


def chain(persona_account: str, project: str, env: Mapping[str, str]) -> list[str]:
    agent = env.get(AGENT_VARIABLE, "").strip()
    if not agent:
        return [persona_account]
    return [service_account(agent_id(agent, project), project), persona_account]


def _run(command: Sequence[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(list(command), capture_output=True, text=True, check=False, timeout=120)  # noqa: S603


def mint(
    accounts: Sequence[str], client: httpx.Client, run: Runner = _run, scope: str = BIGQUERY_SCOPE
) -> str:
    """The last account's token through the others, with `scope` alone."""
    gcloud = shutil.which("gcloud") or "gcloud"
    # Their messages name the accounts, project or home directory, so none is passed on.
    try:
        done = run([gcloud, "auth", "print-access-token", "--verbosity=error"])
    except subprocess.TimeoutExpired:
        raise PersonaQueryError("minting the persona's token timed out") from None
    except OSError:
        raise PersonaQueryError("minting the persona's token could not run gcloud") from None
    if done.returncode != 0:
        raise PersonaQueryError(f"minting the persona's token failed with status {done.returncode}")
    # The caller's token is broader than the persona's: kept out of the frame's plain locals.
    headers = None
    if single_token(done.stdout.strip()):
        headers = httpx.Headers({"Authorization": f"Bearer {done.stdout.strip()}"})
    del done
    if headers is None:
        raise PersonaQueryError("minting the persona's token printed no single token")
    body = {
        "delegates": [f"projects/-/serviceAccounts/{a}" for a in accounts[:-1]],
        "scope": [scope],
    }
    url = MINT_ENDPOINT.format(account=quote(accounts[-1], safe="@"))
    try:
        answer = client.post(url, json=body, headers=headers)
    except httpx.HTTPError:
        raise PersonaQueryError("minting the persona's token could not reach IAM") from None
    if answer.status_code != 200:
        raise PersonaQueryError(
            f"minting the persona's token was refused with HTTP {answer.status_code}"
        )
    try:
        token = answer.json()["accessToken"]
    except (ValueError, KeyError, TypeError):
        token = None
    if not isinstance(token, str) or not single_token(token):
        token = None
        raise PersonaQueryError("minting the persona's token printed no single token")
    return token


def single_token(value: str) -> bool:
    return bool(value) and value.isascii() and not any(c.isspace() for c in value)


@dataclass(frozen=True)
class Answer:
    rows: list[tuple[Any, ...]]
    bytes_processed: int
    types: tuple[str, ...] = ()
    bytes_billed: int | None = None
    job: Mapping[str, str] = field(default_factory=dict)
    columns: tuple[str, ...] = ()
    ended: datetime | None = None


def query_parameters(parameters: Mapping[str, Any]) -> list[dict[str, Any]]:
    given = []
    for name, value in parameters.items():
        if isinstance(value, (list, tuple)) and all(isinstance(v, str) for v in value):
            given.append(
                {
                    "name": name,
                    "parameterType": {"type": "ARRAY", "arrayType": {"type": "STRING"}},
                    "parameterValue": {"arrayValues": [{"value": v} for v in value]},
                }
            )
            continue
        if isinstance(value, str):
            kind = "STRING"
        elif isinstance(value, int) and not isinstance(value, bool):
            kind = "INT64"
        elif isinstance(value, date) and not isinstance(value, datetime):
            kind, value = "DATE", value.isoformat()
        elif isinstance(value, Decimal) and value.is_finite():
            kind, value = "NUMERIC", format(value, "f")
        else:
            raise PersonaQueryError(f"a parameter of a type the query does not bind: {name}")
        given.append(
            {"name": name, "parameterType": {"type": kind}, "parameterValue": {"value": str(value)}}
        )
    return given


OVER_CAP = "bytesBilledLimitExceeded"
# Set by this module, not BigQuery: the call succeeded but the job had not finished.
UNFINISHED = "jobIncomplete"
LISTED = 1000


def in_parts[T](
    read: Callable[[tuple[str, ...]], T], columns: Sequence[str], keep: Sequence[str]
) -> list[tuple[tuple[str, ...], T]]:
    """Reads over `columns`, split in parts when BigQuery refuses the whole as over the byte cap."""
    whole = tuple(columns)
    try:
        return [(whole, read(whole))]
    except PersonaQueryError as error:
        kept = tuple(c for c in whole if c in keep)
        rest = [c for c in whole if c not in keep]
        if error.reason != OVER_CAP or len(rest) < 2:
            raise
        half = len(rest) // 2
        return [
            *in_parts(read, (*kept, *rest[:half]), keep),
            *in_parts(read, (*kept, *rest[half:]), keep),
        ]


Ref = tuple[str, str, str]


@dataclass(frozen=True)
class DryRun:
    tables: tuple[Ref, ...]
    views: tuple[Ref, ...]
    routines: tuple[Ref, ...]
    statement: str | None
    user: str | None
    graphs: int = 0


def _count(found: Any) -> int:
    if found is None:
        return 0
    if not isinstance(found, list):
        raise PersonaQueryError("the dry run's references have an unexpected shape")
    return len(found)


def _paths(found: Any, key: str) -> tuple[Ref, ...]:
    if found is None:
        return ()
    if not isinstance(found, list):
        raise PersonaQueryError("the dry run's references have an unexpected shape")
    paths = []
    for entry in found:
        parts = (
            tuple(entry.get(k) for k in ("projectId", "datasetId", key))
            if isinstance(entry, dict)
            else ()
        )
        if len(parts) != 3 or not all(isinstance(part, str) and part for part in parts):
            raise PersonaQueryError("the dry run's references have an unexpected shape")
        paths.append(cast(Ref, parts))
    return tuple(paths)


class PersonaSession:
    def __init__(
        self,
        project: str,
        token: str,
        client: httpx.Client,
        max_bytes_billed: int = MAX_BYTES_BILLED,
    ) -> None:
        self._url = ENDPOINT.format(project=quote(project, safe=""))
        self._max_bytes_billed = max_bytes_billed
        # httpx.Headers masks the token in its repr, so tracebacks do not show it.
        self._headers = httpx.Headers({"Authorization": f"Bearer {token}"})
        self._client = client

    def query(
        self,
        sql: str,
        *,
        parameters: Mapping[str, Any] | None = None,
        labels: Mapping[str, str] | None = None,
        max_bytes_billed: int | None = None,
        timeout_ms: int | None = None,
    ) -> Answer:
        """Run under the byte cap. Labels force a job, as a job-less answer carries none."""
        cap = self._max_bytes_billed if max_bytes_billed is None else max_bytes_billed
        if (
            isinstance(cap, bool)
            or not isinstance(cap, int)
            or not 0 < cap <= self._max_bytes_billed
        ):
            raise PersonaQueryError(
                "a query's byte cap must be above zero and within the session's"
            )
        body: dict[str, Any] = {
            "query": sql,
            "useLegacySql": False,
            "useQueryCache": False,
            "maximumBytesBilled": str(cap),
            "timeoutMs": QUERY_TIMEOUT_MS if timeout_ms is None else timeout_ms,
        }
        if timeout_ms is not None:
            body["jobTimeoutMs"] = str(timeout_ms)
        if parameters:
            body["parameterMode"] = "NAMED"
            body["queryParameters"] = query_parameters(parameters)
        if labels is not None:
            body["labels"] = dict(labels)
            body["jobCreationMode"] = "JOB_CREATION_REQUIRED"
        response = self._client.post(self._url, json=body, headers=self._headers)
        if response.status_code != httpx.codes.OK:
            reason = _reason(response)
            raise PersonaQueryError(
                f"BigQuery refused the query: HTTP {response.status_code}, reason {reason}",
                status=response.status_code,
                reason=reason,
            )
        answer = response.json()
        if not answer.get("jobComplete"):
            raise PersonaQueryError(
                "the query did not finish within its timeout", reason=UNFINISHED
            )
        if answer.get("pageToken"):
            raise PersonaQueryError("the answer runs past one page, more than a persona test reads")
        rows = [tuple(cell.get("v") for cell in row["f"]) for row in answer.get("rows", [])]
        fields = answer.get("schema", {}).get("fields", [])
        types = tuple(str(f.get("type", "")) for f in fields)
        billed = answer.get("totalBytesBilled")
        reference = answer.get("jobReference")
        job = (
            {k: str(v) for k, v in reference.items() if k in ("projectId", "location", "jobId")}
            if isinstance(reference, dict)
            else {}
        )
        processed = int(answer.get("totalBytesProcessed", "0"))
        names = tuple(str(f.get("name", "")) for f in fields)
        billed_bytes = None if billed is None else int(billed)
        return Answer(rows, processed, types, billed_bytes, job, names, _ended(answer))

    def dry_run(
        self,
        sql: str,
        *,
        labels: Mapping[str, str] | None = None,
        max_bytes_billed: int | None = None,
    ) -> DryRun:
        cap = self._max_bytes_billed if max_bytes_billed is None else max_bytes_billed
        if (
            isinstance(cap, bool)
            or not isinstance(cap, int)
            or not 0 < cap <= self._max_bytes_billed
        ):
            raise PersonaQueryError(
                "a query's byte cap must be above zero and within the session's"
            )
        configuration: dict[str, Any] = {
            "dryRun": True,
            "query": {
                "query": sql,
                "useLegacySql": False,
                "useQueryCache": False,
                "maximumBytesBilled": str(cap),
            },
        }
        if labels is not None:
            configuration["labels"] = dict(labels)
        url = self._url.removesuffix("/queries") + "/jobs"
        response = self._client.post(
            url, json={"configuration": configuration}, headers=self._headers
        )
        if response.status_code != httpx.codes.OK:
            reason = _reason(response)
            raise PersonaQueryError(
                f"BigQuery refused the dry run: HTTP {response.status_code}, reason {reason}",
                status=response.status_code,
                reason=reason,
            )
        try:
            answer = response.json()
        except ValueError:
            raise PersonaQueryError("BigQuery answered the dry run with no JSON") from None
        statistics = (answer.get("statistics") or {}) if isinstance(answer, dict) else None
        query = statistics.get("query") if isinstance(statistics, dict) else None
        if not isinstance(query, dict):
            raise PersonaQueryError("the dry run's answer has an unexpected shape")
        statement = query.get("statementType")
        user = answer.get("user_email")
        return DryRun(
            _paths(query.get("referencedTables"), "tableId"),
            _paths(query.get("referencedLogicalViews"), "tableId"),
            _paths(query.get("referencedRoutines"), "routineId"),
            statement if isinstance(statement, str) else None,
            user if isinstance(user, str) else None,
            _count(query.get("referencedPropertyGraphs")),
        )

    def _get(self, path: str) -> dict[str, Any]:
        url = self._url.removesuffix("/queries") + path
        response = self._client.get(url, headers=self._headers)
        if response.status_code != httpx.codes.OK:
            reason = _reason(response)
            raise PersonaQueryError(
                f"BigQuery refused the metadata read: HTTP {response.status_code}, reason {reason}",
                status=response.status_code,
                reason=reason,
            )
        answer = response.json()
        if not isinstance(answer, dict):
            raise PersonaQueryError("BigQuery answered the metadata read in an unexpected shape")
        return answer

    def job_labels(self, job: str, location: str) -> dict[str, str]:
        answer = self._get(f"/jobs/{quote(job, safe='')}?location={quote(location, safe='')}")
        labels = (answer.get("configuration") or {}).get("labels") or {}
        if not isinstance(labels, dict):
            raise PersonaQueryError("the job's labels have an unexpected shape")
        return {str(k): str(v) for k, v in labels.items()}

    def tables(self, dataset: str) -> list[tuple[str, str]]:
        answer = self._get(f"/datasets/{quote(dataset, safe='')}/tables?maxResults={LISTED}")
        if answer.get("nextPageToken"):
            raise PersonaQueryError("the dataset's listing runs past one page")
        try:
            return [
                (str(t["tableReference"]["tableId"]), str(t.get("type", "")))
                for t in answer.get("tables", [])
            ]
        except (KeyError, TypeError):
            raise PersonaQueryError("the dataset's listing has an unexpected shape") from None

    def table(self, dataset: str, table: str) -> tuple[str, list[tuple[str, str]], str | None]:
        answer = self._get(f"/datasets/{quote(dataset, safe='')}/tables/{quote(table, safe='')}")
        try:
            fields = answer.get("schema", {}).get("fields", [])
            columns = [(str(f["name"]), str(f["type"])) for f in fields]
            view = answer.get("view")
            stored = str(view["query"]) if isinstance(view, dict) else None
            return str(answer.get("type", "")), columns, stored
        except (KeyError, TypeError):
            raise PersonaQueryError("the table's metadata has an unexpected shape") from None


def _ended(answer: Mapping[str, Any]) -> datetime | None:
    value = answer.get("endTime")
    if not isinstance(value, str) or not value.isascii() or not value.isdigit() or not int(value):
        return None
    try:
        return datetime.fromtimestamp(int(value) / 1000, UTC)
    except (OverflowError, OSError, ValueError):
        return None


def _reason(response: httpx.Response) -> str | None:
    """BigQuery's first error reason, such as `accessDenied`; never its message."""
    try:
        errors = response.json()["error"]["errors"]
        reason = errors[0]["reason"]
    except (ValueError, KeyError, IndexError, TypeError):
        return None
    return reason if isinstance(reason, str) else None
