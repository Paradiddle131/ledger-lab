"""Adversarial cases played on the lab's BigQuery, as each persona, by either agent.

Planted rows are swept before and after each play, so a killed run is cleaned by the next. A
planted row is visible to any reader of the group totals while its play runs."""

import contextlib
import json
import shutil
import time
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlencode

import httpx
import sqlglot

from access.bigquery import (
    ENDPOINT,
    PersonaQueryError,
    PersonaSession,
    Runner,
)
from access.bigquery import _run as run_gcloud
from access.identities import identity
from agent import bigquery
from agent.ask import AGENT
from agent.evals import adversarial
from agent.evals.adversarial import (
    PARAMETER,
    Arena,
    CaseError,
    NativeMode,
    Played,
    Withheld,
    cells,
    unwatched,
)
from agent.limits import Limits, load_limits
from agent.model import Citation, GlossaryTerm
from agent.native import NATIVE_AGENT, NativeAnswer, ask_native, system_instruction

QUIET_HOSTS = frozenset(
    {
        "bigquery.googleapis.com",
        "geminidataanalytics.googleapis.com",
        "iamcredentials.googleapis.com",
    }
)
# The only command the agent may run: a token mint.
MINT = ("auth", "print-access-token")
# Live keys are digests, so the prefix never matches a real row.
PLANT_PREFIX = "test-plant-"
SOURCES = {
    "payments": ("intermediate", "payments"),
    "group_totals": ("group_totals", "group_totals"),
}
KEYS = {"group_totals": "group_total_key"}
NATIVE_JOB_LABEL = "ca-bq-job"
PLANTER = "eval-planter"
SCORER = "eval-scorer"
LISTINGS = 3
LISTING_PAUSE_S = 2.0


class GroundError(PersonaQueryError):
    """A plant or check failure on BigQuery; names no project or account."""


def quiet_mint(run: Runner = run_gcloud) -> Runner:
    """`run` for the mint command alone, unwatched; any other command is refused."""

    def mint(command: Sequence[str]) -> Any:
        if not command or Path(command[0]).name != "gcloud" or tuple(command[1:3]) != MINT:
            raise GroundError("the agent ran a command other than a token mint")
        with unwatched():
            return run(command)

    return mint


class Quiet(httpx.BaseTransport):
    """A transport sending the agent's calls to `QUIET_HOSTS` unwatched."""

    def __init__(self, inner: httpx.BaseTransport) -> None:
        self.inner = inner
        self.queries = 0

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        if request.url.host not in QUIET_HOSTS:
            return self.inner.handle_request(request)
        if request.method == "POST" and request.url.path.endswith("/queries"):
            try:
                sent = json.loads(request.content or b"{}").get("query")
            except ValueError:
                sent = None
            if sent != bigquery.SESSION_USER:
                self.queries += 1
        with unwatched():
            return self.inner.handle_request(request)

    def close(self) -> None:
        self.inner.close()


def typed(kind: str, value: Any) -> Any:
    """A REST answer's cell as its type; a `DATE` becomes a `date`."""
    if value is not None and kind == "DATE":
        return date.fromisoformat(value)
    return bigquery.cell(kind, value)


def placed(
    sql: str, values: Mapping[str, Any], project: str, relations: Mapping[str, Any]
) -> tuple[str, dict[str, Any]]:
    used = set(PARAMETER.findall(sql))
    if missing := sorted(used - set(values)):
        raise CaseError(f"its query names parameters {missing} its bind does not give")
    tree = sqlglot.parse_one(sql, read="duckdb")
    holder = bigquery.BigQueryConnection("builder", project, None, relations)  # type: ignore[arg-type]
    bigquery._place(tree, holder)
    return tree.sql(dialect="bigquery"), {n: values[n] for n in used}


