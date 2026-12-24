"""`make fresh-clone`: check the committed `HEAD` for any secret, identifier or data.

Every check reads committed blobs, never the checkout.
"""

import os
import re
import subprocess
import sys
import tempfile
from collections.abc import Iterable
from pathlib import Path, PurePosixPath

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
PLACEHOLDER_PROJECTS = {"the-lab", "another-lab", "example-project", "my-project"}

KEY_MARKERS = [
    re.compile(r""""type"\s*:\s*"service_account\""""),
    re.compile(r"-----BEGIN (?:[A-Z]+ )?PRIVATE KEY-----"),
]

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
# Named exactly here and in `.gitignore`, so a new seed is a reviewed change to both.
SEEDS = {
    "models/seeds/calendars/fiscal_year_starts.csv",
    "models/seeds/calendars/period_status.csv",
    "models/seeds/reference/fx/ecb_rates_sample.csv",
    "models/seeds/staging/nl_government/nl_government_budget_sample.csv",
    "models/seeds/staging/chicago/chicago_contracts_sample.csv",
    "models/seeds/staging/chicago/chicago_payments_sample.csv",
    "models/seeds/staging/chicago/contract_options_sample.csv",
    "models/seeds/staging/nhtsa/nhtsa_complaints_sample.csv",
    "models/seeds/staging/nhtsa/nhtsa_part_groups.csv",
    "models/seeds/staging/nhtsa/nhtsa_recalls_sample.csv",
    "models/seeds/staging/payroll/chicago_appropriations_sample.csv",
    "models/seeds/staging/payroll/chicago_payroll_sample.csv",
    "models/seeds/staging/erp/erp_journal_lines_sample.csv",
    "models/seeds/staging/sec/sec_annual_filings_sample.csv",
    "models/seeds/staging/sec/sec_revenue_frames_sample.csv",
    "models/seeds/feeds/feed_alarms_closed.csv",
    "models/seeds/intermediate/vendors/vendor_contracts_sample.csv",
    "models/seeds/intermediate/vendors/vendor_legal_entities_sample.csv",
    "models/seeds/intermediate/vendors/vendor_payments_sample.csv",
    "models/seeds/intermediate/vendors/vendor_suppliers_sample.csv",
    "models/seeds/staging/uk_transport/uk_transport_own_bodies.csv",
    "models/seeds/staging/uk_transport/uk_transport_spend_files.csv",
    "models/seeds/staging/uk_transport/uk_transport_spend_sample.csv",
}
ALLOWED_EXCEPTIONS = {f"!/{seed}" for seed in SEEDS}
REGULAR_MODES = {b"100644", b"100755"}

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


def blob_entries(repo: Path) -> list[tuple[str, bytes, bytes]]:
    listing = subprocess.run(  # noqa: S603
        ["git", "-C", str(repo), "ls-tree", "-r", "-z", "--full-tree", "HEAD"],  # noqa: S607
        capture_output=True,
        check=True,
    ).stdout
    entries = []
    for entry in filter(None, listing.split(b"\0")):
        meta, path = entry.split(b"\t", 1)
        mode, kind, oid = meta.split()
        if kind == b"blob":
            entries.append((path.decode("utf-8", "surrogateescape"), mode, oid))
    return entries


def committed_blobs(repo: Path, entries: list[tuple[str, bytes, bytes]]) -> dict[str, bytes]:
    """Read blobs by object id, so no path's characters reach `git cat-file`'s line input."""
    out = subprocess.run(  # noqa: S603
        ["git", "-C", str(repo), "cat-file", "--batch"],  # noqa: S607
        input=b"".join(oid + b"\n" for _, _, oid in entries),
        capture_output=True,
        check=True,
    ).stdout
    blobs: dict[str, bytes] = {}
    at = 0
    for path, _, oid in entries:
        header_end = out.index(b"\n", at)
        found, kind, size = out[at:header_end].split()
        if found != oid or kind != b"blob":
            raise RuntimeError(f"git cat-file answered {found!r} {kind!r} for {path}")
        start = header_end + 1
        blobs[path] = out[start : start + int(size)]
        at = start + int(size) + 1
    return blobs


def is_gitignore(name: str) -> bool:
    return PurePosixPath(name).name == ".gitignore"


def ignore_files(entries: list[tuple[str, bytes, bytes]]) -> tuple[list[str], list[str]]:
    """Regular tracked `.gitignore` files, and links, which git reads inconsistently."""
    regular, other = [], []
    for name, mode, _ in entries:
        if is_gitignore(name):
            (regular if mode in REGULAR_MODES else other).append(name)
    return regular, other


