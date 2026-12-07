"""The project environment's installed files (platform/installed_files.py): a file a distribution
recorded and the disk lacks is found, and `make sync` restores the `dbt` namespace's `__init__.py`
that a sync with the `bigquery` group, then one without it, deletes. The sync case runs both syncs
and `make sync` on a copy of the project's lock and Makefile, into an environment of its own under
the test's temporary folder, so no checkout's `.venv` is touched."""

import importlib.metadata
import os
import shutil
import subprocess
from pathlib import Path

import installed_files

REPO = Path(installed_files.__file__).resolve().parents[1]
# What `make sync` reads from the checkout.
COPIED = (
    "pyproject.toml",
    "uv.lock",
    ".python-version",
    "Makefile",
    "platform/installed_files.py",
    "platform/group_env.py",
)


def site(tmp_path: Path, record: str) -> list[importlib.metadata.Distribution]:
    info = tmp_path / "demo-1.0.dist-info"
    info.mkdir()
    (info / "METADATA").write_text("Metadata-Version: 2.1\nName: demo\nVersion: 1.0\n")
    (info / "RECORD").write_text(record)
    return list(importlib.metadata.distributions(path=[str(tmp_path)]))


def test_a_recorded_file_the_disk_lacks_is_named_with_its_distribution(tmp_path: Path) -> None:
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "kept.py").write_text("")
    record = "pkg/kept.py,sha256=x,0\npkg/__init__.py,sha256=y,1\ndemo-1.0.dist-info/RECORD,,\n"
    (dist,) = site(tmp_path, record)
    assert installed_files.missing([dist]) == {"demo": ["pkg/__init__.py"]}


def test_a_distribution_with_every_recorded_file_is_not_named(tmp_path: Path) -> None:
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "__init__.py").write_text("")
    (dist,) = site(tmp_path, "pkg/__init__.py,sha256=y,0\ndemo-1.0.dist-info/RECORD,,\n")
    assert installed_files.missing([dist]) == {}


def run(command: list[str], cwd: Path, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    done = subprocess.run(command, cwd=cwd, env=env, capture_output=True, text=True, check=False)
    assert done.returncode == 0, (
        f"{' '.join(command)}: {done.returncode}\n{done.stdout}{done.stderr}"
    )
    return done


def test_make_sync_after_a_bigquery_sync_leaves_dbt_importable(tmp_path: Path) -> None:
    project = tmp_path / "project"
    for name in COPIED:
        (project / name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(REPO / name, project / name)
    venv = tmp_path / "venv"
    env = {
        k: v for k, v in os.environ.items() if k not in {"VIRTUAL_ENV", "MAKEFLAGS", "MAKELEVEL"}
    }
    env["UV_PROJECT_ENVIRONMENT"] = str(venv)
    uv = installed_files.uv()

    run([uv, "sync", "--locked", "--group", "bigquery"], project, env)
    shared = next(venv.glob("lib/python*/site-packages"))
    owners = sorted(
        info.name.split("-")[0]
        for info in shared.glob("*.dist-info")
        if "\ndbt/__init__.py," in "\n" + (info / "RECORD").read_text()
    )
    # The bigquery group's wheel ships the namespace file too, so the next sync removes it.
    assert owners == ["dbt_bigquery", "dbt_core", "dbt_duckdb"]
    assert (shared / "dbt" / "__init__.py").is_file()

    synced = run(["make", "sync"], project, env)
    # The plain sync inside `make sync` deleted the file, and the repair put it back.
    assert "dbt-core: dbt/__init__.py" in synced.stderr, synced.stderr
    assert "installed files restored" in synced.stderr, synced.stderr
    assert not list(shared.glob("dbt_bigquery-*.dist-info"))

    imported = run(
        [str(venv / "bin" / "python"), "-c", "import dbt; print(dbt.__file__)"], project, env
    )
    assert imported.stdout.strip() == str(shared / "dbt" / "__init__.py")
    checked = run([str(venv / "bin" / "python"), "platform/installed_files.py"], project, env)
    assert checked.stderr == ""