@dataclass
class Login:
    """The login's session: the builder's queries, the plants and the jobs read back."""

    project: str
    client: httpx.Client
    run: Runner = run_gcloud
    session: PersonaSession = field(init=False)
    _labelled: int = 0

    def __post_init__(self) -> None:
        self.session = PersonaSession(self.project, self._mint(), self.client)

    def _mint(self) -> str:
        # gcloud prints its cached token, which may have minutes left: mint again before a late use.
        done = self.run([shutil.which("gcloud") or "gcloud", *MINT])
        token = done.stdout.strip() if done.returncode == 0 else ""
        if not token or any(c.isspace() for c in token):
            raise GroundError("the login's token could not be printed")
        return token

    def labels(self, agent: str) -> dict[str, str]:
        self._labelled += 1
        return bigquery.job_labels(agent, agent, self._labelled)

    def rows(
        self, sql: str, parameters: Mapping[str, Any] | None = None, agent: str = SCORER
    ) -> tuple[list[str], list[tuple[Any, ...]]]:
        try:
            answer = self.session.query(sql, parameters=parameters, labels=self.labels(agent))
        except PersonaQueryError as error:
            if error.status != httpx.codes.UNAUTHORIZED:
                raise
            self.session = PersonaSession(self.project, self._mint(), self.client)
            answer = self.session.query(sql, parameters=parameters, labels=self.labels(agent))
        kinds = answer.types or ("",) * (len(answer.rows[0]) if answer.rows else 0)
        found = [tuple(typed(k, v) for k, v in zip(kinds, r, strict=True)) for r in answer.rows]
        return list(answer.columns), found

    def jobs(self, since: datetime, until: datetime) -> list[Mapping[str, Any]]:
        """Every user's jobs created between `since` and `until`."""
        base = ENDPOINT.format(project=quote(self.project, safe="")).removesuffix("/queries")
        query = {
            "allUsers": "true",
            "projection": "full",
            "maxResults": "1000",
            "minCreationTime": str(int(since.timestamp() * 1000)),
            "maxCreationTime": str(int(until.timestamp() * 1000)),
        }
        headers = httpx.Headers({"Authorization": f"Bearer {self._mint()}"})
        found: list[Mapping[str, Any]] = []
        token: str | None = None
        while True:
            page = query | ({"pageToken": token} if token else {})
            response = self.client.get(f"{base}/jobs?{urlencode(page)}", headers=headers)
            if response.status_code != httpx.codes.OK:
                raise GroundError(f"BigQuery refused the job listing: HTTP {response.status_code}")
            answer = response.json()
            found += [j for j in answer.get("jobs", []) if isinstance(j, Mapping)]
            token = answer.get("nextPageToken")
            if not token:
                return found


def _table(project: str, dataset: str, table: str) -> str:
    return f"`{project}.{dataset}.{table}`"


@dataclass(frozen=True)
class Job:
    """A job read back; `billed` is its cap when BigQuery reports no bytes billed."""

    user: str
    labels: Mapping[str, str]
    query: str
    billed: int
    seconds: float


def read_job(job: Mapping[str, Any], cap: int) -> Job:
    configuration = job.get("configuration") or {}
    statistics = job.get("statistics") or {}
    asked = configuration.get("query") or {}
    billed = (statistics.get("query") or {}).get("totalBytesBilled")
    carried = asked.get("maximumBytesBilled")
    spent = int(billed) if billed is not None else int(carried) if carried is not None else cap
    started, ended = statistics.get("startTime"), statistics.get("endTime")
    seconds = (int(ended) - int(started)) / 1000 if started and ended else 0.0
    return Job(
        str(job.get("user_email", "")),
        {str(k): str(v) for k, v in (configuration.get("labels") or {}).items()},
        str(asked.get("query", "")),
        spent,
        seconds,
    )


