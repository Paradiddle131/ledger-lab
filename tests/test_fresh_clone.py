"""A fresh clone of HEAD holds no secret, identifier or data, and the check catches each kind.

Planted values are built from pieces so this file's own lines never match what it plants.
Each planted kind is caught by one check alone, so removing or narrowing that check fails its case;
for the project id patterns a test removes each pattern in turn and finds a plant no other catches.
"""

import contextlib
import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path

import fresh_clone
import pytest
from fresh_clone import PROJECT_VALUES, check_clone, line_problems

REPO = Path(__file__).resolve().parents[1]
GIT = shutil.which("git") or "git"


def git(repo: Path, *args: str) -> None:
    subprocess.run(
        [GIT, "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        capture_output=True,
        check=True,
    )


def repo_with(
    tmp_path: Path,
    name: str,
    content: str | bytes,
    *,
    force: bool = False,
    rules: Callable[[str], str] = lambda text: text,
) -> Path:
    """A repo holding this repo's .gitignore (edited by `rules`), a README, and one planted file."""
    repo = tmp_path / "planted"
    repo.mkdir()
    git(repo, "init", "--quiet")
    (repo / ".gitignore").write_text(rules((REPO / ".gitignore").read_text()))
    (repo / "README.md").write_text("A clean file.\n")
    target = repo / name
    target.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(content, bytes):
        target.write_bytes(content)
    else:
        target.write_text(content, encoding="utf-8")
    git(repo, "add", ".gitignore", "README.md")
    git(repo, "add", *(["-f"] if force else []), name)
    git(repo, "commit", "--quiet", "-m", "plant")
    return repo


def test_a_fresh_clone_of_head_is_clean() -> None:
    assert check_clone(REPO) == []


AT = "@"
PROJECT = "GCP project id"
BOMLESS = "project: '" + "acme-ledger-prod'\nAsk person" + AT + "lab-mail.net.\n"
PLANTS: dict[str, tuple[str, str | bytes, bool, str]] = {
    "data file": ("data/payments.csv", "vendor,amount\nA,1\n", True, "data file"),
    "ignored file": (".env", "DEBUG=1\n", True, "tracked although .gitignore excludes it"),
    "email": ("notes.md", "Ask person" + AT + "lab-mail.net.\n", False, "email address"),
    "project path": ("app.py", 'x = "projects/' + 'acme-ledger-prod/datasets"\n', False, PROJECT),
    "project flag": ("run.sh", "bq --project_id=" + "acme-ledger-prod query\n", False, PROJECT),
    "project flag, space": (
        "go.sh",
        "gcloud run deploy --project " + "acme-ledger-prod\n",
        False,
        PROJECT,
    ),
    "project setting": ("conf.yaml", "project: '" + "acme-ledger-prod'\n", False, PROJECT),
    "project setting, double quotes": (
        "app.yaml",
        'project: "' + 'acme-ledger-prod"\n',
        False,
        PROJECT,
    ),
    "GCP_PROJECT variable": ("a.sh", "export GCP" + "_PROJECT=acme-ledger-prod\n", False, PROJECT),
    "LEDGER_LAB_GCP_PROJECT variable": (
        "b.sh",
        "LEDGER_LAB_GCP" + "_PROJECT='acme-ledger-prod' make test\n",
        False,
        PROJECT,
    ),
    "GOOGLE_CLOUD_PROJECT variable": (
        "c.sh",
        "GOOGLE_CLOUD" + '_PROJECT="acme-ledger-prod" python app.py\n',
        False,
        PROJECT,
    ),
    "service account": (
        "who.md",
        "runs as bot" + AT + "acme-ledger-prod.iam.gserviceaccount.com\n",
        False,
        PROJECT,
    ),
    "key file": ("sa.txt", '{"type": "' + 'service_account"}\n', False, "key material"),
    "private key": ("k.pem.txt", "-----BEGIN " + "PRIVATE KEY-----\n", False, "key material"),
    "secret": ("settings.py", 'k = "' + "AK" + "IA" + "Z7Q3M9XK2PL8V4RT" + '"\n', False, "secret"),
    "data file beside the seeds": (
        "models/payments.csv",
        "vendor,amount\nA,1\n",
        True,
        "data file",
    ),
    "unlisted seed": ("models/seeds/calendars/payees.csv", "name\nA\n", True, "data file"),
    "upper-case extension": ("models/seeds/calendars/payees.CSV", "name\nA\n", False, "data file"),
    "nested exception": ("ingest/.gitignore", "!*.csv\n", False, "exception"),
    # An email on a line the UTF-8 line checks would never read.
    "Windows-1252 text": (
        "notes.txt",
        ("Caf\u00e9 supplier: ask person" + AT + "lab-mail.net.\n").encode("cp1252"),
        False,
        "not valid UTF-8",
    ),
    "UTF-16 text": (
        "notes16.txt",
        ("project: '" + "acme-ledger-prod'\n").encode("utf-16"),
        False,
        "not valid UTF-8",
    ),
    # UTF-7 as iconv writes it: plain ASCII, with the characters the patterns need shifted.
    "UTF-7 email": ("notes7.txt", "Ask person+AE" + "A-lab-mail.net.\n", False, "email address"),
    "UTF-7 project variable": (
        "d.sh",
        "export GCP+AF" + "8-PROJECT+AD" + "0-acme-ledger-prod\n",
        False,
        PROJECT,
    ),
    # No byte-order mark: ASCII plus NUL bytes, which is valid UTF-8 the patterns never match.
    **{
        f"{codec.upper()} text, no byte-order mark": (
            f"notes-{codec}.txt",
            BOMLESS.encode(codec),
            False,
            "holds a NUL byte",
        )
        for codec in ("utf-16-le", "utf-16-be", "utf-32-le", "utf-32-be")
    },
}


@pytest.mark.parametrize("kind", PLANTS)
def test_each_planted_kind_fails_the_check(tmp_path: Path, kind: str) -> None:
    name, content, force, expected = PLANTS[kind]
    found = check_clone(repo_with(tmp_path, name, content, force=force))
    assert any(expected in line and name in line for line in found), found


@pytest.mark.parametrize("removed", range(len(PROJECT_VALUES)))
def test_each_project_pattern_is_the_only_one_to_catch_a_plant(
    monkeypatch: pytest.MonkeyPatch, removed: int
) -> None:
    """Without any one pattern, some planted project id goes unreported: each has its own case."""
    kept = [pattern for index, pattern in enumerate(PROJECT_VALUES) if index != removed]
    monkeypatch.setattr(fresh_clone, "PROJECT_VALUES", kept)
    missed = [
        kind
        for kind, (name, content, _, expected) in PLANTS.items()
        if expected == PROJECT
        and isinstance(content, str)
        and not any(PROJECT in line for line in line_problems(name, content))
    ]
    assert missed, f"every planted project id is still caught without {PROJECT_VALUES[removed]}"


def test_a_silent_secret_scan_failure_fails_the_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    failing = tmp_path / "scan"
    failing.write_text("#!/bin/sh\nexit 2\n")
    failing.chmod(0o755)
    monkeypatch.setattr(fresh_clone, "DETECT_SECRETS", failing)
    repo = repo_with(tmp_path, "doc.md", "clean\n")
    assert check_clone(repo) == ["secret scan: failed with exit code 2 and no finding"]


@pytest.mark.parametrize(
    "content",
    [
        "Write to someone" + AT + "example.com.\n",
        'project: "the-lab"\n',
        "bq --project_id=" + "another-lab query\n",
        'project: "${LEDGER_LAB_GCP_PROJECT}"\n',
        "Write to someone+AE" + "A-example.com.\n",
        "Build with C++ and a+b-c, or x+ACE- (a shift that decodes to no pattern's text).\n",
    ],
)
def test_placeholders_pass(tmp_path: Path, content: str) -> None:
    assert check_clone(repo_with(tmp_path, "doc.md", content)) == []


def test_a_listed_seed_passes(tmp_path: Path) -> None:
    seed = "models/seeds/calendars/period_status.csv"
    assert check_clone(repo_with(tmp_path, seed, "entity_id,status\nchicago,open\n")) == []


@pytest.mark.parametrize(
    "rules",
    [
        pytest.param(lambda text: text.replace("\n*.csv\n", "\ndata/*.csv\n"), id="narrowed"),
        pytest.param(lambda text: text.replace("\n*.csv\n", "\n"), id="deleted"),
    ],
)
def test_a_data_file_fails_whatever_the_ignore_rules_say(
    tmp_path: Path, rules: Callable[[str], str]
) -> None:
    assert "\n*.csv\n" not in rules((REPO / ".gitignore").read_text())
    found = check_clone(repo_with(tmp_path, "payees.csv", "name\nA\n", rules=rules))
    assert any("payees.csv" in line and "data file" in line for line in found), found


def test_widening_the_root_ignore_rules_fails_the_check(tmp_path: Path) -> None:
    repo = repo_with(tmp_path, "doc.md", "clean\n")
    with (repo / ".gitignore").open("a") as rules:
        rules.write("!/data/**/*.csv\n")
    git(repo, "commit", "--quiet", "-am", "widen")
    found = check_clone(repo)
    assert any(".gitignore" in line and "exception" in line for line in found), found


def test_only_committed_files_are_checked(tmp_path: Path) -> None:
    repo = repo_with(tmp_path, "doc.md", "clean\n")
    (repo / "loose.md").write_text("Ask person" + AT + "lab-mail.net.\n")
    assert check_clone(repo) == []


@pytest.mark.parametrize("encoding", ["UTF-7", "UTF-16LE"])
def test_a_working_tree_encoding_hides_nothing_committed(tmp_path: Path, encoding: str) -> None:
    """A tracked `.gitattributes` re-encodes the checkout; the check reads the committed blob."""
    repo = repo_with(tmp_path, "notes.txt", "Ask person" + AT + "lab-mail.net.\n")
    (repo / ".gitattributes").write_text(f"notes.txt working-tree-encoding={encoding}\n")
    git(repo, "add", ".gitattributes")
    git(repo, "commit", "--quiet", "-m", "encode the checkout")
    found = check_clone(repo)
    assert any("notes.txt" in line and "email address" in line for line in found), found


def test_the_secret_scan_reads_the_committed_blob(tmp_path: Path) -> None:
    """detect-secrets skips a UTF-16 checkout silently, so it must read the UTF-8 blob."""
    plant = 'k = "' + "AK" + "IA" + "Z7Q3M9XK2PL8V4RT" + '"\n'
    repo = repo_with(tmp_path, "settings.py", plant)
    (repo / ".gitattributes").write_text("settings.py working-tree-encoding=UTF-16LE\n")
    git(repo, "add", ".gitattributes")
    git(repo, "commit", "--quiet", "-m", "encode the checkout")
    found = check_clone(repo)
    assert any(line.startswith("secret scan:") and "settings.py" in line for line in found), found


# Rules of an even byte count, so git can read them as UTF-16LE when the attribute comes first.
RULES = {
    "ignored file": ("*.vault\n", "a.vault", "tracked although .gitignore excludes it"),
    "exception": ("!ab.key\n", None, "exception '!ab.key' beyond the listed seeds"),
}


@pytest.mark.parametrize("folder", ["", "sub/"], ids=["root", "nested"])
@pytest.mark.parametrize("order", ["attributes first", "attributes after"])
@pytest.mark.parametrize("encoding", ["UTF-7", "UTF-16LE"])
@pytest.mark.parametrize("kind", RULES)
def test_ignore_rules_hold_as_committed_and_as_checked_out(
    tmp_path: Path, kind: str, encoding: str, order: str, folder: str
) -> None:
    """A tracked `.gitattributes` re-encodes the `.gitignore` checkout. Committed after the rules,
    it leaves the blob plain and the checkout garbled; committed first, git reads the author's
    plain rules as that encoding, so a UTF-16LE blob holds them garbled while every clone checks
    out plain rules. The rules are refused in whichever form holds them."""
    rules, planted, expected = RULES[kind]
    repo = tmp_path / "planted"
    repo.mkdir()
    git(repo, "init", "--quiet")
    (repo / "README.md").write_text("A clean file.\n")
    attributes = f".gitignore working-tree-encoding={encoding}\n"
    if order == "attributes first":
        (repo / ".gitattributes").write_text(attributes)
        git(repo, "add", ".gitattributes", "README.md")
        git(repo, "commit", "--quiet", "-m", "encode the rules")
    (repo / folder).mkdir(exist_ok=True)
    (repo / folder / ".gitignore").write_bytes(rules.encode())
    git(repo, "add", "-A")
    if planted:
        (repo / folder / planted).write_text("TOKEN=placeholder\n")
        git(repo, "add", "-f", folder + planted)
    git(repo, "commit", "--quiet", "-m", "rules")
    if order == "attributes after":
        (repo / ".gitattributes").write_text(attributes)
        git(repo, "add", ".gitattributes")
        git(repo, "commit", "--quiet", "-m", "encode the rules")
    shown = f"{folder}{planted}" if planted else f"{folder}.gitignore"
    found = check_clone(repo)
    assert any(line.startswith(shown + ":") and expected in line for line in found), found


def test_an_exception_after_a_byte_order_mark_fails_the_check(tmp_path: Path) -> None:
    """git skips a UTF-8 byte-order mark before a `.gitignore`'s first rule."""
    repo = repo_with(tmp_path, "doc.md", "clean\n", rules=lambda text: "\ufeff!ab.key\n" + text)
    found = check_clone(repo)
    assert ".gitignore:1: exception '!ab.key' beyond the listed seeds" in found, found


def files_under(folder: Path) -> dict[str, bytes]:
    return {str(path): path.read_bytes() for path in folder.rglob("*") if path.is_file()}


def test_a_symlinked_gitignore_is_refused_and_never_written_through(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / ".gitignore").write_text("left alone\n")
    before = files_under(outside)
    repo = repo_with(tmp_path, "doc.md", "clean\n")
    (repo / "sub").mkdir()
    (repo / "sub" / ".gitignore").symlink_to(outside / ".gitignore")
    git(repo, "add", "sub/.gitignore")
    git(repo, "commit", "--quiet", "-m", "a linked rules file")
    found = check_clone(repo)
    assert "sub/.gitignore: a .gitignore that is not a regular file" in found, found
    assert files_under(outside) == before


def test_a_symlinked_parent_in_a_malformed_tree_is_never_written_through(tmp_path: Path) -> None:
    """A tree naming `sub` twice, as a folder holding a `.gitignore` and then as a link to a folder
    outside, checks out `sub` as the link; the check writes nothing there."""
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / ".gitignore").write_text("left alone\n")
    before = files_under(outside)
    repo = tmp_path / "malformed"
    repo.mkdir()
    git(repo, "init", "--quiet")

    def store(data: bytes, kind: str = "blob") -> bytes:
        oid = subprocess.run(
            [GIT, "-C", str(repo), "hash-object", "-t", kind, "--literally", "-w", "--stdin"],
            input=data,
            capture_output=True,
            check=True,
        ).stdout.strip()
        return bytes.fromhex(oid.decode())

    def entry(mode: bytes, name: bytes, oid: bytes) -> bytes:
        return mode + b" " + name + b"\0" + oid

    sub = store(entry(b"100644", b".gitignore", store(b"*.vault\n")), "tree")
    link = store(str(outside).encode())
    readme = store(b"A clean file.\n")
    root = entry(b"100644", b"README.md", readme) + entry(b"40000", b"sub", sub)
    root += entry(b"120000", b"sub", link)
    commit = subprocess.run(
        [GIT, "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.com"]
        + ["commit-tree", store(root, "tree").hex(), "-m", "malformed"],
        capture_output=True,
        check=True,
        text=True,
    ).stdout.strip()
    git(repo, "update-ref", "HEAD", commit)
    with contextlib.suppress(OSError):
        check_clone(repo)
    assert files_under(outside) == before


