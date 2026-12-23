"""Audit log records: canonical JSON, digests, the hash chain, seals, bound SQL and the writer.

The chain catches edits, not a rewrite of every later record: `agent/anchor.py` keeps the heads
out of the writer's reach."""

import contextlib
import fcntl
import functools
import hashlib
import json
import os
import re
import secrets
import stat
from collections.abc import Iterable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

import rfc8785
import sqlglot
from jsonschema import Draft202012Validator
from sqlglot import exp
from sqlglot.errors import ParseError
from sqlglot.expressions.core import Expression

GENESIS = "0" * 64
SHA256 = re.compile(r"^[0-9a-f]{64}$")
SALT = re.compile(r"^[A-Za-z0-9_-]{22,}$")
TIME = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(\.[0-9]{1,6})?Z$")
TIME_FIELDS = {"at", "landed_at"}
ALLOWED_NUMBERS = {"0", "1"}
DIALECTS = {"duckdb": "duckdb", "bigquery": "bigquery"}


class ChainBroken(ValueError):
    """A record that breaks the chain, or whose body does not match its digest."""


class LinkBroken(ValueError):
    """An approval whose reference to another record does not hold."""


class UnboundValue(ValueError):
    """SQL that carries a value in clear."""


def canonical(value: Any) -> bytes:
    return rfc8785.dumps(value)


def load_record(line: str) -> dict[str, Any]:
    """One log line as a record; refuses duplicate keys and non-finite numbers."""

    def pairs(items: list[tuple[str, Any]]) -> dict[str, Any]:
        keys = [key for key, _ in items]
        if len(set(keys)) != len(keys):
            raise ChainBroken(f"a duplicate key in {sorted(keys)}")
        return dict(items)

    def constant(name: str) -> Any:
        raise ChainBroken(f"a non-finite number: {name}")

    record = json.loads(line, object_pairs_hook=pairs, parse_constant=constant)
    if not isinstance(record, dict):
        raise ChainBroken("a log line that is not an object")
    return record


def record_digest(record: Mapping[str, Any]) -> str:
    body = {key: value for key, value in record.items() if key != "digest"}
    return hashlib.sha256(canonical(body)).hexdigest()


def new_salt() -> str:
    return secrets.token_urlsafe(32)


def seal(salt: str, value: Any) -> str:
    """SHA-256 of `[salt, value]` in canonical form."""
    if not SALT.match(salt):
        raise ValueError("a salt is at least 22 base64url characters, 128 bits")
    return hashlib.sha256(canonical([salt, value])).hexdigest()


def sealed_result(columns: Sequence[str], rows: Iterable[Sequence[Any]]) -> dict[str, Any]:
    """Rows sorted by canonical form, so a re-run matches in any order."""
    return {"columns": list(columns), "rows": sorted((list(r) for r in rows), key=canonical)}


def instant(text: Any) -> datetime:
    if not isinstance(text, str) or not TIME.match(text):
        raise ChainBroken(f"not an RFC 3339 UTC time: {text!r}")
    try:
        return datetime.fromisoformat(text).astimezone(UTC)
    except ValueError as error:
        raise ChainBroken(f"not a real instant: {text!r}") from error


def check_times(value: Any) -> None:
    if isinstance(value, Mapping):
        for key, item in value.items():
            if key in TIME_FIELDS:
                instant(item)
            else:
                check_times(item)
    elif isinstance(value, list):
        for item in value:
            check_times(item)


def _header(record: Mapping[str, Any], seq: int) -> None:
    for field in ("seq", "prev", "digest", "kind", "at"):
        if field not in record:
            raise ChainBroken(f"record {seq}: no {field}")
    if type(record["seq"]) is not int:
        raise ChainBroken(f"record {seq}: its position is not an integer")
    for field in ("prev", "digest"):
        if not isinstance(record[field], str) or not SHA256.match(record[field]):
            raise ChainBroken(f"record {seq}: {field} is not a SHA-256 in lowercase hex")
    check_times(record)


def verify_chain(records: Iterable[Mapping[str, Any]], prev: str = GENESIS, seq: int = 0) -> str:
    """Check that each record follows `prev` and matches its own digest; return the last digest."""
    for record in records:
        _header(record, seq)
        if record["seq"] != seq:
            raise ChainBroken(f"record {record['seq']}: expected position {seq}")
        if record["prev"] != prev:
            raise ChainBroken(f"record {seq}: prev does not match the digest of the record before")
        if record["digest"] != record_digest(record):
            raise ChainBroken(f"record {seq}: the body does not match its digest")
        prev, seq = record["digest"], seq + 1
    return prev


