"""`tests/options_check.py`, which `tests/conftest.py` runs on every pytest run.

Checked:
- the repository's options pass, each way of selecting other tests in OPTIONS is named, and so
  is a marker whose name holds `or`, after a child pytest shows that it adds a test;
- the hook stops a run on a problem, and a run in the repository given `-p tests.options_check`
  as well runs (`tests/conftest.py` registers the module only when it is not registered yet);
- this run carries the conftest check, also when pytest is given the files through a symlink;
- a conftest holding `collect_ignore` fails a run in each of the forms in FORMS, at the root and
  nested, in one process and under pytest-xdist, and a comment naming it does not.

Stated limits, each run here so the prose that names them stays true: a conftest that unregisters
the check, and one that sets the attribute during collection and removes it before collection
ends, still drop a test with exit 0 (LEFT_OUT). A conftest's collection hooks and the options on
the command line are not run here; `tests/options_check.py` names them."""

import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests import conftest, options_check
from tests.options_check import problems

REPO = Path(__file__).resolve().parents[1]


def copy_of_options(tmp_path: Path) -> Path:
    """A folder holding the repository's `pyproject.toml`."""
    shutil.copy(REPO / "pyproject.toml", tmp_path / "pyproject.toml")
    return tmp_path


def test_the_repositorys_options_pass() -> None:
    assert problems(REPO, REPO / "pyproject.toml") == []


# A test the default `-m` deselects; each line on its own, so no line reads as an email address.
LIVE_TEST = """import pytest


@pytest.mark.bigquery_persona
def test_live():
    pass
"""


OPTIONS = [
    ("and not pages and", "and pages and", "-m expression"),
    (" and not bigquery_persona", "", "-m expression"),
    ('"-ra", "-m",', '"-ra", "-k", "not x", "-m",', "addopts"),
    ('"-ra", "-m",', '"-ra", "--deselect=tests/test_glossary.py", "-m",', "addopts"),
    ('"-ra", "-m",', '"-ra", "-mnot stack", "-m",', "addopts"),
    ('"-ra", "-m",', '"-ra", "-k",', "addopts"),
    ('testpaths = ["tests"]', 'testpaths = ["tests/platform"]', "testpaths"),
    ('testpaths = ["tests"]', 'testpaths = ["tests", "platform"]', "testpaths"),
    (
        'testpaths = ["tests"]',
        'testpaths = ["tests"]\nnorecursedirs = ["semantics"]',
        "settings",
    ),
    ('empty_parameter_set_mark = "fail_at_collect"', "", "empty_parameter_set_mark"),
]


@pytest.mark.parametrize(
    ("old", "new", "named"),
    OPTIONS,
    ids=[
        "a term inverted",
        "a term dropped",
        "-k",
        "--deselect",
        "a second -m",
        "-k for -m",
        "testpaths narrowed",
        "testpaths widened",
        "norecursedirs",
        "no empty mark",
    ],
)
def test_each_way_of_selecting_other_tests_is_named(
    tmp_path: Path, old: str, new: str, named: str
) -> None:
    repo = copy_of_options(tmp_path)
    text = (repo / "pyproject.toml").read_text()
    assert text.count(old) == 1, f"pyproject.toml no longer holds {old!r} once"
    (repo / "pyproject.toml").write_text(text.replace(old, new))
    (found,) = problems(repo, repo / "pyproject.toml")
    assert named in found


def test_another_options_file_is_named(tmp_path: Path) -> None:
    repo = copy_of_options(tmp_path)
    (repo / "pytest.ini").write_text("[pytest]\n")
    assert problems(repo, repo / "pytest.ini") == [
        f"pytest read its options from {repo / 'pytest.ini'}, not from {repo / 'pyproject.toml'}"
    ]


def hermetic_pytest(
    tmp_path: Path, cwd: Path, *arguments: str, importable: Path | None = None
) -> subprocess.CompletedProcess[str]:
    """pytest run in `cwd` with none of this run's variables: its PATH holds only a gcloud, bq and
    gsutil that log their call and fail, gcloud's configuration is empty, and it gets no
    credential, proxy, GCP, `LEDGER_LAB_` or `PYTEST_` variable; `importable` goes on its
    PYTHONPATH. The test fails if the child ran one of the three tools."""
    tools, ran, home = tmp_path / "tools", tmp_path / "tools-ran", tmp_path / "home"
    tools.mkdir(exist_ok=True)
    home.mkdir(exist_ok=True)
    for name in ("gcloud", "bq", "gsutil"):
        (tools / name).write_text(f'#!/bin/sh\necho "$0 $*" >> {shlex.quote(str(ran))}\nexit 1\n')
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


def test_the_hook_stops_a_run_on_a_problem() -> None:
    with pytest.raises(pytest.UsageError, match="pytest's options: pytest read its options"):
        conftest.pytest_configure(SimpleNamespace(inipath=None))  # type: ignore[arg-type]


def test_this_run_carries_the_conftest_check(request: pytest.FixtureRequest) -> None:
    manager = request.config.pluginmanager
    assert manager.is_registered(options_check)
    check = manager.get_plugin("conftest collect_ignore check")
    assert isinstance(check, options_check.ConftestIgnores)
    assert REPO / "tests" / "conftest.py" in {Path(p).resolve() for p in check.conftests}


