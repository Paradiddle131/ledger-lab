"""Downloads a recorded source, verifies its SHA-256, and lands it through the source's step.

Bytes are hashed undecoded, as served; nothing lands before the checksum matches.
"""

import hashlib
import io
import json
import os
import sys
import tempfile
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Any, BinaryIO, overload

import httpx
import yaml
from jsonschema import Draft202012Validator

from ingest import StepError, lineage
from ingest.bucket import Bucket, BucketError, is_bucket
from ingest.chicago import payroll, together
from ingest.ecb import rates
from ingest.entities import REGISTER
from ingest.filings import facts, frames
from ingest.gleif import legal_entities
from ingest.nhtsa import safety
from ingest.nl_government import budget
from ingest.uk_transport import spend

HERE = Path(__file__).resolve().parent
SOURCES = HERE / "sources.yaml"
SCHEMA = HERE / "sources.schema.json"

# One name every host sees: no email or account name in it.
CLIENT_NAME = "ledger-lab research-bot"
# Portals are slow to start a large pinned query.
TIMEOUT = httpx.Timeout(60.0)
# Checked per chunk: a silent server is noticed after one more read timeout.
DEADLINE = 1800.0
# A download that may name people stays in memory, never on disk (AGENTS.md, individuals hashed).
MAX_IN_MEMORY = 1024 * 1024 * 1024
MAX_ON_DISK = 4 * 1024 * 1024 * 1024
# Portals close long responses early; a rerun completes.
ATTEMPTS = 3
BACKOFF = 5.0
# Errors a rerun can cure; error statuses and proxy refusals stay fatal.
DROPPED = (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError)

STEPS: dict[str, Callable[[Any], bytes]] = {
    "ecb-rates": rates.step,
    "gleif-legal-entities": legal_entities.step,
    "nl-government-budget": budget.step,
    "payroll-chicago": payroll.payroll_step,
    "appropriations-chicago": payroll.appropriations_step,
    "nhtsa-complaints": safety.complaints_step,
    "nhtsa-recalls": safety.recalls_step,
}
SET_STEPS: dict[str, Callable[[dict[str, Any]], bytes | dict[str, bytes]]] = {
    spend.SET: spend.step,
    together.SET: together.step,
    facts.SET: facts.step,
    frames.SET: frames.step,
}
# Steps that read an open file rather than bytes.
STREAMED = frozenset({"gleif-legal-entities", facts.SET})
# Sets whose steps read the landed register; refused while it is not landed.
READS_THE_REGISTER = frozenset({spend.SET, together.SET})


class FetchError(Exception):
    """A source could not be fetched; nothing was written."""


class SourcesError(FetchError):
    """The sources file breaks its schema or lacks the asked source."""


class ChecksumMismatchError(FetchError):
    """The publisher's response differs from the recorded SHA-256."""


def load_sources(path: Path) -> dict[str, dict[str, Any]]:
    doc = yaml.safe_load(path.read_text())
    validator = Draft202012Validator(json.loads(SCHEMA.read_text()))
    errors = [
        f"{'/'.join(map(str, e.absolute_path)) or '<root>'}: {e.message}"
        for e in validator.iter_errors(doc)
    ]
    if errors:
        raise SourcesError(f"{path} breaks {SCHEMA.name}:\n" + "\n".join(errors))
    return doc["sources"]


def landing() -> Path | Bucket:
    value = os.environ.get("LEDGER_LAB_LANDING") or "landing"
    try:
        if not is_bucket(value):
            return Path(value)
        return Bucket.of_landing(value, os.environ)
    except BucketError as error:
        raise FetchError(f"LEDGER_LAB_LANDING: {error}") from None


def landing_path() -> Path:
    place = landing()
    if isinstance(place, Bucket):
        raise FetchError("LEDGER_LAB_LANDING names the landing bucket; this reads a local landing")
    return place


def work_folder() -> Path | None:
    place = landing()
    if isinstance(place, Bucket):
        return None
    place.mkdir(parents=True, exist_ok=True)
    return place


def location(landing: Path | Bucket) -> str:
    """The landing as lineage names it."""
    return f"gs://{landing.root}" if isinstance(landing, Bucket) else landing.resolve().as_uri()


def landed(place: Path | Bucket, name: str) -> bool:
    if isinstance(place, Bucket):
        try:
            return place.exists(name)
        except BucketError as error:
            raise FetchError(str(error)) from None
    return (place / name).is_file()


