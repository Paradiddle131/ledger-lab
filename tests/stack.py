"""A per-test schema on this checkout's stack database, for tests marked `stack`."""

import os
import shutil
import subprocess
import uuid
from collections.abc import Iterator
from contextlib import contextmanager

import psycopg
import pytest
import yaml
from psycopg import sql


def compose(*args: str) -> str:
    docker = shutil.which("docker")
    assert docker is not None, "the stack tests need the Docker CLI"
    done = subprocess.run(
        [docker, "compose", *args], capture_output=True, text=True, check=False, env=os.environ
    )
    assert done.returncode == 0, done.stderr
    return done.stdout.strip()


@contextmanager
def stack_database(monkeypatch: pytest.MonkeyPatch, database: str) -> Iterator[str]:
    """Points libpq's variables at `database` in a new schema, dropped afterwards."""
    if "COMPOSE_PROJECT_NAME" not in os.environ:
        pytest.fail("run the stack tests through `make stack-test`")
    environment = yaml.safe_load(compose("config", "--format", "json"))["services"]["db"]
    host, _, port = compose("port", "db", "5432").rpartition(":")
    schema = f"test_{uuid.uuid4().hex}"
    for name, value in {
        "PGHOST": host,
        "PGPORT": port,
        "PGUSER": environment["environment"]["POSTGRES_USER"],
        "PGPASSWORD": environment["environment"]["POSTGRES_PASSWORD"],
        "PGDATABASE": database,
    }.items():
        monkeypatch.setenv(name, value)
    with psycopg.connect(autocommit=True) as admin:
        admin.execute(sql.SQL("create schema {}").format(sql.Identifier(schema)))
    monkeypatch.setenv("PGOPTIONS", f"-c search_path={schema}")
    try:
        yield schema
    finally:
        monkeypatch.delenv("PGOPTIONS")
        with psycopg.connect(autocommit=True) as admin:
            admin.execute(
                sql.SQL("drop schema if exists {} cascade").format(sql.Identifier(schema))
            )
