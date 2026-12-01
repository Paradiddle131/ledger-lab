"""`make fresh-clone`: clone the committed `HEAD` and prove it holds no secret, identifier or data.

A clone sees only what is committed, so this checks what a stranger would get: every check reads
each tracked file's committed blob, never its checked-out copy, which a tracked `.gitattributes`
(`working-tree-encoding=`, an `eol` or filter setting) can make differ from what is public. It fails
on:
- a tracked file with a data extension (`DATA_EXTENSIONS`, matched in any letter case) other than
  the dbt seeds listed in `SEEDS`, whatever `.gitignore` says, so narrowing or deleting an ignore
  rule lets no data in;
- a tracked file that `.gitignore` excludes (data, credentials and tool state can only get in by
  `git add -f`);
- a `.gitignore` exception (a `!` line) other than one naming a listed seed in the root file;
- an email address, other than on the reserved example domains;
- a GCP project id written as a value (a `project` setting, a `projects/<id>` path, a service
  account's domain), other than the documented placeholders;
- a service-account key or any private key;
- a tracked file that is not valid UTF-8 or holds a NUL byte, since the email, project id and key
  checks read UTF-8 text only (and the secret scan skips a file that is not UTF-8 silently); the
  patterns are ASCII, and an ASCII character in UTF-16 or UTF-32 holds a NUL byte with or without
  a byte-order mark, so text in those encodings that could match is refused; a file in another
  encoding that decodes as UTF-8 with no NUL byte is read as UTF-8, and each UTF-7 shift sequence
  in it (`+` and a base64 run, as iconv writes `@` as `+AEA-`) is also decoded and the line checked
  again, since UTF-7 text is plain ASCII that would otherwise hide the characters the patterns
  need;
- anything the secret scan (detect-secrets, pinned in the lock) reports, and a scan that fails
  without reporting a finding.
"""

import re
import subprocess
import sys
import tempfile
from collections.abc import Iterable
from pathlib import Path

EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@([A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,})")
EXAMPLE_DOMAINS = re.compile(r"(?:^|\.)example\.(?:com|org|net)$|\.(?:example|invalid|test)$")

_ID = r"([a-z][a-z0-9-]{4,28}[a-z0-9])"
PROJECT_VALUES = [
    re.compile(r"""\bprojects/""" + _ID + r"\b"),
    re.compile(r"""--project(?:_id)?[= ]['"]?""" + _ID + r"\b"),
    re.compile(r"""\b(?:GCP_PROJECT|LEDGER_LAB_GCP_PROJECT|GOOGLE_CLOUD_PROJECT)=['"]?""" + _ID),
    re.compile(r"""\bproject(?:_id)?['"]?\s*[:=]\s*['"]""" + _ID + r"""['"]"""),
    re.compile(r"""@""" + _ID + r"""\.iam\.gserviceaccount\.com"""),
]
# Values the docs and tests use in place of a real project.
PLACEHOLDER_PROJECTS = {"the-lab", "another-lab", "example-project", "my-project"}

KEY_MARKERS = [
    re.compile(r""""type"\s*:\s*"service_account\""""),
    re.compile(r"-----BEGIN (?:[A-Z]+ )?PRIVATE KEY-----"),
]

# The extensions `.gitignore` names as data; a tracked file ending in one is refused.
DATA_EXTENSIONS = (
    ".csv",
    ".tsv",
    ".xlsx",
    ".xls",
    ".parquet",
    ".zip",
    ".gz",
    ".db",
    ".sqlite",
    ".duckdb",
)
# The only data files the tree holds: dbt seeds, reference tables authored here or a licence-allowed
# sample of real data the tests need.
# Each is named exactly, here and in `.gitignore`, so a new seed is a reviewed change to both.
SEEDS = {
    "models/seeds/calendars/fiscal_year_starts.csv",
    "models/seeds/calendars/period_status.csv",
    "models/seeds/reference/fx/ecb_rates_sample.csv",
    "models/seeds/staging/nl_government/nl_government_budget_sample.csv",
    "models/seeds/staging/chicago/chicago_contracts_sample.csv",
    "models/seeds/staging/chicago/chicago_payments_sample.csv",
    "models/seeds/intermediate/vendors/vendor_contracts_sample.csv",
    "models/seeds/intermediate/vendors/vendor_legal_entities_sample.csv",
    "models/seeds/intermediate/vendors/vendor_payments_sample.csv",
    "models/seeds/intermediate/vendors/vendor_suppliers_sample.csv",
    "models/seeds/staging/uk_transport/uk_transport_spend_files.csv",
    "models/seeds/staging/uk_transport/uk_transport_spend_sample.csv",
}
ALLOWED_EXCEPTIONS = {f"!/{seed}" for seed in SEEDS}

