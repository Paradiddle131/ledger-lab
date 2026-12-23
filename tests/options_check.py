"""Checks that a plain pytest run selects what `pyproject.toml` says, and stops it otherwise.

`tests/conftest.py` runs `problems` on every run and registers `ConftestIgnores` as a plugin. It
cannot see collection hooks, options given on the command line, or a conftest that unregisters it.
"""

import keyword
import tomllib
from pathlib import Path

import pytest

PLAIN = ["-q", "--strict-markers", "--strict-config", "-ra"]
IGNORES = ("collect_ignore", "collect_ignore_glob")
SETTINGS = {
    "addopts",
    "markers",
    "testpaths",
    "pythonpath",
    "xfail_strict",
    "empty_parameter_set_mark",
    "tmp_path_retention_policy",
}


def problems(repo: Path, inipath: Path | None) -> list[str]:
    """Each way the configuration pytest read lets a plain run select other tests than the
    declared markers leave; empty when it holds."""
    expected = repo / "pyproject.toml"
    if inipath is None or inipath.resolve() != expected.resolve():
        return [f"pytest read its options from {inipath}, not from {expected}"]
    options = tomllib.loads(expected.read_text())["tool"]["pytest"]["ini_options"]
    found: list[str] = []
    addopts = options.get("addopts", [])
    if addopts[:-2] != PLAIN or addopts[-2:-1] != ["-m"]:
        found.append(f"addopts must be {PLAIN} and one -m expression, not {addopts}")
    else:
        declared = sorted(m.split(":", 1)[0].strip() for m in options.get("markers", []))
        terms = sorted(addopts[-1].split(" and "))
        if odd := [m for m in declared if not m.isidentifier() or keyword.iskeyword(m)]:
            found.append(f"markers not declared by a bare name: {odd}")
        elif terms != [f"not {m}" for m in declared]:
            found.append("the -m expression does not leave out exactly the declared markers")
    if unknown := sorted(set(options) - SETTINGS):
        found.append(f"settings that may change what is collected: {', '.join(unknown)}")
    if options.get("testpaths") != ["tests"]:
        found.append(f'testpaths must be ["tests"], not {options.get("testpaths")}')
    if options.get("empty_parameter_set_mark") != "fail_at_collect":
        found.append('empty_parameter_set_mark is not "fail_at_collect"')
    return found


def pytest_configure(config: pytest.Config) -> None:
    """Registers the conftest check, once this module is a plugin: `tests/conftest.py` registers
    it, and a child pytest outside the repository loads it with `-p tests.options_check`."""
    config.pluginmanager.register(ConftestIgnores(config.rootpath), "conftest collect_ignore check")


class ConftestIgnores:
    """Fails a run in which a loaded conftest has `collect_ignore` or `collect_ignore_glob`.

    Nested conftests load during collection, so each is asked when registered and again at the end.
    """

    def __init__(self, root: Path) -> None:
        self.root = root
        self.conftests: dict[str, object] = {}
        self.seen: set[tuple[str, str]] = set()

    def pytest_plugin_registered(self, plugin: object, plugin_name: str) -> None:
        """pytest registers each conftest under its path, and replays this hook for those it
        registered before this plugin; an attribute held here counts though it is deleted later."""
        if Path(plugin_name).name == "conftest.py":
            self.conftests[plugin_name] = plugin
            self.seen |= {(plugin_name, name) for name in IGNORES if hasattr(plugin, name)}

    @pytest.hookimpl(tryfirst=True)
    def pytest_collection_finish(self, session: pytest.Session) -> None:
        """Runs before pytest-xdist's own hook, which sends a worker's collected tests to the
        controller, so a worker sends none."""
        held = {(p, n) for p, mod in self.conftests.items() for n in IGNORES if hasattr(mod, n)}
        if found := sorted(self.seen | held):
            session.items.clear()
        for path, name in found:
            where = self.shown(path)
            session.ihook.pytest_collectreport(
                report=pytest.CollectReport(
                    where, "failed", f"pytest's options: {where} sets {name}", []
                )
            )

    def shown(self, path: str) -> str:
        """The conftest's path from the root directory, or whole when it is outside it."""
        conftest = Path(path)
        return str(conftest.relative_to(self.root)) if conftest.is_relative_to(self.root) else path
