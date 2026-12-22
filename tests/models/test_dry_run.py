"""`models/dry_run.py` over a stub `uv`: what it asks, when it fails and what it keeps in."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

from tests.models.dbt_build import PROJECT

LAB = "example-lab-project"
FLAGS = "--project-dir models --profiles-dir models --target bigquery --threads 16"
COMPILE = f"dbt -q compile {FLAGS} in projects/<project>"
DRY_RUN = f"dbt-dry-run --target-path <folder> {FLAGS} in projects/<project>"
FAKE_UV = """#!{python}
import os, sys
assert "LEDGER_LAB_HASH_KEY" not in os.environ
step = " ".join(sys.argv[sys.argv.index("dbt-dry-run==0.10.3") + 1:])
print(step.replace(os.environ["DBT_TARGET_PATH"], "<folder>"), end=" ")
print("in projects/" + os.environ["LEDGER_LAB_GCP_PROJECT"])
sys.exit(step.startswith("{fails} "))
"""


def dry_run(tmp_path: Path, fails: str, **lab: str) -> subprocess.CompletedProcess[str]:
    uv = tmp_path / "uv"
    uv.write_text(FAKE_UV.format(python=sys.executable, fails=fails))
    uv.chmod(0o755)
    env = {k: v for k, v in os.environ.items() if k != "GCP_PROJECT"}
    env |= {"UV": str(uv), "LEDGER_LAB_GCP_PROJECT": LAB, "LEDGER_LAB_HASH_KEY": "a-key"} | lab
    return subprocess.run(
        [sys.executable, str(PROJECT / "dry_run.py")],
        capture_output=True,
        text=True,
        check=False,
        env=env,
    )


@pytest.mark.parametrize(
    ("fails", "code", "steps"),
    [
        ("nothing", 0, [COMPILE, DRY_RUN]),
        ("dbt", 1, [COMPILE]),
        ("dbt-dry-run", 1, [COMPILE, DRY_RUN]),
    ],
)
def test_a_failed_step_fails_the_dry_run_and_no_output_names_the_project(
    tmp_path: Path, fails: str, code: int, steps: list[str]
) -> None:
    run = dry_run(tmp_path, fails)
    assert run.returncode == code, run.stderr
    assert run.stdout.splitlines()[::2] == steps
    assert LAB not in run.stderr


def test_in_another_labs_session_nothing_is_asked(tmp_path: Path) -> None:
    run = dry_run(tmp_path, "nothing", GCP_PROJECT="another-lab")
    assert run.returncode != 0
    assert run.stdout == ""
