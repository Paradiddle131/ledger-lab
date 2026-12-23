"""Shared loaders for the catalogues kept as data in the tree, and the persona identities."""

import contextlib
import json
import logging
import os
import shutil
import signal
from collections.abc import Callable, Generator, Iterator
from pathlib import Path
from typing import TYPE_CHECKING, Any

import duckdb
import httpx
import pytest
import yaml
from jsonschema import Draft202012Validator

from access.bigquery import MAX_BYTES_BILLED, PersonaQueryError, PersonaSession, chain, mint
from access.compile import open_persona
from access.identities import identity
from agent.ask import Audit
from agent.audit import FileLog
from semantics import export
from tests import options_check, workers
from tests.models.dbt_build import SAMPLED_SOURCES, git_out

if TYPE_CHECKING:
    from agent.bigquery import BigQueryConnection
    from tests.models.dbt_build import Build

REPO = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def scripted_model(monkeypatch: pytest.MonkeyPatch) -> None:
    """No test calls a model provider unless it sets the model variables."""
    from agent import hosted

    monkeypatch.delenv("LEDGER_LAB_AGENT_MODEL", raising=False)
    monkeypatch.delenv("LEDGER_LAB_ANTHROPIC_KEY", raising=False)
    monkeypatch.setattr(hosted, "listing", lambda model_id, key: None)


def load_checked(data: Path, schema: Path) -> dict[str, Any]:
    doc = yaml.safe_load(data.read_text())
    validator = Draft202012Validator(json.loads(schema.read_text()))
    errors = [
        f"{'/'.join(map(str, e.absolute_path)) or '<root>'}: {e.message}"
        for e in validator.iter_errors(doc)
    ]
    assert errors == [], f"{data.relative_to(REPO)} breaks {schema.relative_to(REPO)}"
    return doc


# Set by `make landed`: a landed test that skips fails instead.
LANDED_GATE = "LEDGER_LAB_LANDED_GATE"


def landed_file(name: str) -> Path:
    """Path of a landed file; skips the test when it is not landed."""
    from ingest.fetch import landing_path

    path = landing_path() / name
    if not path.exists():
        pytest.skip(f"{name} is not landed")
    return path


@pytest.fixture(scope="session")
def build(pytestconfig: pytest.Config, tmp_path_factory: pytest.TempPathFactory) -> "Build":
    from tests.models.dbt_build import built, copied

    folder = tmp_path_factory.mktemp("dbt")
    kept = pytestconfig.getoption("sample_build")
    return copied(kept, folder) if kept else built(folder, "sample")


def load_access() -> dict[str, Any]:
    return load_checked(REPO / "access/personas.yaml", REPO / "access/schema.json")


@pytest.fixture(scope="session")
def access() -> dict[str, Any]:
    return load_access()


@pytest.hookimpl(tryfirst=True, optionalhook=True)
def pytest_xdist_auto_num_workers(config: pytest.Config) -> int | None:
    """Cap `-n auto` by the memory available (`tests/workers.py`)."""
    if workers.count_set(os.environ):
        return None
    return workers.auto_workers(workers.usable_cpus(), workers.available_memory())


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption("--shard", help="k/n: run every nth test from the kth, and list both sets")
    parser.addoption("--sample-build", type=Path, help="copy this sample build, not make one")


def pytest_configure(config: pytest.Config) -> None:
    """Stop runs whose options would select tests a plain run skips (`tests/options_check.py`)."""
    if found := options_check.problems(REPO, config.inipath):
        raise pytest.UsageError("pytest's options: " + "; ".join(found))
    if not config.pluginmanager.is_registered(options_check):
        config.pluginmanager.register(options_check, "tests.options_check")
    if shard := config.getoption("shard"):
        config.pluginmanager.register(Shard(shard))


class Shard:
    def __init__(self, shard: str) -> None:
        self.k, self.n = map(int, shard.split("/"))

    @pytest.hookimpl(trylast=True)
    def pytest_collection_modifyitems(self, items: list[pytest.Item]) -> None:
        everything = [item.nodeid for item in items]
        items[:] = items[self.k :: self.n]
        if os.environ.get("PYTEST_XDIST_WORKER", "gw0") == "gw0":
            Path("all.txt").write_text("".join(f"{i}\n" for i in everything))
            Path("shard.txt").write_text("".join(f"{i.nodeid}\n" for i in items))


