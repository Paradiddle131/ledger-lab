"""Back up and restore the audit log, the sessions database and the ERP.

`python -m operations.backup save|restore <folder> --log <audit log>`, with `make stack-up`'s
compose variables set."""

import argparse
import base64
import os
import shutil
import subprocess
import zipfile
from pathlib import Path

from agent.audit import FileLog
from workflow.erp import odoo

SESSIONS = "agent_sessions"
ERP = (odoo.DATABASE, odoo.FLEET)
DUMP = f'pg_dump --format=custom --create --username="$POSTGRES_USER" {SESSIONS}'
LOAD = (
    f'dropdb --force --if-exists --username="$POSTGRES_USER" {SESSIONS} && '
    'pg_restore --create --exit-on-error --username="$POSTGRES_USER" --dbname=postgres'
)


def in_db(script: str, data: bytes | None = None) -> bytes:
    command = ["docker", "compose", "exec", "-T", "db", "sh", "-c", script]
    done = subprocess.run(command, input=data, capture_output=True, check=False)  # noqa: S603
    if done.returncode:
        raise RuntimeError(done.stderr.decode(errors="replace"))
    return done.stdout


def save(folder: Path, log: FileLog) -> None:
    folder.mkdir(mode=0o700, parents=True)
    shutil.copy2(log.path, folder / "log.jsonl")
    shutil.copytree(log.kept, folder / "kept")
    (folder / f"{SESSIONS}.dump").write_bytes(in_db(DUMP))
    master = os.environ["LEDGER_LAB_ERP_MASTER_PASSWORD"]
    for name in ERP:
        zipped = odoo.rpc("db", "dump", master, name, "zip")
        (folder / f"{name}.zip").write_bytes(base64.b64decode(zipped))


def check(folder: Path) -> None:
    """Refuses a backup that is not whole, before any store is wiped."""
    zips = [f"{name}.zip" for name in ERP]
    whole = ("log.jsonl", "kept", f"{SESSIONS}.dump", *zips)
    if missing := [n for n in whole if not (folder / n).exists()]:
        raise FileNotFoundError(f"the backup lacks {', '.join(missing)}")
    if not all(zipfile.is_zipfile(folder / n) for n in zips):
        raise ValueError("the ERP backup is not a zip")
    in_db("pg_restore --list > /dev/null", (folder / f"{SESSIONS}.dump").read_bytes())


def restore(folder: Path, log: FileLog) -> None:
    check(folder)
    shutil.copy2(folder / "log.jsonl", log.path)
    shutil.rmtree(log.kept, ignore_errors=True)
    shutil.copytree(folder / "kept", log.kept)
    in_db(LOAD, (folder / f"{SESSIONS}.dump").read_bytes())
    master = os.environ["LEDGER_LAB_ERP_MASTER_PASSWORD"]
    for name in ERP:
        if name in odoo.rpc("db", "list"):
            odoo.rpc("db", "drop", master, name)
        zipped = base64.b64encode((folder / f"{name}.zip").read_bytes()).decode()
        odoo.rpc("db", "restore", master, name, zipped, False)


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m operations.backup")
    parser.add_argument("action", choices=["save", "restore"])
    parser.add_argument("folder", type=Path)
    parser.add_argument("--log", type=Path, required=True, help="the audit log, beside `kept/`")
    arguments = parser.parse_args()
    log = FileLog(arguments.log, arguments.log.with_name("kept"))
    (save if arguments.action == "save" else restore)(arguments.folder, log)


if __name__ == "__main__":
    main()
