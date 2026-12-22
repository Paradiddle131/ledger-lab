"""Has BigQuery plan the models and data tests, billing nothing; exits 1 when it refuses one.

Only `landed` tables are read live.
"""

import os
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(REPO), str(REPO / "platform")]
from gcp_project import lab_project  # noqa: E402
from group_env import uv  # noqa: E402

from models.contracts.warehouse import engine_environment  # noqa: E402

# Outside the lock, whose tenacity it refuses.
TOOL = "dbt-dry-run==0.10.3"
UV_RUN = ("run", "-q", "--isolated", "--locked", "--group", "bigquery", "--with", TOOL)
PROJECT = ("--project-dir", "models", "--profiles-dir", "models", "--target", "bigquery")


def main() -> int:
    project = lab_project()
    with tempfile.TemporaryDirectory(prefix="dry-run-") as folder:
        env = engine_environment(os.environ) | {
            "LEDGER_LAB_BQ_LOCATION": os.environ.get("LEDGER_LAB_BQ_LOCATION", ""),
            "DBT_TARGET_PATH": folder,
            "DBT_LOG_PATH": folder,
        }
        for step in (("dbt", "-q", "compile"), ("dbt-dry-run", "--target-path", folder)):
            run = subprocess.run(  # noqa: S603
                [uv(), *UV_RUN, *step, *PROJECT, "--threads", "16"],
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