LIVE_GCP_MARKERS = ("bucket", "warehouse", "fences", "bigquery_persona", "heads", "catalog")
LIVE_GCP_OPT_IN = "LEDGER_LAB_LIVE_GCP_TESTS"


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """Skip GCP-calling tests unless `LEDGER_LAB_LIVE_GCP_TESTS=1`."""
    if os.environ.get(LIVE_GCP_OPT_IN) == "1":
        return
    skip = pytest.mark.skip(
        reason=f"a live GCP test: runs only with {LIVE_GCP_OPT_IN}=1 (the live make targets set it)"
    )
    for item in items:
        if any(item.get_closest_marker(name) for name in LIVE_GCP_MARKERS):
            item.add_marker(skip)


def pytest_generate_tests(metafunc: pytest.Metafunc) -> None:
    kinds_of = {"persona": {"human", "agent"}, "human": {"human"}, "agent": {"agent"}}
    for name, kinds in kinds_of.items():
        if name in metafunc.fixturenames:
            personas = [p["id"] for p in load_access()["personas"] if p["kind"] in kinds]
            metafunc.parametrize(name, personas)


def load_columns() -> dict[str, Any]:
    return load_checked(REPO / "access/columns.yaml", REPO / "access/columns.schema.json")


@pytest.fixture(scope="session")
def columns() -> dict[str, Any]:
    return load_columns()


@pytest.fixture(scope="session")
def visibility() -> dict[str, Any]:
    return load_checked(REPO / "access/visibility.yaml", REPO / "access/visibility.schema.json")


@pytest.fixture(scope="session")
def glossary() -> dict[str, Any]:
    return export.checked(REPO, export.GLOSSARY)


@pytest.fixture(scope="session")
def controls() -> dict[str, Any]:
    return load_checked(REPO / "controls/catalogue.yaml", REPO / "controls/schema.json")


def load_aggregates() -> dict[str, Any]:
    return load_checked(REPO / "access/aggregates.yaml", REPO / "access/aggregates.schema.json")


@pytest.fixture(scope="session")
def aggregates() -> dict[str, Any]:
    return load_aggregates()


def load_purposes() -> dict[str, Any]:
    return load_checked(REPO / "access/purposes.yaml", REPO / "access/purposes.schema.json")


@pytest.fixture(scope="session")
def purposes() -> dict[str, Any]:
    return load_purposes()


@pytest.fixture(scope="session")
def warehouse(build: "Build") -> Path:
    return build.database


@pytest.fixture
def as_persona(
    access: dict[str, Any],
    columns: dict[str, Any],
    aggregates: dict[str, Any],
    purposes: dict[str, Any],
    warehouse: Path,
    tmp_path: Path,
) -> Iterator[Callable[[str], duckdb.DuckDBPyConnection]]:
    opened: list[duckdb.DuckDBPyConnection] = []
    directories: list[Path] = []

    def act(persona: str) -> duckdb.DuckDBPyConnection:
        directory = tmp_path / f"persona-{len(directories)}"
        directory.mkdir()
        directories.append(directory)
        opened.append(
            open_persona(access, columns, aggregates, purposes, persona, warehouse, directory)
        )
        return opened[-1]

    yield act
    for db in opened:
        db.close()
    for directory in directories:
        shutil.rmtree(directory)


def sample_build_data(build: "Build") -> dict[str, Any]:
    from tests.models.dbt_build import build_data

    return build_data(build.cwd)


@pytest.fixture
def audit(build: "Build", tmp_path: Path) -> Audit:
    log = FileLog(tmp_path / "audit" / "log.jsonl", tmp_path / "audit" / "kept")
    log.path.parent.mkdir()
    return Audit(log, git_out("rev-parse", "HEAD"), sample_build_data(build))


__all__ = ["SAMPLED_SOURCES", "git_out"]