# A UTF-7 shift sequence: `+`, a run of base64 holding UTF-16 code units, and an optional `-`.
UTF7_SHIFT = re.compile(r"\+([A-Za-z0-9+/]+)-?")
_BASE64 = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/"

DETECT_SECRETS = Path(sys.executable).with_name("detect-secrets-hook")


def git(repo: Path, *args: str) -> str:
    return subprocess.run(  # noqa: S603
        ["git", "-C", str(repo), *args],  # noqa: S607
        capture_output=True,
        text=True,
        check=True,
    ).stdout


def tracked(repo: Path) -> list[str]:
    return [p for p in git(repo, "ls-files", "-z").split("\0") if p]


def committed_blobs(repo: Path) -> dict[str, bytes]:
    """Each file's content as committed in `HEAD`, by path, read by object id so a path's own
    characters never reach `git cat-file`'s line-based input."""
    listing = subprocess.run(  # noqa: S603
        ["git", "-C", str(repo), "ls-tree", "-r", "-z", "--full-tree", "HEAD"],  # noqa: S607
        capture_output=True,
        check=True,
    ).stdout
    entries = []
    for entry in filter(None, listing.split(b"\0")):
        meta, path = entry.split(b"\t", 1)
        _, kind, oid = meta.split()
        if kind == b"blob":
            entries.append((path.decode("utf-8", "surrogateescape"), oid))
    out = subprocess.run(  # noqa: S603
        ["git", "-C", str(repo), "cat-file", "--batch"],  # noqa: S607
        input=b"".join(oid + b"\n" for _, oid in entries),
        capture_output=True,
        check=True,
    ).stdout
    blobs: dict[str, bytes] = {}
    at = 0
    for path, oid in entries:
        header_end = out.index(b"\n", at)
        found, kind, size = out[at:header_end].split()
        if found != oid or kind != b"blob":
            raise RuntimeError(f"git cat-file answered {found!r} {kind!r} for {path}")
        start = header_end + 1
        blobs[path] = out[start : start + int(size)]
        at = start + int(size) + 1
    return blobs


def ignored_but_tracked(repo: Path, blobs: dict[str, bytes]) -> list[str]:
    """The tracked files the committed `.gitignore` rules exclude. git reads the rules from the
    working tree, which a tracked `.gitattributes` can re-encode until git reads none, so each
    `.gitignore` of the throwaway clone `repo` is first replaced by its committed blob."""
    for name, data in blobs.items():
        if Path(name).name == ".gitignore":
            target = repo / name
            target.unlink(missing_ok=True)
            target.write_bytes(data)
    out = git(repo, "ls-files", "-z", "--cached", "--ignored", "--exclude-standard")
    return [p for p in out.split("\0") if p]


def data_files(files: list[str]) -> Iterable[str]:
    for name in files:
        if name.lower().endswith(DATA_EXTENSIONS) and name not in SEEDS:
            yield f"{name}: data file outside the listed seeds"


def widened_ignores(blobs: dict[str, bytes]) -> Iterable[str]:
    """Every `!` line of a tracked `.gitignore` but a listed seed's in the root one."""
    for name, data in blobs.items():
        if Path(name).name != ".gitignore":
            continue
        allowed = ALLOWED_EXCEPTIONS if name == ".gitignore" else set()
        rules = data.decode("utf-8", errors="replace")
        for number, line in enumerate(rules.splitlines(), 1):
            if line.startswith("!") and line.strip() not in allowed:
                yield f"{name}:{number}: exception {line.strip()!r} beyond the listed seeds"


class NulByteError(ValueError):
    """A file holds a NUL byte: UTF-16 or UTF-32 text without a byte-order mark decodes as UTF-8."""

    def __init__(self, start: int) -> None:
        super().__init__(f"NUL byte at {start}")
        self.start = start


def text_of(data: bytes) -> str:
    """The file's text; raises `UnicodeDecodeError` when it is not valid UTF-8 and `NulByteError`
    when it holds a NUL byte."""
    text = data.decode("utf-8")
    if b"\0" in data:
        raise NulByteError(data.index(b"\0"))
    return text