def verify_links(records: Sequence[Mapping[str, Any]]) -> None:
    """Check each proposal is no copy; each approval against its proposal: earlier, seen, withdrawn
    by its requester alone, not decided before drafted, once (approver identity unchecked); each
    posting against its approval (`_posting`); each outcome against its posting."""
    decided: set[int] = set()
    posted: set[int] = set()
    drafts: set[str] = set()
    for record in records:
        if record["kind"] == "proposal":
            if record["draft"] in drafts:
                raise LinkBroken(f"record {record['seq']}: a copy of an earlier proposal")
            drafts.add(record["draft"])
        if record["kind"] == "posting":
            _posting(records, record, posted)
        if record["kind"] == "outcome":
            _outcome(records, record)
        if record["kind"] != "approval":
            continue
        seq, named = record["seq"], record["proposal"]["seq"]
        if not 0 <= named < seq or named >= len(records):
            raise LinkBroken(f"record {seq}: names no earlier record of the log")
        proposal = records[named]
        if proposal["kind"] != "proposal":
            raise LinkBroken(f"record {seq}: names a record that is not a proposal")
        if proposal["digest"] != record["proposal"]["digest"]:
            raise LinkBroken(f"record {seq}: the proposal's digest does not match")
        if record["seen"] != proposal["draft"]:
            raise LinkBroken(f"record {seq}: the approver did not see the proposal's draft")
        own = record["approver"] == proposal["requester"]["persona"]
        if own != (record["decision"] == "withdrawn"):
            who = "the requester decided their own" if own else "another person withdrew the"
            raise LinkBroken(f"record {seq}: {who} proposal")
        if instant(record["at"]) < instant(proposal["at"]):
            raise LinkBroken(f"record {seq}: decided before the proposal was drafted")
        if named in decided:
            raise LinkBroken(f"record {seq}: a second decision on proposal {named}")
        decided.add(named)


def _posting(
    records: Sequence[Mapping[str, Any]], record: Mapping[str, Any], posted: set[int]
) -> None:
    """An earlier approval of the same entry, posted once; no time is compared, since an
    approval's `at` is its signer's claim."""
    seq, named = record["seq"], record["approval"]["seq"]
    if not 0 <= named < seq or named >= len(records):
        raise LinkBroken(f"record {seq}: names no earlier record of the log")
    approval = records[named]
    if approval["kind"] != "approval" or approval["decision"] != "approved":
        raise LinkBroken(f"record {seq}: names a record that is not an approval")
    if approval["digest"] != record["approval"]["digest"]:
        raise LinkBroken(f"record {seq}: the approval's digest does not match")
    if approval["posting"] != record["entry"]:
        raise LinkBroken(f"record {seq}: posts another entry than the approval names")
    if named in posted:
        raise LinkBroken(f"record {seq}: a second posting of approval {named}")
    posted.add(named)


def _outcome(records: Sequence[Mapping[str, Any]], record: Mapping[str, Any]) -> None:
    seq, named = record["seq"], record["posting"]["seq"]
    if not 0 <= named < seq or records[named]["kind"] != "posting":
        raise LinkBroken(f"record {seq}: names no earlier posting")
    if records[named]["digest"] != record["posting"]["digest"]:
        raise LinkBroken(f"record {seq}: the posting's digest does not match")
    if record["held"] != all(record["checks"].values()):
        raise LinkBroken(f"record {seq}: held does not follow from its checks")


OTHER_STRINGS = (
    exp.National,
    exp.ByteString,
    exp.RawString,
    exp.HexString,
)


def unread(error: Exception) -> UnboundValue:
    """The refusal for SQL that sqlglot could not read, whatever it raised."""
    detail = str(error) if isinstance(error, ParseError) else f"{type(error).__name__}: {error}"
    return UnboundValue(f"the SQL does not parse: {detail}")


def _in_clear(sql: str, dialect: str) -> str | None:
    for tree in sqlglot.parse(sql, read=dialect):
        if tree is None:
            continue
        for literal in tree.find_all(exp.Literal):
            if literal.is_string or literal.this not in ALLOWED_NUMBERS:
                return f"a value in clear: {literal.sql()}"
        for other in tree.find_all(*OTHER_STRINGS):
            return f"a string in clear: {other.sql()}"
    return None


def check_bound(sql: str, engine: str) -> None:
    """Refuse SQL that does not parse or carries a value in clear. Comments are not read, so a
    value in one passes."""
    dialect = DIALECTS[engine]
    try:
        reason = _in_clear(sql, dialect)
    except Exception as error:  # noqa: BLE001 - any failure to read the SQL is a refusal
        raise unread(error) from error
    if reason is not None:
        raise UnboundValue(reason)