def request_url(entry: dict[str, Any]) -> httpx.URL:
    if "url" in entry:
        return httpx.URL(entry["url"])
    query = entry["query"]
    return httpx.URL(query["url"]).copy_merge_params({**query["order"], **query["cut_off"]})


def download(entry: dict[str, Any], out: BinaryIO, cap: int) -> str:
    """Writes the served bytes to `out`, at most `cap` of them, and returns their SHA-256."""
    url = request_url(entry)
    ends = time.monotonic() + DEADLINE
    attempt = 1
    while True:
        try:
            out.seek(0)
            out.truncate()
            return _download_once(url, ends, out, cap)
        except DROPPED as error:
            wait = BACKOFF * attempt
            if attempt == ATTEMPTS:
                raise FetchError(f"{url}: {error} (after {ATTEMPTS} attempts)") from error
            if time.monotonic() + wait > ends:
                raise FetchError(f"{url}: {error}; no time to retry by the deadline") from error
            time.sleep(wait)
            attempt += 1
        except httpx.HTTPError as error:
            raise FetchError(f"{url}: {error}") from error


def _download_once(url: httpx.URL, ends: float, out: BinaryIO, cap: int) -> str:
    headers = {"User-Agent": CLIENT_NAME, "Accept-Encoding": "identity"}
    digest, size = hashlib.sha256(), 0
    with (
        httpx.Client(headers=headers, follow_redirects=True, timeout=TIMEOUT) as client,
        client.stream("GET", url) as response,
    ):
        response.raise_for_status()
        for chunk in response.iter_raw():
            size += len(chunk)
            if size > cap:
                raise FetchError(f"{url}: response is more than {cap} bytes")
            digest.update(chunk)
            out.write(chunk)
            if time.monotonic() > ends:
                raise FetchError(f"{url}: still arriving at the {DEADLINE:g} s deadline")
    return digest.hexdigest()


@contextmanager
def downloaded(step_name: str, name: str, entry: dict[str, Any]) -> Iterator[bytes | BinaryIO]:
    """The verified download as `step_name`'s step reads it: a file if streamed, else bytes."""
    with ExitStack() as stack:
        if entry["names_people"]:
            out: BinaryIO = stack.enter_context(io.BytesIO())
            verify(name, entry, download(entry, out, MAX_IN_MEMORY))
        else:
            out = stack.enter_context(tempfile.TemporaryFile(dir=work_folder()))
            verify(name, entry, download(entry, out, MAX_ON_DISK))
            if step_name not in STREAMED and out.tell() > MAX_IN_MEMORY:
                raise FetchError(f"{name}: over {MAX_IN_MEMORY} bytes for a step that reads bytes")
        out.seek(0)
        yield out if step_name in STREAMED else out.read()


def verify(name: str, entry: dict[str, Any], digest: str) -> None:
    if digest != entry["sha256"]:
        raise ChecksumMismatchError(
            f"{name}: SHA-256 {digest} does not match the recorded {entry['sha256']}; "
            "the publisher's data has drifted or the pin is wrong, and nothing was written"
        )


def run_step[Raw, Out](name: str, step: Callable[[Raw], Out], raw: Raw) -> Out:
    try:
        return step(raw)
    except StepError as error:
        raise FetchError(f"{name}: {error}") from None
    except Exception as error:
        raise FetchError(f"{name}: its step failed ({type(error).__name__})") from None


def land_all(name: str, files: dict[Path, bytes]) -> list[Path]:
    """Lands every file or none: each is written whole, then renamed into place."""
    partials: dict[Path, Path] = {}
    aside: dict[Path, Path] = {}
    existed: set[Path] = set()  # the places that held a file
    touched = False  # whether any place may have changed
    done = False  # every new file placed, or every old one put back
    path = next(iter(files))
    try:
        for path, data in files.items():
            path.parent.mkdir(parents=True, exist_ok=True)
            partials[path] = _hidden(path)
            partials[path].write_bytes(data)
        existed = {path for path in files if path.is_file()}
        touched = True
        for path in files:
            if path in existed:
                old = path.with_name(f".{path.name}.old.{uuid.uuid4().hex}")
                path.replace(old)
                aside[path] = old
        for path, partial in partials.items():
            partial.replace(path)
        done = True
    except BaseException as error:
        try:
            for landed in files if touched else ():
                if landed not in existed or landed in aside:  # what is there now is new
                    landed.unlink(missing_ok=True)
            for landed, old in list(aside.items()):
                old.replace(landed)
                del aside[landed]
            done = True
        except OSError:
            kept = ", ".join(old.name for old in aside.values())
            why = error.strerror if isinstance(error, OSError) else type(error).__name__
            raise FetchError(
                f"{name}: cannot write {path}: {why}, nor move back what it replaced,"
                f" which is kept as {kept}"
            ) from None
        if isinstance(error, OSError):
            raise FetchError(f"{name}: cannot write {path}: {error.strerror}") from None
        raise
    finally:
        # A moved-aside old file is deleted only once nothing needs it: it may be the only copy.
        for leftover in [*partials.values(), *(aside.values() if done else ())]:
            leftover.unlink(missing_ok=True)
    return list(files)