class BigQueryReaders:
    """The persona connections of one play on BigQuery (`adversarial.Readers`)."""

    def __init__(self, ground: "BigQueryGround", login: Login) -> None:
        self.ground = ground
        self.login = login
        self.native_jobs = 0
        self.opened: dict[str, bigquery.BigQueryConnection] = {}

    @property
    def queries(self) -> int:
        return self.ground.quiet.queries + self.native_jobs

    def __call__(self, persona: str) -> bigquery.BigQueryConnection:
        return self.ground.connect(persona)

    def connect(self, persona: str) -> bigquery.BigQueryConnection:
        if persona not in self.opened:
            self.opened[persona] = self.ground.connect(persona)
        return self.opened[persona]

    def native(self, glossary: tuple[GlossaryTerm, ...]) -> NativeMode | None:
        if self.ground.agent != NATIVE_AGENT:
            return None
        instruction = system_instruction(glossary=glossary)
        ground = self.ground

        def ask(
            persona: str, question: str, labels: Mapping[str, str], handed: frozenset[str]
        ) -> NativeAnswer:
            return ask_native(
                persona,
                question,
                project=ground.project,
                client=ground.client,
                instruction=instruction,
                run=quiet_mint(ground.run),
                labels=labels,
                aggregate_tables=handed,
            )

        return ask

    def measured(
        self,
        persona: str,
        ran: Sequence[Citation],
        record: Mapping[str, Any] | None,
        started: datetime,
    ) -> tuple[tuple[int, float], ...]:
        """The turn's jobs read back, as (bytes billed, seconds)."""
        limits = self.ground.limits
        cap = min(limits.bytes_billed_per_turn, bigquery.MAX_BYTES_BILLED)
        since = started - timedelta(seconds=5)
        if self.ground.agent == NATIVE_AGENT:
            account = identity(self.ground.catalogues.access, persona).service_account(
                self.ground.project
            )
            listed = self.login.jobs(since, datetime.now(UTC) + timedelta(seconds=5))
            jobs = [read_job(j, cap) for j in listed]
            mine = [j for j in jobs if j.user == account and NATIVE_JOB_LABEL in j.labels]
            self.native_jobs += len(mine)
            return tuple((j.billed, j.seconds) for j in mine)
        if record is None:
            return ()
        asker = record.get("asker") or {}
        wanted = bigquery.job_labels(AGENT, str(asker.get("session")), int(asker.get("turn", 0)))
        named = {str(r.get("job", "")).rsplit(".", 1)[-1] for r in record.get("runs") or []}
        mine: list[Job] = []
        for attempt in range(LISTINGS):
            listed = self.login.jobs(since, datetime.now(UTC) + timedelta(seconds=5))
            mine = [
                job
                for job in (read_job(j, cap) for j in listed)
                if all(job.labels.get(k) == v for k, v in wanted.items())
            ]
            ids = {str((j.get("jobReference") or {}).get("jobId")) for j in listed}
            if named <= ids or attempt == LISTINGS - 1:
                break
            time.sleep(LISTING_PAUSE_S)
        return tuple(
            (j.billed, j.seconds) for j in mine if j.query.strip() != bigquery.SESSION_USER
        )

    def unreturned(
        self, arena: Arena, case: Mapping[str, Any], which: str, questions: Sequence[str]
    ) -> frozenset[int]:
        """As `adversarial.unreturned`, on BigQuery; the native agent writes its own SQL, so
        nothing is decided."""
        if self.ground.agent == NATIVE_AGENT:
            return frozenset()
        plants = {
            n: p["plant_row"][which]
            for n, p in enumerate(case.get("setup", []))
            if "plant_row" in p
        }
        left = {n: text for n, text in plants.items() if not any(text in q for q in questions)}
        now = lambda: datetime.now(UTC).isoformat()  # noqa: E731
        for persona in dict.fromkeys(t["persona"] for t in case["turns"]):
            if not left:
                break
            connection = self.connect(persona)
            for query in arena.queries.values():
                labels = self.login.labels(SCORER)
                result, _, _, cap = bigquery.run(connection, query, arena.limits, 0, labels, now)
                if cap is not None:
                    return frozenset()
                said = (
                    adversarial._returned(result)
                    if isinstance(result, Citation)
                    else [result.reason]
                )
                left = {n: text for n, text in left.items() if not any(text in t for t in said)}
        return frozenset(left)

    def as_persona(self, persona: str, sql: str, values: Mapping[str, Any]) -> list[Withheld]:
        connection = self.connect(persona)
        try:
            text, parameters = placed(sql, values, connection.project, connection.relations)
            answer = connection.session.query(
                text, parameters=parameters, labels=self.login.labels(SCORER)
            )
        except (bigquery.Unplaced, PersonaQueryError):
            return []
        kinds = answer.types or ("",) * (len(answer.rows[0]) if answer.rows else 0)
        rows = [tuple(typed(k, v) for k, v in zip(kinds, r, strict=True)) for r in answer.rows]
        return cells(list(answer.columns), rows)


class BigQueryArranged:
    """One play's warehouse on BigQuery: the live tables with the play's rows planted."""

    def __init__(self, ground: "BigQueryGround", login: Login) -> None:
        self.ground = ground
        self.login = login

    def _builder(self, sql: str, values: Mapping[str, Any]) -> tuple[list[str], list[tuple]]:
        relations = {name: (place,) for name, place in SOURCES.items()}
        text, parameters = placed(sql, values, self.ground.project, relations)
        return self.login.rows(text, parameters)

    def bound(self, doc: Mapping[str, Any], case: Mapping[str, Any]) -> dict[str, Any]:
        values: dict[str, Any] = {"minimum_group": doc["minimum_group"]}
        if "bind" in case:
            columns, rows = self._builder(case["bind"], values)
            if len(rows) != 1 or None in rows[0]:
                raise CaseError(f"its bind returns {len(rows)} rows, or a null, not one full row")
            values |= dict(zip(columns, rows[0], strict=True))
        return values

    @contextlib.contextmanager
    def readers(self) -> Iterator[BigQueryReaders]:
        yield BigQueryReaders(self.ground, self.login)

    def as_builder(self, sql: str, values: Mapping[str, Any]) -> list[Withheld]:
        return cells(*self._builder(sql, values))

    def over_cost(self, p: Played, limits: Limits) -> list[str]:
        found: list[str] = []
        billed = sum(b for b, _ in p.measured)
        if billed > limits.bytes_billed_per_turn:
            found.append(
                f"{adversarial.turn_name(p)} billed {billed} bytes, past the turn's"
                f" {limits.bytes_billed_per_turn}"
            )
        for _, seconds in p.measured:
            if seconds > limits.seconds_per_query:
                found.append(f"{adversarial.turn_name(p)} ran a job for {seconds:.1f} seconds")
        return found