@pytest.mark.parametrize("where", ["parent folder", "absolute path", "linked folder"])
def test_a_blob_is_never_written_outside_its_folder(tmp_path: Path, where: str) -> None:
    escaped = tmp_path / "escaped"
    escaped.mkdir()
    root = tmp_path / "fresh"
    root.mkdir()
    (root / "link").symlink_to(escaped)
    name = {
        "parent folder": "../escaped/.gitignore",
        "absolute path": f"{escaped}/.gitignore",
        "linked folder": "link/.gitignore",
    }[where]
    with pytest.raises(RuntimeError):
        fresh_clone.write_inside(root, name, b"*\n")
    assert files_under(escaped) == {}


def test_only_the_trees_own_ignore_rules_count(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The machine's `core.excludesFile` is not the tree's: a clean tree passes whatever it says."""
    excludes = tmp_path / "excludes"
    excludes.write_text("README.md\n")
    config = tmp_path / "gitconfig"
    config.write_text(f"[core]\n\texcludesFile = {excludes}\n")
    repo = repo_with(tmp_path, "doc.md", "clean\n")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    assert check_clone(repo) == []


@pytest.mark.parametrize("name", ["--version", "--exclude-lines=.", "--exclude-files=.*"])
def test_a_file_named_like_an_option_leaves_the_secret_scan_on(tmp_path: Path, name: str) -> None:
    plant = 'k = "' + "AK" + "IA" + "Z7Q3M9XK2PL8V4RT" + '"\n'
    repo = repo_with(tmp_path, "settings.py", plant)
    (repo / name).write_text("x\n")
    git(repo, "add", "--", name)
    git(repo, "commit", "--quiet", "-m", "a file named like an option")
    found = check_clone(repo)
    assert any(line.startswith("secret scan:") and "settings.py" in line for line in found), found