def test_the_conftest_check_is_found_through_a_symlinked_path(tmp_path: Path) -> None:
    """pytest keeps the path it is given in each conftest's registration name, unresolved."""
    link = tmp_path / "link"
    link.symlink_to(REPO, target_is_directory=True)
    node = f"{link}/tests/test_pytest_options.py::test_this_run_carries_the_conftest_check"
    done = hermetic_pytest(tmp_path, tmp_path, node)
    assert done.returncode == 0, (done.stdout + done.stderr)[-2000:]
    assert "1 passed" in done.stdout


def test_a_run_in_the_repository_given_the_check_as_a_plugin_runs(tmp_path: Path) -> None:
    """`-p tests.options_check` registers the module before `tests/conftest.py` would, and the
    conftest leaves it so: registering it a second time stops the run with an internal error."""
    done = hermetic_pytest(
        tmp_path, REPO, "-p", "tests.options_check", "--collect-only", "tests/test_glossary.py"
    )
    assert done.returncode == 0, (done.stdout + done.stderr)[-2000:]
    assert "tests/test_glossary.py::" in done.stdout


DROPS = 'collect_ignore = ["test_dropped.py"]'
FORMS = {
    "assignment": DROPS,
    "glob": 'collect_ignore_glob = ["*dropped*"]',
    "unpacking": 'collect_ignore, _x = ["test_dropped.py"], 0',
    "walrus": '(collect_ignore := ["test_dropped.py"])',
    "globals update": 'globals().update(collect_ignore=["test_dropped.py"])',
    "module attribute": f"import sys\nsys.modules[__name__].{DROPS}",
    "import": "from ignores import collect_ignore",
    "star import": "from ignores import *",
    "built name": 'globals()["collect_" + "ignore"] = ["test_dropped.py"]',
    "f-string": 'part = "ignore"\nglobals()[f"collect_{part}"] = ["test_dropped.py"]',
    "exec": f"exec({DROPS!r})",
    "module getattr": (
        "def __getattr__(name):\n"
        '    if name == "collect_ignore":\n'
        '        return ["test_dropped.py"]\n'
        "    raise AttributeError(name)"
    ),
    "deleted once collected": (
        f"import sys\n\n{DROPS}\n\n\ndef pytest_collection_modifyitems():\n"
        "    del sys.modules[__name__].collect_ignore"
    ),
    "set while collecting": (
        f"import sys\n\n\ndef pytest_collectstart(collector):\n    sys.modules[__name__].{DROPS}"
    ),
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
    name = "collect_ignore_glob" if "_glob" in code else "collect_ignore"
    assert f"pytest's options: conftest.py sets {name}" in checked.stdout
    assert " passed" not in checked.stdout


@pytest.mark.parametrize("workers", [[], ["-n", "2"]], ids=["one process", "xdist"])
def test_a_nested_conftest_loaded_while_collecting_fails_the_run(
    tmp_path: Path, workers: list[str]
) -> None:
    project = project_with(tmp_path, "tests/sub", DROPS)
    unchecked = child_pytest(project, *workers)
    assert unchecked.returncode == 0, unchecked.stdout[-2000:]
    assert "2 passed" in unchecked.stdout, "the nested conftest does not leave a test out"
    checked = child_pytest(project, "-p", "tests.options_check", *workers)
    assert checked.returncode == (1 if workers else 2), checked.stdout[-2000:]
    assert "pytest's options: tests/sub/conftest.py sets collect_ignore" in checked.stdout
    assert " passed" not in checked.stdout


def test_a_comment_naming_collect_ignore_does_not_stop_a_run(tmp_path: Path) -> None:
    project = project_with(tmp_path, "tests/sub", f"# {DROPS}")
    checked = child_pytest(project, "-p", "tests.options_check", "-n", "2")
    assert checked.returncode == 0, checked.stdout[-2000:]
    assert "3 passed" in checked.stdout


# Routes the check leaves out, each named by the phrase its prose uses for it.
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
def test_each_route_the_check_leaves_out_drops_a_test_and_is_named(
    tmp_path: Path, route: str
) -> None:
    (tmp_path / "project").mkdir()
    project = project_with(tmp_path / "project", ".", LEFT_OUT[route])
    checked = hermetic_pytest(tmp_path, project, "-p", "tests.options_check", importable=REPO)
    assert checked.returncode == 0, checked.stdout[-2000:]
    assert "2 passed" in checked.stdout, "the route no longer drops a test: change the prose"
    assert "pytest's options" not in checked.stdout
    (line,) = [
        line
        for line in (REPO / "ARCHITECTURE.md").read_text().splitlines()
        if line.startswith("- **A conftest's `collect_ignore`")
    ]
    for where, text in [
        ("ARCHITECTURE.md", line),
        ("tests/options_check.py", options_check.__doc__ or ""),
        ("this module", __doc__ or ""),
    ]:
        assert route in " ".join(text.split()), f"{where} does not name the route"