@pytest.fixture
def as_persona_on_bigquery(
    access: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> Iterator[Callable[..., PersonaSession]]:
    """BigQuery mode of `as_persona` (`access/bigquery.py`); its token stays in memory."""
    # Imported here: platform/ is on pytest's path only in this process.
    from gcp_project import lab_project

    with http_logs_held():
        project = lab_project()
        with httpx.Client(timeout=60) as client:

            def act(persona: str, max_bytes_billed: int = MAX_BYTES_BILLED) -> PersonaSession:
                account = identity(access, persona).service_account(project)
                return PersonaSession(
                    project,
                    mint(chain(account, project, os.environ), client),
                    client,
                    max_bytes_billed,
                )

            yield act


@contextlib.contextmanager
def http_logs_held() -> Iterator[None]:
    """Hold httpx and httpcore at WARNING: their request logs name the project."""
    loggers = [logging.getLogger(name) for name in ("httpx", "httpcore")]
    levels = [logger.level for logger in loggers]
    for logger in loggers:
        logger.setLevel(logging.WARNING)
    try:
        yield
    finally:
        for logger, level in zip(loggers, levels, strict=True):
            logger.setLevel(level)


@pytest.fixture
def agent_on_bigquery() -> Iterator[Callable[[str], "BigQueryConnection"]]:
    from gcp_project import lab_project

    from agent.bigquery import connector

    with http_logs_held():
        project = lab_project()
        with httpx.Client(timeout=60) as client:
            yield connector(project, client)


def holds_a_persona_token(item: pytest.Item) -> bool:
    return isinstance(item, pytest.Function) and (
        "as_persona_on_bigquery" in item.fixturenames
        or item.get_closest_marker("bigquery_persona") is not None
    )


def persona_test_id(item: pytest.Item) -> str:
    callspec = getattr(item, "callspec", None)
    return callspec.id if callspec else item.name


@pytest.hookimpl(wrapper=True)
def pytest_runtest_protocol(item: pytest.Item, nextitem: pytest.Item | None) -> Generator[None]:
    """Ctrl-C in a persona-token test ends the run with one line."""
    if not holds_a_persona_token(item):
        return (yield)
    try:
        return (yield)
    except KeyboardInterrupt:
        # A second Ctrl-C is ignored: the run is ending.
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        item.config.stash[PERSONA_INTERRUPTED] = True
        stop = pytest.exit.Exception(
            f"{persona_test_id(item)}: interrupted", returncode=pytest.ExitCode.INTERRUPTED
        )
        raise stop from None


PERSONA_INTERRUPTED = pytest.StashKey[bool]()


@pytest.hookimpl(wrapper=True)
def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> Generator[None]:
    try:
        return (yield)
    except BaseException as error:
        if not session.config.stash.get(PERSONA_INTERRUPTED, False):
            raise
        stop = pytest.exit.Exception(
            f"a persona test's cleanup after the interrupt failed: {type(error).__name__}",
            returncode=pytest.ExitCode.INTERRUPTED,
        )
        raise stop from None


def trusted_failure(error: BaseException) -> bool:
    """Whether an error's text is safe to report."""
    from agent.native import NativeAgentError, OutsideFreeWindow

    return isinstance(
        error, PersonaQueryError | NativeAgentError | OutsideFreeWindow | pytest.fail.Exception
    )


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(
    item: pytest.Item, call: pytest.CallInfo[None]
) -> Generator[None, pytest.TestReport, pytest.TestReport]:
    """One line for a persona-token failure: a traceback's locals name the project and token."""
    report = yield
    if report.skipped and os.environ.get(LANDED_GATE) == "1" and item.get_closest_marker("landed"):
        report.outcome = "failed"
        report.longrepr = f"skipped in the landed gate, which needs every source: {report.longrepr}"
    if holds_a_persona_token(item) and report.failed and call.excinfo:
        error = call.excinfo.value
        said = (
            str(error)
            if trusted_failure(error)
            else f"{type(error).__name__}, its message left out"
        )
        report.longrepr = f"{persona_test_id(item)}: {said}"
    return report