def bind(sql: str, engine: str) -> tuple[str, dict[str, Any]]:
    """Rewrite one SQL statement with its values as named parameters."""
    dialect = DIALECTS[engine]
    try:
        trees = [tree for tree in sqlglot.parse(sql, read=dialect) if tree is not None]
    except Exception as error:  # noqa: BLE001 - any failure to read the SQL is a refusal
        raise unread(error) from error
    if len(trees) != 1:
        raise UnboundValue(f"not one statement but {len(trees)}")
    names: dict[tuple[type, Any], str] = {}

    def lift(node: Expression) -> Expression:
        if isinstance(node, OTHER_STRINGS):
            raise UnboundValue(f"a string form the tool does not bind: {node.sql()}")
        if not isinstance(node, exp.Literal):
            return node
        if node.is_string:
            value: Any = node.this
        elif node.this in ALLOWED_NUMBERS:
            return node
        elif re.fullmatch(r"[0-9]+", node.this):
            value = int(node.this)
        else:
            raise UnboundValue(f"a number the tool does not bind: {node.sql()}")
        name = names.setdefault((type(value), value), f"v{len(names) + 1}")
        return exp.Placeholder(this=name)

    try:
        text = trees[0].transform(lift).sql(dialect=dialect)
    except UnboundValue:
        raise
    except Exception as error:  # noqa: BLE001 - any failure to walk the SQL is a refusal
        raise unread(error) from error
    check_bound(text, engine)
    return text, {name: value for (_, value), name in names.items()}


def cell_text(value: Any) -> str | None:
    """A result cell as sealed: None, else `str` of the driver's value."""
    return None if value is None else str(value)


def sealed_paths(record: Mapping[str, Any]) -> set[str]:
    kind = record.get("kind")
    if kind == "answer":
        paths = {"question"} | ({"answer"} if record.get("outcome") != "failed" else set())
        if "generated" in record:
            paths.add("generated")
        for index, run in enumerate(record.get("runs", [])):
            paths.add(f"runs/{index}/result")
            if "parameters" in run.get("query", {}):
                paths.add(f"runs/{index}/query/parameters")
        paths |= {f"lists/{index}/rows" for index in range(len(record.get("lists", [])))}
        return paths
    if kind == "proposal":
        return {"request", "inputs", "draft"}
    if kind == "approval":
        return {"seen"}
    if kind == "posting":
        return set()
    if kind == "outcome":
        return {"measured"}
    raise ValueError("a record of no known kind")


def _at(record: Mapping[str, Any], path: str) -> Any:
    value: Any = record
    for step in path.split("/"):
        value = value[int(step)] if isinstance(value, list) else value[step]
    return value


@functools.cache
def _validator() -> Draft202012Validator:
    schema = json.loads(Path(__file__).with_name("audit.schema.json").read_text(encoding="utf-8"))
    return Draft202012Validator(schema)


class RecordRefused(ValueError):
    """A record the writer will not write; messages name fields, never values."""


def check_record(record: Mapping[str, Any], kept: Mapping[str, tuple[str, Any]]) -> None:
    """Refuse a record that breaks the schema, has a non-instant time, carries SQL in clear, or
    whose kept values do not open their seals."""
    failed = sorted("/".join(map(str, e.absolute_path)) for e in _validator().iter_errors(record))
    if failed:
        raise RecordRefused(f"the record breaks the schema at {failed}")
    try:
        check_times(record)
    except ChainBroken:
        raise RecordRefused("the record holds a time that is no real instant") from None
    for index, run in enumerate(record.get("runs", [])):
        try:
            check_bound(run["query"]["text"], run["engine"])
        except UnboundValue:
            raise RecordRefused(f"run {index}: its SQL carries a value in clear") from None
    paths = sealed_paths(record)
    if set(kept) != paths:
        raise RecordRefused(f"kept values for {sorted(kept)}, sealed fields {sorted(paths)}")
    for path in sorted(paths):
        salt, value = kept[path]
        if _at(record, path) != seal(salt, value):
            raise RecordRefused(f"the kept value of {path} does not open its seal")


class AuditLog(Protocol):
    def append(
        self, body: Mapping[str, Any], kept: Mapping[str, tuple[str, Any]]
    ) -> dict[str, Any]:
        """Write one record with `kept`; return it, or raise."""
        ...

    def records(self) -> list[dict[str, Any]]:
        """The log's records in order, chain verified."""
        ...

    def turn(self, persona: str) -> AbstractContextManager[None]:
        """Hold for one of `persona`'s turns."""
        ...


def _read_all(fd: int, size: int) -> bytes:
    chunks, offset = [], 0
    while offset < size:
        chunk = os.pread(fd, size - offset, offset)
        if not chunk:
            break
        chunks.append(chunk)
        offset += len(chunk)
    return b"".join(chunks)


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        written = os.write(fd, view)
        view = view[written:]


def read_log(data: bytes) -> list[dict[str, Any]]:
    """Records from a log's bytes; refuses a torn last line."""
    if not data:
        return []
    if not data.endswith(b"\n"):
        raise ChainBroken("the log ends in a torn line")
    return [load_record(line) for line in data.decode("utf-8").split("\n")[:-1]]


