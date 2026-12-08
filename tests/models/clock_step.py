"""Runs a dbt-family command with the parse clock stepped back, to reproduce a manifest failure.

Usage: `python clock_step.py <count file> <stepped runs> dbt|gate|bigquery <args>`.
"""

import importlib.util
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
# Far beyond any parse's length, so every node predates the loader's start.
AHEAD = 1000.0
GATE = {"gate": "--parse", "bigquery": "--bigquery-parse"}


def step_back() -> None:
    from dbt.parser import manifest

    made = manifest.ManifestLoader.__init__

    def init(self: manifest.ManifestLoader, *args: object, **kwargs: object) -> None:
        made(self, *args, **kwargs)  # pyright: ignore[reportArgumentType]
        self.started_at += AHEAD

    manifest.ManifestLoader.__init__ = init  # pyright: ignore[reportAttributeAccessIssue]


def main(argv: list[str]) -> int:
    # dbt loads every top-level `dbt_*` module it finds as a plugin.
    # This folder's `dbt_build.py` cannot load under the `bigquery` group, so it is dropped.
    sys.path[:] = [entry for entry in sys.path if Path(entry or ".").resolve() != HERE]
    count, stepped, kind, *rest = argv
    runs = Path(count)
    with runs.open("a") as file:
        file.write("run\n")
    if len(runs.read_text().splitlines()) <= int(stepped):
        step_back()
    if kind in GATE:
        spec = importlib.util.spec_from_file_location(
            "versions", REPO / "semantics" / "versions.py"
        )
        assert spec is not None and spec.loader is not None
        versions = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(versions)
        return versions.main([GATE[kind], *rest])
    from dbt.cli.main import cli

    sys.argv = ["dbt", *rest]
    cli()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