def text_problems(name: str, data: bytes | None) -> Iterable[str]:
    """The line checks over one tracked file's committed content, or why they cannot read it."""
    if data is None:
        yield f"{name}: tracked but not a file in HEAD, which the line checks cannot read"
        return
    try:
        text = text_of(data)
    except UnicodeDecodeError as error:
        yield f"{name}: not valid UTF-8 (byte {error.start}), which the line checks cannot read"
        return
    except NulByteError as error:
        yield f"{name}: holds a NUL byte (byte {error.start}), which the line checks cannot read"
        return
    yield from line_problems(name, text)


def utf7_decoded(line: str) -> str:
    """The line with each UTF-7 shift sequence that holds a whole code unit decoded."""

    def decode(match: re.Match[str]) -> str:
        bits = "".join(f"{_BASE64.index(char):06b}" for char in match.group(1))
        units = [bits[at : at + 16] for at in range(0, len(bits) - 15, 16)]
        if not units:
            return match.group(0)
        raw = b"".join(int(unit, 2).to_bytes(2, "big") for unit in units)
        return raw.decode("utf-16-be", errors="replace")

    return UTF7_SHIFT.sub(decode, line)


def findings(line: str) -> Iterable[str]:
    for match in EMAIL.finditer(line):
        if not EXAMPLE_DOMAINS.search(match.group(1).lower()):
            yield "email address"
    for pattern in PROJECT_VALUES:
        for match in pattern.finditer(line):
            if match.group(1) not in PLACEHOLDER_PROJECTS:
                yield f"GCP project id {match.group(1)!r}"
    if any(marker.search(line) for marker in KEY_MARKERS):
        yield "key material"


def line_problems(name: str, text: str) -> Iterable[str]:
    for number, line in enumerate(text.splitlines(), 1):
        where = f"{name}:{number}"
        plain = list(findings(line))
        yield from (f"{where}: {finding}" for finding in plain)
        decoded = utf7_decoded(line)
        if decoded == line:
            continue
        for finding in findings(decoded):
            if finding in plain:
                plain.remove(finding)
            else:
                yield f"{where}: {finding} in UTF-7"


def secret_scan(blobs: dict[str, bytes]) -> list[str]:
    """detect-secrets over the committed content, written out to a folder of its own."""
    if not blobs:
        return []
    with tempfile.TemporaryDirectory(prefix="fresh-clone-blobs-") as tmp:
        for name, data in blobs.items():
            target = Path(tmp) / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
        result = subprocess.run(  # noqa: S603
            # `--` first: a tracked file named like an option would otherwise silence the scan.
            [str(DETECT_SECRETS), "--", *blobs],
            capture_output=True,
            text=True,
            check=False,
            cwd=tmp,
        )
    if result.returncode == 0:
        return []
    found = [f"secret scan: {line}" for line in result.stdout.splitlines() if line.strip()]
    return found or [f"secret scan: failed with exit code {result.returncode} and no finding"]


def problems(repo: Path) -> list[str]:
    """Everything in the tracked files of `repo`, a throwaway clone whose `.gitignore` files it
    rewrites, that a public clone must not hold."""
    files = tracked(repo)
    blobs = committed_blobs(repo)
    found = [
        f"{name}: tracked although .gitignore excludes it"
        for name in ignored_but_tracked(repo, blobs)
    ]
    found.extend(data_files(files))
    found.extend(widened_ignores(blobs))
    for name in files:
        found.extend(text_problems(name, blobs.get(name)))
    found.extend(secret_scan(blobs))
    return found


def check_clone(source: Path) -> list[str]:
    """Clone the source's committed HEAD into a temporary folder and check the clone."""
    with tempfile.TemporaryDirectory(prefix="fresh-clone-") as tmp:
        clone = Path(tmp) / "clone"
        subprocess.run(  # noqa: S603
            ["git", "clone", "--quiet", "--no-hardlinks", str(source), str(clone)],  # noqa: S607
            capture_output=True,
            check=True,
        )
        return problems(clone)


def main() -> int:
    source = Path(git(Path.cwd(), "rev-parse", "--show-toplevel").strip())
    found = check_clone(source)
    for line in found:
        print(line)
    count = len(tracked(source))
    print(
        f"fresh-clone: {count} files, {len(found)} problems"
        if found
        else f"fresh-clone: {count} files, no secret, identifier or data"
    )
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main())