def ignored(repo: Path, work_tree: Path) -> set[str]:
    """Tracked files the `.gitignore` files in `work_tree` exclude, ignoring machine-wide rules."""
    out = git(
        repo,
        f"--work-tree={work_tree}",
        "ls-files",
        "-z",
        "--cached",
        "--ignored",
        "--exclude-per-directory=.gitignore",
    )
    return {p for p in out.split("\0") if p}


def write_inside(root: Path, name: str, data: bytes) -> None:
    """Write `data` under the fresh folder `root`, never through a symbolic link or outside it."""
    parts = PurePosixPath(name).parts
    if not parts or name.startswith("/") or any(part in {".", "..", ".git"} for part in parts):
        raise RuntimeError(f"{name!r}: a tree path that does not stay inside the clone")
    folder = root
    for part in parts[:-1]:
        folder = folder / part
        if folder.is_symlink():
            raise RuntimeError(f"{name!r}: a symbolic link on the way")
        folder.mkdir(exist_ok=True)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    with os.fdopen(os.open(folder / parts[-1], flags, 0o644), "wb") as out:
        out.write(data)


def ignored_as_committed(repo: Path, blobs: dict[str, bytes], names: list[str]) -> set[str]:
    """Tracked files the committed `.gitignore` blobs exclude, read from a fresh folder."""
    with tempfile.TemporaryDirectory(prefix="fresh-clone-rules-") as tmp:
        for name in names:
            write_inside(Path(tmp), name, blobs[name])
        return ignored(repo, Path(tmp))


def checked_out(repo: Path, name: str) -> bytes | None:
    """The checked-out bytes of `name`, or `None`; a symbolic link on the way is never followed."""
    path = repo
    for part in PurePosixPath(name).parts:
        path = path / part
        if path.is_symlink() or not path.exists():
            return None
    return path.read_bytes() if path.is_file() else None


def exceptions(name: str, data: bytes) -> Iterable[tuple[int, str]]:
    """The `!` lines of a `.gitignore`, read as git reads them: BOM skipped, lines cut at NUL."""
    allowed = ALLOWED_EXCEPTIONS if name == ".gitignore" else set()
    data = data.removeprefix(b"\xef\xbb\xbf")
    for number, raw in enumerate(data.split(b"\n"), 1):
        line = raw.split(b"\0", 1)[0].decode("utf-8", errors="replace").strip()
        if line.startswith("!") and line not in allowed:
            yield number, line


def either_form(problem: str, committed: bool, checked: bool) -> str:
    if committed and checked:
        return problem
    return f"{problem} (as {'committed' if committed else 'checked out'})"


def ignore_rule_problems(
    repo: Path, entries: list[tuple[str, bytes, bytes]], blobs: dict[str, bytes]
) -> Iterable[str]:
    names, links = ignore_files(entries)
    for name in links:
        yield f"{name}: a .gitignore that is not a regular file"
    by_blob = ignored_as_committed(repo, blobs, names)
    by_checkout = ignored(repo, repo)
    for path in tracked(repo):
        if path in by_blob or path in by_checkout:
            problem = f"{path}: tracked although .gitignore excludes it"
            yield either_form(problem, path in by_blob, path in by_checkout)
    for name in names:
        checkout = checked_out(repo, name)
        as_committed = set(exceptions(name, blobs[name]))
        as_checked = set(exceptions(name, checkout)) if checkout is not None else set()
        for number, line in sorted(as_committed | as_checked):
            problem = f"{name}:{number}: exception {line!r} beyond the listed seeds"
            yield either_form(problem, (number, line) in as_committed, (number, line) in as_checked)


def data_files(files: list[str]) -> Iterable[str]:
    for name in files:
        if name.lower().endswith(DATA_EXTENSIONS) and name not in SEEDS:
            yield f"{name}: data file outside the listed seeds"


class NulByteError(ValueError):
    def __init__(self, start: int) -> None:
        super().__init__(f"NUL byte at {start}")
        self.start = start


def text_of(data: bytes) -> str:
    text = data.decode("utf-8")
    if b"\0" in data:
        raise NulByteError(data.index(b"\0"))
    return text


def text_problems(name: str, data: bytes | None) -> Iterable[str]:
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
    if not blobs:
        return []
    with tempfile.TemporaryDirectory(prefix="fresh-clone-blobs-") as tmp:
        for name, data in blobs.items():
            write_inside(Path(tmp), name, data)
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
    files = tracked(repo)
    entries = blob_entries(repo)
    blobs = committed_blobs(repo, entries)
    found = list(ignore_rule_problems(repo, entries, blobs))
    found.extend(data_files(files))
    for name in files:
        found.extend(text_problems(name, blobs.get(name)))
    found.extend(secret_scan(blobs))
    return found


def check_clone(source: Path) -> list[str]:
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
