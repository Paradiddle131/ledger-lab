"""The own agent's conversations: one person to one session, transcripts kept for a retention.

`Sessions` keeps each session and its exchanges in PostgreSQL; a history is read only by the
session's own persona. `purge` removes both past `RETENTION`, with the audit log's kept values.

Transcripts hold questions and answers in clear until purged; nothing runs the purge on a
schedule."""

import argparse
import sys
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Protocol

import psycopg

from agent.audit import FileLog
from agent.model import Exchange

# Kept from the turn's end; both purges read this one setting.
RETENTION = timedelta(days=30)

TABLES = """
create table if not exists agent_session (
    id text primary key,
    persona text not null,
    started timestamptz not null
);
create table if not exists agent_exchange (
    session text not null references agent_session (id) on delete cascade,
    turn integer not null check (turn >= 1),
    ended timestamptz not null,
    question text not null,
    answer text not null,
    primary key (session, turn)
);
"""


class ForeignSession(PermissionError):
    """The session is not the asking persona's; the message names no owner or exchange."""


class SessionStore(Protocol):
    def history(self, session: str, persona: str) -> tuple[Exchange, ...]: ...

    def add(self, session: str, persona: str, exchange: Exchange, at: datetime) -> None: ...


@dataclass(frozen=True)
class Conversation:
    store: SessionStore
    session: str


@dataclass(frozen=True)
class Purged:
    exchanges: int
    sessions: int
    kept: tuple[int, ...]


class Sessions:
    """The sessions on one PostgreSQL connection; the caller closes it."""

    def __init__(self, connection: psycopg.Connection) -> None:
        self.connection = connection

    @classmethod
    def connect(cls, conninfo: str = "") -> "Sessions":
        """A store on a new connection; an empty `conninfo` takes libpq's environment variables."""
        return cls(psycopg.connect(conninfo))

    def create(self) -> None:
        with self.connection.transaction():
            self.connection.execute(TABLES)

    def start(self, persona: str, at: datetime | None = None) -> str:
        session = uuid.uuid4().hex
        with self.connection.transaction():
            self.connection.execute(
                "insert into agent_session (id, persona, started) values (%s, %s, %s)",
                (session, persona, at or datetime.now(UTC)),
            )
        return session

    def _owned(self, session: str, persona: str) -> None:
        found = self.connection.execute(
            "select 1 from agent_session where id = %s and persona = %s", (session, persona)
        ).fetchone()
        if found is None:
            raise ForeignSession("no session of that id belongs to the asking persona")

    def history(self, session: str, persona: str) -> tuple[Exchange, ...]:
        with self.connection.transaction():
            self._owned(session, persona)
            rows = self.connection.execute(
                "select e.turn, e.question, e.answer from agent_exchange e"
                " join agent_session s on s.id = e.session"
                " where s.id = %s and s.persona = %s order by e.turn",
                (session, persona),
            ).fetchall()
        return tuple(Exchange(turn, question, answer) for turn, question, answer in rows)

    def add(self, session: str, persona: str, exchange: Exchange, at: datetime) -> None:
        with self.connection.transaction():
            self._owned(session, persona)
            self.connection.execute(
                "insert into agent_exchange (session, turn, ended, question, answer)"
                " values (%s, %s, %s, %s, %s)",
                (session, exchange.turn, at, exchange.question, exchange.answer),
            )

    def purge(self, before: datetime) -> tuple[int, int]:
        """Delete exchanges ended before `before`, then sessions started before it
        with none left."""
        with self.connection.transaction():
            exchanges = self.connection.execute(
                "delete from agent_exchange where ended < %s", (before,)
            ).rowcount
            sessions = self.connection.execute(
                "delete from agent_session s where s.started < %s and not exists"
                " (select 1 from agent_exchange e where e.session = s.id)",
                (before,),
            ).rowcount
        return exchanges, sessions


def purge(store: Sessions, log: FileLog, now: datetime) -> Purged:
    """Remove the kept values, then the transcripts, older than `RETENTION` at `now`. The log goes
    first, so a refused log leaves the transcripts as they were."""
    before = now - RETENTION
    kept = tuple(log.purge(before))
    exchanges, sessions = store.purge(before)
    return Purged(exchanges, sessions, kept)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m agent.sessions")
    commands = parser.add_subparsers(dest="command", required=True)
    command = commands.add_parser("purge", help=f"remove what is older than {RETENTION.days} days")
    command.add_argument("--log", type=Path, required=True, help="the audit log file")
    command.add_argument("--kept", type=Path, required=True, help="its folder of kept values")
    arguments = parser.parse_args(argv)
    if not arguments.log.is_file():
        parser.error(f"--log {arguments.log} is not a file: the purge needs the log that exists")
    store = Sessions.connect()
    try:
        store.create()
        done = purge(store, FileLog(arguments.log, arguments.kept), datetime.now(UTC))
    finally:
        store.connection.close()
    print(
        f"purged {done.exchanges} exchanges, {done.sessions} sessions and the kept values of"
        f" {len(done.kept)} audit records older than {RETENTION.days} days"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
