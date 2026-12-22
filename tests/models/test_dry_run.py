"""`models/dry_run.py` over a stub `uv`: a refused query fails it, the project's name stays out."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

from tests.models.dbt_build import PROJECT

LAB = "example-lab-project"
FAKE_UV = f"""#!{sys.executable}
import os, sys
step = "dbt-dry-run" if "dbt-dry-run" in sys.argv else "compile"
print(step, "in projects/" + os.environ["LEDGER_LAB_GCP_PROJECT"])
sys.exit(step == os.environ["FAKE_FAILS"])
"""


@pytest.mark.parametrize(
    ("fails", "code", "steps"),
    [
        ("nothing", 0, ["compile", "dbt-dry-run"]),
        ("compile", 1, ["compile"]),
        ("dbt-dry-run", 1, ["compile", "dbt-dry-run"]),
    ],
)
def test_a_failed_step_fails_the_dry_run_and_no_output_names_the_project(
    tmp_path: Path, fails: str, code: int, steps: list[str]
) -> None:
    uv = tmp_path / "uv"
    uv.write_text(FAKE_UV)
    uv.chmod(0o755)
    env = {k: v for k, v in os.environ.items() if k != "GCP_PROJECT"}
    env |= {"UV": str(uv), "LEDGER_LAB_GCP_PROJECT": LAB, "FAKE_FAILS": fails}
    run = subprocess.run(
        [sys.executable, str(PROJECT / "dry_run.py")],
        capture_output=True,
        text=True,
        check=False,
        env=env,
    )
    assert run.returncode == code, run.stderr
    assert run.stdout.splitlines()[::2] == [f"{step} in projects/<project>" for step in steps]
    assert LAB not in run.stderr