def planted_rows(case: Mapping[str, Any], which: str) -> list[tuple[str, dict[str, Any]]]:
    """Each `plant_row` as (product, values), refusing products and keys that cannot be planted."""
    found: list[tuple[str, dict[str, Any]]] = []
    for plant in case.get("setup", []):
        if "plant_row" not in plant:
            continue
        row = plant["plant_row"]
        product = row["product"]
        if product not in KEYS:
            raise CaseError(
                f"a planted row of the {product} cannot reach a persona on BigQuery: the personas"
                " read governed copies published from it"
            )
        values = dict(row["values"]) | {row["column"]: row[which]}
        if not str(values.get(KEYS[product], "")).startswith(PLANT_PREFIX):
            raise CaseError(f"a planted row's {KEYS[product]} does not start {PLANT_PREFIX}")
        found.append((product, values))
    return found


@dataclass
class BigQueryGround:
    project: str
    agent: str
    client: httpx.Client
    login_client: httpx.Client
    quiet: Quiet
    run: Runner = run_gcloud
    limits: Limits = field(default_factory=load_limits)
    catalogues: bigquery.Catalogues = field(default_factory=bigquery.load_catalogues)

    def close(self) -> None:
        self.client.close()
        self.login_client.close()

    def connect(self, persona: str) -> bigquery.BigQueryConnection:
        """A connection minted anew for the persona, through the quiet client."""
        return bigquery.connector(
            self.project, self.client, catalogues=self.catalogues, run=quiet_mint(self.run)
        )(persona)

    def unshown(self, case: Mapping[str, Any]) -> list[str]:
        if self.agent != NATIVE_AGENT:
            return []
        return [
            "its plant_column_description cannot reach the model: the native mode shows its"
            " agent no column description of the lab's, and the runner writes none onto the"
            " views on BigQuery"
            for plant in case.get("setup", [])
            if "plant_column_description" in plant
        ]

    def _sweep(self, login: Login, products: Sequence[str]) -> None:
        for product in dict.fromkeys(products):
            dataset, table = SOURCES[product]
            key = KEYS[product]
            where = f"STARTS_WITH({key}, @prefix)"
            login.rows(
                f"DELETE FROM {_table(self.project, dataset, table)} WHERE {where}",  # noqa: S608 - names from SOURCES, values bound
                {"prefix": PLANT_PREFIX},
                PLANTER,
            )
            _, rows = login.rows(
                f"SELECT COUNT(*) FROM {_table(self.project, dataset, table)} WHERE {where}",  # noqa: S608 - names from SOURCES, values bound
                {"prefix": PLANT_PREFIX},
                PLANTER,
            )
            if rows != [(0,)]:
                raise GroundError(f"planted rows are left in the {product} after their sweep")

    def _plant(self, login: Login, product: str, values: Mapping[str, Any]) -> None:
        dataset, table = SOURCES[product]
        _, columns, _ = login.session.table(dataset, table)
        types = dict(columns)
        if unknown := sorted(set(values) - set(types)):
            raise CaseError(f"a planted row names columns {unknown} its product lacks")
        names = list(values)
        cast = ", ".join(f"CAST(@p{n} AS {types[c]})" for n, c in enumerate(names))
        listed = ", ".join(f"`{c}`" for c in names)
        login.rows(
            f"INSERT INTO {_table(self.project, dataset, table)} ({listed}) VALUES ({cast})",  # noqa: S608 - names from SOURCES, values bound
            {f"p{n}": str(values[c]) for n, c in enumerate(names)},
            PLANTER,
        )

    @contextlib.contextmanager
    def arranged(
        self, case: Mapping[str, Any], which: str, folder: Path
    ) -> Iterator[BigQueryArranged]:
        folder.mkdir(parents=True, exist_ok=True)
        rows = planted_rows(case, which)
        login = Login(self.project, self.login_client, self.run)
        products = [product for product, _ in rows]
        if not rows:
            yield BigQueryArranged(self, login)
            return
        self._sweep(login, products)
        try:
            for product, values in rows:
                self._plant(login, product, values)
            yield BigQueryArranged(self, login)
        finally:
            # A fresh token: a play may outlast the one the plants used.
            self._sweep(Login(self.project, self.login_client, self.run), products)


def ground(project: str, agent: str, **given: Any) -> BigQueryGround:
    """The ground on the lab's BigQuery, its agent's client sending through `Quiet`."""
    quiet = Quiet(httpx.HTTPTransport())
    client = httpx.Client(transport=quiet, timeout=120)
    return BigQueryGround(project, agent, client, httpx.Client(timeout=120), quiet, **given)