def _hidden(path: Path) -> Path:
    with tempfile.NamedTemporaryFile(
        dir=path.parent, prefix=f".{path.name}.new.", delete=False
    ) as f:
        return Path(f.name)


def land_files(name: str, place: Path | Bucket, files: dict[str, bytes]) -> list[Path] | list[str]:
    if isinstance(place, Bucket):
        try:
            return place.land_all(files)
        except BucketError as error:
            raise FetchError(f"{name}: {error}") from None
    return land_all(name, {place / file: data for file, data in files.items()})


@overload
def fetch(name: str, landing: Path) -> Path: ...
@overload
def fetch(name: str, landing: Bucket) -> str: ...
def fetch(name: str, landing: Path | Bucket) -> Path | str:
    sources = load_sources(SOURCES)
    if name not in sources:
        raise SourcesError(f"no source named {name!r} in {SOURCES}")
    if any(name.startswith(f"{s}-") for s in SET_STEPS):
        raise SourcesError(f"{name} is a member of a set: fetch the set, whose step it needs")
    entry = sources[name]
    step = STEPS.get(name)
    if entry["names_people"] and step is None:
        raise SourcesError(f"{name} names people but has no step to hash them before landing")
    with downloaded(name, name, entry) as raw:
        if step:
            out = run_step(name, step, raw)
        elif isinstance(raw, bytes):
            out = raw
        else:
            raise FetchError(f"{name}: a streamed download needs a step")
    [landed] = land_files(name, landing, {name: out})
    lineage.fetched(name, {str(request_url(entry)): entry["sha256"]}, location(landing), [name])
    return landed


@overload
def fetch_set(name: str, landing: Path) -> list[Path]: ...
@overload
def fetch_set(name: str, landing: Bucket) -> list[str]: ...
def fetch_set(name: str, landing: Path | Bucket) -> list[Path] | list[str]:
    sources = load_sources(SOURCES)
    members = [member for member in sources if member.startswith(f"{name}-")]
    if not members:
        raise SourcesError(f"no source named '{name}-…' in {SOURCES} for the set {name!r}")
    urls: dict[str, str] = {}
    for member in members:
        url = str(request_url(sources[member]))
        if url in urls:
            raise SourcesError(f"{urls[url]} and {member} share one URL in the set {name!r}")
        urls[url] = member
    if name in READS_THE_REGISTER and not landed(landing, REGISTER):
        raise SourcesError(f"{name} keeps in clear what {REGISTER} vouches for: land it first")
    with ExitStack() as stack:
        files = {
            str(request_url(sources[member])): stack.enter_context(
                downloaded(name, member, sources[member])
            )
            for member in members
        }
        out = run_step(name, SET_STEPS[name], files)
    if isinstance(out, bytes):
        out = {name: out}
    elif not set(out) <= set(members):
        raise FetchError(f"{name}: its step names a file that is no member of the set")
    files = land_files(name, landing, out)
    downloads = {url: sources[member]["sha256"] for url, member in urls.items()}
    lineage.fetched(name, downloads, location(landing), list(out))
    return files


def main(argv: list[str]) -> int:
    if len(argv) != 1:
        print("usage: python -m ingest.fetch <source or set>", file=sys.stderr)
        return 2
    try:
        place = landing()
        files = fetch_set(argv[0], place) if argv[0] in SET_STEPS else [fetch(argv[0], place)]
    except FetchError as error:
        print(f"fetch: {error}", file=sys.stderr)
        return 1
    for file in files:
        print(file if isinstance(place, Path) else f"{file} in {place}")
    if isinstance(place, Bucket) and place.left_behind:
        print(
            f"fetch: kept {', '.join(place.left_behind)}, left by an interrupted landing; each may"
            " be the only copy of an earlier file: delete it by hand once it is not needed",
            file=sys.stderr,
        )
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
