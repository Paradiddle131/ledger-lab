"""Asks BigQuery to plan every model and test without running it, so SQL it refuses fails here.

A dry run bills nothing. dbt-dry-run stands each upstream model in by its planned columns, so the
last build's tables are not read; the `landed` tables are.

Run `uv run python models/dry_run.py`; exits 1 when BigQuery refuses a query.
"""

import os
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "platform"))
from gcp_project import lab_project  # noqa: E402

# Laid over the locked environment: it needs an older tenacity than the lock's.
TOOL = "dbt-dry-run==0.10.3"
UV_RUN = ("run", "-q", "--isolated", "--locked", "--group", "bigquery", "--with", TOOL)
PROJECT = ("--project-dir", "models", "--profiles-dir", "models", "--target", "bigquery")


def main() -> int:
    project = lab_project()
    with tempfile.TemporaryDirectory(prefix="dry-run-") as folder:
        env = os.environ | {"DBT_TARGET_PATH": folder, "DBT_LOG_PATH": folder}
        for step in (("dbt", "-q", "compile"), ("dbt-dry-run", "--target-path", folder)):
            run = subprocess.run(  # noqa: S603
                [os.environ.get("UV", "uv"), *UV_RUN, *step, *PROJECT, "--threads", "16"],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                check=False,
                cwd=REPO,
                env=env,
            )
            print(run.stdout.replace(project, "<project>"), flush=True)
            if run.returncode != 0:
                return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
