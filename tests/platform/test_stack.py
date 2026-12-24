"""The container stack: its compose file checked offline, and its database checked live."""

import hashlib
import hmac
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
from pathlib import Path
from typing import Any

import psycopg
import pytest

from workflow.erp import identities, odoo

COMPOSE = Path(__file__).resolve().parents[2] / "platform/stack/compose.yaml"
DOCKER = shutil.which("docker")


def compose_available() -> bool:
    if DOCKER is None:
        return False
    probe = [DOCKER, "compose", "version"]
    return subprocess.run(probe, capture_output=True, check=False).returncode == 0


pytestmark = pytest.mark.skipif(not compose_available(), reason="no Docker compose CLI")


def compose(*args: str, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    assert DOCKER is not None
    return subprocess.run(
        [DOCKER, "compose", *args],
        capture_output=True,
        text=True,
        check=False,
        env=env,
    )


def stack_env(**extra: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("LEDGER_LAB_DB_", "COMPOSE_"))}
    return env | extra


def resolved(*profiles: str) -> dict[str, Any]:
    # Made per run, so no credential is written down.
    env = stack_env(
        LEDGER_LAB_DB_PASSWORD=secrets.token_hex(16),
        LEDGER_LAB_ERP_MASTER_PASSWORD=secrets.token_hex(16),
    )
    flags = [arg for p in profiles for arg in ("--profile", p)]
    result = compose("-f", str(COMPOSE), *flags, "config", "--format", "json", env=env)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def planned_databases(config: dict[str, Any]) -> list[str]:
    return config["services"]["db"]["environment"]["LEDGER_LAB_DATABASES"].split()


def test_the_shared_database_is_the_only_service_without_a_profile() -> None:
    assert list(resolved()["services"]) == ["db"]


def test_every_other_service_starts_only_under_the_profile_its_name_begins_with() -> None:
    services = resolved("*")["services"]
    for name, service in services.items():
        if name != "db":
            (profile,) = service.get("profiles", [None])
            assert name == profile or name.startswith(f"{profile}-"), name


def test_every_published_port_is_bound_to_loopback() -> None:
    published = [p for s in resolved("*")["services"].values() for p in s.get("ports", [])]
    assert published
    assert all(port["host_ip"] == "127.0.0.1" for port in published)


def test_the_database_is_health_checked_over_tcp_and_bound_to_loopback() -> None:
    db = resolved()["services"]["db"]
    # Over TCP: a socket check would pass before the init scripts create the databases.
    check = " ".join(db["healthcheck"]["test"])
    assert "pg_isready" in check
    assert "-h 127.0.0.1" in check
    assert all(port["host_ip"] == "127.0.0.1" for port in db["ports"])


def test_the_stack_declares_one_database_per_planned_service() -> None:
    names = planned_databases(resolved())
    assert names
    assert len(names) == len(set(names))
    assert all(re.fullmatch(r"[a-z][a-z0-9_]*", name) for name in names), names


def test_the_stack_refuses_to_start_without_a_password_from_the_environment() -> None:
    env = stack_env(LEDGER_LAB_ERP_MASTER_PASSWORD=secrets.token_hex(16))
    result = compose("-f", str(COMPOSE), "config", env=env)
    assert result.returncode != 0
    assert "required variable LEDGER_LAB_DB_PASSWORD" in result.stderr


@pytest.mark.stack
def test_the_running_server_holds_one_database_per_planned_service() -> None:
    env = dict(os.environ)
    if "COMPOSE_PROJECT_NAME" not in env:
        pytest.fail("run the live stack test through `make stack-test`")
    config = compose("config", "--format", "json", env=env)
    assert config.returncode == 0, config.stderr
    planned = planned_databases(json.loads(config.stdout))

    published = compose("port", "db", "5432", env=env)
    assert published.returncode == 0, published.stderr
    host, _, port = published.stdout.strip().rpartition(":")
    assert host == "127.0.0.1"
    with socket.create_connection((host, int(port)), timeout=5):
        pass

    query = "SELECT datname FROM pg_database WHERE NOT datistemplate ORDER BY datname"
    client = 'PGPASSWORD="$POSTGRES_PASSWORD" psql -h db -U "$POSTGRES_USER" -d postgres -Atc "$0"'
    listed = compose("run", "--rm", "--no-deps", "-T", "db", "sh", "-c", client, query, env=env)
    assert listed.returncode == 0, listed.stderr
    present = set(listed.stdout.split())
    assert [name for name in planned if name not in present] == []


@pytest.mark.stack
def test_the_env_file_alone_reaches_the_database_and_the_erp() -> None:
    with psycopg.connect() as db:
        assert db.info.dbname == "workflow_checkpoints"
    assert odoo.admin(odoo.FLEET).uid


LOGIN = "import sys; from workflow.erp import identities; identities.as_persona(sys.argv[1])"


@pytest.mark.stack
@pytest.mark.parametrize(
    "login", sorted({p for d in identities.DATABASES for p in identities.grants(d)})
)
def test_a_users_env_file_logs_in_as_that_user_and_tells_no_other_password(login: str) -> None:
    text = COMPOSE.with_name(f".env.{login}").read_text()
    env = dict(line.split("=", 1) for line in text.splitlines())
    secret = {name for name in env if "PASSWORD" in name}
    assert secret == {identities.variable(login), "PGPASSWORD"}
    admins = odoo.setting("LEDGER_LAB_ERP_ADMIN_PASSWORD")
    guess = hmac.new(admins.encode(), login.encode(), hashlib.sha256).hexdigest()
    assert identities.password(login) not in {guess, admins}
    command = [sys.executable, "-c", LOGIN, login]
    only = {"PATH": os.environ["PATH"], "PYTHONPATH": str(COMPOSE.parents[2])}
    subprocess.run(command, env=only | env, check=True)  # noqa: S603
