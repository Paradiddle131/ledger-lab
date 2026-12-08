"""Builds and runs the lock's extra dependency groups in their own environments.

Each group's environment is a folder in uv's cache, shared under a file lock.
`python platform/group_env.py <group> <module>` (`make sync`) builds one and imports `module`.
"""

import fcntl
import hashlib
import os
import shutil
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
FOLDER = "ledger-lab-groups"
KEYED = ("uv.lock", ".python-version")
READY = ".ledger-lab-ready"
# Open lock files, held until exit so a folder in use is never removed.
_HELD: dict[Path, int] = {}


class UnbuiltError(RuntimeError):
    def __init__(self, message: str, stderr: str) -> None:
        super().__init__(message)
        self.stderr = stderr


def uv() -> str:
    return os.environ.get("UV") or shutil.which("uv") or "uv"


def cache_dir() -> Path:
    found = subprocess.run(  # noqa: S603
        [uv(), "cache", "dir"], capture_output=True, text=True, check=False
    )
    if found.returncode != 0 or not found.stdout.strip():
        raise UnbuiltError(
            f"uv could not name its cache (exit status {found.returncode})", found.stderr
        )
    return Path(found.stdout.strip())


def key(group: str, repo: Path = REPO) -> str:
    digest = hashlib.sha256(group.encode())
    for name in KEYED:
        path = repo / name
        digest.update(b"\0" + name.encode() + b"\0")
        digest.update(path.read_bytes() if path.is_file() else b"")
    return f"{group}-{digest.hexdigest()[:16]}"


def executable(folder: Path, name: str) -> Path:
    return folder / "bin" / name


def ready(folder: Path) -> bool:
    return (folder / READY).is_file() and executable(folder, "python").exists()


def build(folder: Path, group: str, repo: Path, offline: bool) -> None:
    (folder / READY).unlink(missing_ok=True)
    env = {k: v for k, v in os.environ.items() if k != "VIRTUAL_ENV"}
    env["UV_PROJECT_ENVIRONMENT"] = str(folder)
    command = [uv(), "sync", "--frozen", "--only-group", group, "--project", str(repo)]
    done = subprocess.run(  # noqa: S603
        [*command, *(["--offline"] if offline else [])],
        capture_output=True,
        text=True,
        check=False,
        cwd=repo,
        env=env,
    )
    if done.returncode != 0 or not executable(folder, "python").exists():
        message = (
            f"uv could not build the {group} group's environment (exit status {done.returncode})"
        )
        raise UnbuiltError(message, done.stderr)
    (folder / READY).write_text("")


def remove_stale(base: Path, group: str, kept: str) -> None:
    for lock in base.glob(f"{group}-*.lock"):
        if lock.stem == kept:
            continue
        try:
            fd = os.open(lock, os.O_RDWR)
        except OSError:
            continue
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            continue
        try:
            folder = base / lock.stem
            (folder / READY).unlink(missing_ok=True)
            shutil.rmtree(folder, ignore_errors=True)
        finally:
            os.close(fd)


def environment(
    group: str, *, offline: bool = True, repo: Path = REPO, base: Path | None = None
) -> Path:
    base = base or cache_dir() / FOLDER
    name = key(group, repo)
    folder = base / name
    if folder in _HELD:
        return folder
    base.mkdir(parents=True, exist_ok=True)
    fd = os.open(base / f"{name}.lock", os.O_RDWR | os.O_CREAT, 0o644)
    try:
        while True:
            fcntl.flock(fd, fcntl.LOCK_SH)
            if ready(folder):
                break
            fcntl.flock(fd, fcntl.LOCK_UN)
            fcntl.flock(fd, fcntl.LOCK_EX)
            if not ready(folder):
                build(folder, group, repo, offline)
            fcntl.flock(fd, fcntl.LOCK_UN)
    except BaseException:
        os.close(fd)
        raise
    _HELD[folder] = fd
    remove_stale(base, group, name)
    return folder


def run_environment(folder: Path, env: dict[str, str]) -> dict[str, str]:
    path = env.get("PATH", "")
    bin_folder = str(executable(folder, ""))
    return env | {
        "PATH": os.pathsep.join(filter(None, [bin_folder, path])),
        "VIRTUAL_ENV": str(folder),
    }


def command(folder: Path, *argv: str) -> list[str]:
    first, *rest = argv
    return [str(executable(folder, first)), *rest]


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print("usage: group_env.py <group> <module>", file=sys.stderr)
        return 2
    group, module = argv
    try:
        folder = environment(group, offline=False)
    except UnbuiltError as e:
        print(f"{e}\n{e.stderr}", file=sys.stderr)
        return 1
    imported = subprocess.run(  # noqa: S603
        command(folder, "python", "-c", f"import {module}"),
        check=False,
        env=run_environment(folder, dict(os.environ)),
    )
    return imported.returncode


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