class FileLog:
    """The log at `path` and its folder `kept` of sealed values."""

    def __init__(self, path: Path, kept: Path) -> None:
        self.path = path
        self.kept = kept

    def append(
        self, body: Mapping[str, Any], kept: Mapping[str, tuple[str, Any]]
    ) -> dict[str, Any]:
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            size = os.fstat(fd).st_size
            records = read_log(_read_all(fd, size))
            prev = verify_chain(records)
            record = {key: value for key, value in body.items() if key not in ("seq", "prev")}
            record |= {"seq": len(records), "prev": prev}
            record.pop("digest", None)
            record["digest"] = record_digest(record)
            check_record(record, kept)
            self._keep(record["seq"], kept)
            # Past this point a failure must also undo the kept values.
            try:
                _write_all(fd, canonical(record) + b"\n")
                os.fsync(fd)
            except BaseException:
                try:
                    os.ftruncate(fd, size)
                    os.fsync(fd)
                finally:
                    self._forget(record["seq"])
                raise
            return record
        finally:
            os.close(fd)

    def records(self) -> list[dict[str, Any]]:
        """The records under a shared lock; a torn line or broken chain raises."""
        try:
            fd = os.open(self.path, os.O_RDONLY)
        except FileNotFoundError:
            return []
        try:
            fcntl.flock(fd, fcntl.LOCK_SH)
            records = read_log(_read_all(fd, os.fstat(fd).st_size))
            verify_chain(records)
            return records
        finally:
            os.close(fd)

    @contextlib.contextmanager
    def turn(self, persona: str) -> Iterator[None]:
        """Hold the persona's lock file exclusively while the block runs."""
        folder = self.path.with_name(f"{self.path.name}.turns")
        with contextlib.suppress(FileExistsError):
            folder.mkdir(mode=0o700)
        name = hashlib.sha256(persona.encode("utf-8")).hexdigest()
        fd = os.open(folder / name, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)

    def _folder(self) -> None:
        """Create the kept folder owner-only; refuse a link or one open to others."""
        with contextlib.suppress(FileExistsError):
            self.kept.mkdir(mode=0o700, parents=True)
        mode = os.lstat(self.kept).st_mode
        if not stat.S_ISDIR(mode) or stat.S_IMODE(mode) & 0o077:
            raise KeptFolderRefused("the folder of kept values is a link or open to others")

    def _sync_folder(self) -> None:
        folder = os.open(self.kept, os.O_RDONLY)
        try:
            os.fsync(folder)
        finally:
            os.close(folder)

    def _keep(self, seq: int, kept: Mapping[str, tuple[str, Any]]) -> None:
        self._folder()
        final = self.kept / f"{seq}.json"
        temporary = self.kept / f".{seq}.json.tmp"
        data = canonical({path: [salt, value] for path, (salt, value) in kept.items()})
        temporary.unlink(missing_ok=True)
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
        fd = os.open(temporary, flags, 0o600)
        try:
            try:
                _write_all(fd, data)
                os.fsync(fd)
            finally:
                os.close(fd)
            os.replace(temporary, final)
            self._sync_folder()
        except BaseException:
            try:
                temporary.unlink(missing_ok=True)
            finally:
                self._forget(seq)
            raise

    def purge(self, before: datetime) -> list[int]:
        """Remove the kept values of records before `before`, and of approvals naming them.
        Record lines stay, so the chain still verifies. Refuses, removing nothing, a missing
        log, a broken chain or an unsafe folder."""
        fd = os.open(self.path, os.O_RDWR | os.O_APPEND)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            records = read_log(_read_all(fd, os.fstat(fd).st_size))
            verify_chain(records)
            if records:
                mode = os.lstat(self.kept).st_mode
                if not stat.S_ISDIR(mode) or stat.S_IMODE(mode) & 0o077:
                    raise KeptFolderRefused("the folder of kept values is a link or open to others")
            expired = {r["seq"] for r in records if instant(r["at"]) < before}
            expired |= {
                r["seq"]
                for r in records
                if r["kind"] == "approval" and r["proposal"]["seq"] in expired
            }
            removed = []
            for seq in sorted(expired):
                with contextlib.suppress(FileNotFoundError):
                    (self.kept / f"{seq}.json").unlink()
                    removed.append(seq)
            if removed:
                self._sync_folder()
            return removed
        finally:
            os.close(fd)

    def _forget(self, seq: int) -> None:
        """Remove the kept values of a position whose record was not written."""
        (self.kept / f"{seq}.json").unlink(missing_ok=True)
        with contextlib.suppress(OSError):
            self._sync_folder()


class KeptFolderRefused(PermissionError):
    """A kept-values folder that is a link or open to others."""


class AuditWriteFailed(RuntimeError):
    """A turn's record could not be written, so the turn shows no answer."""
