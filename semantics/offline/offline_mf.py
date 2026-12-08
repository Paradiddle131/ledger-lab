"""Run the MetricFlow command line (`mf`) with its update check off and every network call refused.

Its update check asks PyPI on every run, so this runner replaces it. It runs isolated (`python
-I`), so nothing in the working folder can stand in for a MetricFlow module."""

import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent


def no_newer_release(*_: object, **__: object) -> None:
    return None


def main() -> None:
    sys.path.insert(0, str(HERE))
    from refusal import refuse_the_network  # pyright: ignore[reportMissingImports]

    sys.addaudithook(refuse_the_network)
    import update_checker

    setattr(update_checker.UpdateChecker, "check", no_newer_release)  # noqa: B010
    from dbt_metricflow.cli.main import cli

    cli(args=sys.argv[1:], prog_name="mf")


if __name__ == "__main__":
    main()
