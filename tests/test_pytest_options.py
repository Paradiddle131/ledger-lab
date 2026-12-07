"""`tests/options_check.py`, which `tests/conftest.py` runs on every pytest run.

A marker whose name holds `or` is refused, and a conftest holding `collect_ignore` fails the run.
"""

import os
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests import conftest
from tests.options_check import problems

REPO = Path(__file__).resolve().parents[1]


def copy_of_options(tmp_path: Path) -> Path:
    """A folder holding the repository's `pyproject.toml`."""
    shutil.copy(REPO / "pyproject.toml", tmp_path / "pyproject.toml")
    return tmp_path


# A test the default `-m` deselects; each line on its own, so no line reads as an email address.
LIVE_TEST = """import pytest


@pytest.mark.bigquery_persona
def test_live():
    pass
"""


def hermetic_pytest(
    tmp_path: Path, cwd: Path, *arguments: str, importable: Path | None = None
) -> subprocess.CompletedProcess[str]:
    """pytest run in `cwd` with none of this run's variables: its PATH holds only a gcloud, bq and
    gsutil that log their call and fail. The test fails if the child ran one of the three tools."""
    tools, ran, home = tmp_path / "tools", tmp_path / "tools-ran", tmp_path / "home"
    tools.mkdir(exist_ok=True)
    home.mkdir(exist_ok=True)
    for name in ("gcloud", "bq", "gsutil"):
        (tools / name).write_text(f'#!/bin/sh\necho "$0 $*" >> {ran}\nexit 1\n')
        (tools / name).chmod(0o755)
    env = {"PATH": str(tools), "HOME": str(home), "CLOUDSDK_CONFIG": str(home)}
    if importable is not None:
        env["PYTHONPATH"] = str(importable)
    done = subprocess.run(  # noqa: S603
        [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", *arguments],
        capture_output=True,
        text=True,
        cwd=cwd,
        env=env,
        timeout=300,
        check=False,
    )
    assert not ran.exists(), ran.read_text()
    return done


def test_a_marker_whose_name_holds_or_is_named(tmp_path: Path) -> None:
    """Declared beside `x`, a marker named `x or bigquery_persona`, with a `not` term for each,
    makes the expression end `and not x and not x or bigquery_persona`, which selects every
    bigquery_persona test."""
    project = tmp_path / "project"
    project.mkdir()
    copy_of_options(project)
    text = (project / "pyproject.toml").read_text()
    for old, new in (
        ("markers = [\n", 'markers = [\n  "x: a probe",\n  "x or bigquery_persona: a probe",\n'),
        (
            ' and not bigquery_persona",',
            ' and not bigquery_persona and not x and not x or bigquery_persona",',
        ),
    ):
        assert text.count(old) == 1, f"pyproject.toml no longer holds {old!r} once"
        text = text.replace(old, new)
    (project / "pyproject.toml").write_text(text)
    (project / "tests").mkdir()
    (project / "tests" / "test_live.py").write_text(LIVE_TEST)
    collected = hermetic_pytest(tmp_path, project, "--collect-only")
    assert collected.returncode == 0, collected.stdout[-2000:]
    assert "tests/test_live.py::test_live" in collected.stdout, "the name does not add the test"
    assert problems(project, project / "pyproject.toml") == [
        "markers not declared by a bare name: ['x or bigquery_persona']"
    ]


DROPS = 'collect_ignore = ["test_dropped.py"]'
FORMS = {
    "assignment": DROPS,
    "import": "from ignores import collect_ignore",
}


def child_pytest(project: Path, *arguments: str) -> subprocess.CompletedProcess[str]:
    """pytest run in `project`, with this repository importable so `-p tests.options_check` loads
    the check `tests/conftest.py` registers, and no `PYTEST_` variable of this run."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("PYTEST_")}
    return subprocess.run(  # noqa: S603
        [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", *arguments],
        capture_output=True,
        text=True,
        cwd=project,
        env={**env, "PYTHONPATH": str(REPO)},
        timeout=120,
        check=False,
    )


def project_with(root: Path, folder: str, conftest_code: str) -> Path:
    """A project of three tests, `test_dropped.py` in `folder` beside a conftest holding
    `conftest_code` and a module `ignores` it can import `collect_ignore` from."""
    (root / "pytest.ini").write_text("[pytest]\n")
    (root / "test_kept.py").write_text("def test_kept():\n    pass\n")
    where = root / folder
    where.mkdir(parents=True, exist_ok=True)
    (where / "test_dropped.py").write_text("def test_dropped():\n    pass\n")
    (where / "test_beside.py").write_text("def test_beside():\n    pass\n")
    (where / "ignores.py").write_text(DROPS + "\n")
    (where / "conftest.py").write_text(conftest_code + "\n")
    return root


@pytest.mark.parametrize("code", FORMS.values(), ids=FORMS.keys())
def test_each_way_of_binding_collect_ignore_fails_the_run(tmp_path: Path, code: str) -> None:
    project = project_with(tmp_path, ".", code)
    unchecked = child_pytest(project)
    assert unchecked.returncode == 0, unchecked.stdout[-2000:]
    assert "2 passed" in unchecked.stdout, "the form does not make pytest leave a test out"
    checked = child_pytest(project, "-p", "tests.options_check")
    assert checked.returncode == pytest.ExitCode.INTERRUPTED, checked.stdout[-2000:]
    assert " passed" not in checked.stdout


# Routes the check leaves out: each still drops a test and runs with no options problem.
LEFT_OUT = {
    "unregisters the check": (
        f"{DROPS}\n\n\ndef pytest_sessionstart(session):\n"
        "    manager = session.config.pluginmanager\n"
        '    manager.unregister(manager.get_plugin("conftest collect_ignore check"))'
    ),
    "removes it before collection ends": (
        "def pytest_collectstart(collector):\n"
        '    globals()["collect_ignore"] = ["test_dropped.py"]\n\n\n'
        "def pytest_collection_modifyitems():\n"
        '    globals().pop("collect_ignore", None)'
    ),
}


@pytest.mark.parametrize("route", LEFT_OUT)
def test_each_route_the_check_leaves_out_drops_a_test(tmp_path: Path, route: str) -> None:
    (tmp_path / "project").mkdir()
    project = project_with(tmp_path / "project", ".", LEFT_OUT[route])
    checked = hermetic_pytest(tmp_path, project, "-p", "tests.options_check", importable=REPO)
    assert checked.returncode == 0, checked.stdout[-2000:]
    assert "2 passed" in checked.stdout, "the route no longer drops a test: change the prose"


def test_the_hook_stops_a_run_on_a_problem() -> None:
    with pytest.raises(pytest.UsageError, match="pytest's options: pytest read its options"):
        conftest.pytest_configure(SimpleNamespace(inipath=None))  # type: ignore[arg-type]
