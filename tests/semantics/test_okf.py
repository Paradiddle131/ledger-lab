"""The OKF bundle (`semantics/okf/`) passes OKF's own validator, fetched at a pinned commit."""

import hashlib
import subprocess
import sys
from pathlib import Path

import httpx

from semantics import bundle

REPO = Path(__file__).resolve().parents[2]
VALIDATOR = (
    "https://raw.githubusercontent.com/open-knowledge-format/open-knowledge-format/"
    "dfef2d1572aba0f9a1b7d305f6cf02836b62cce1/skills/okf-generate/scripts/validate.py"
)
SHA256 = (  # pragma: allowlist secret
    "7f92df7d6a2118a5b7e5c388aa97de48f6ad31b942abc9e2fc7d344830661f49"  # pragma: allowlist secret
)


def test_the_bundle_passes_okfs_validator_with_no_warning(tmp_path: Path) -> None:
    script = httpx.get(VALIDATOR, timeout=60, follow_redirects=True).raise_for_status().content
    assert hashlib.sha256(script).hexdigest() == SHA256
    (tmp_path / "validate.py").write_bytes(script)
    run = subprocess.run(  # noqa: S603
        [sys.executable, "-I", "validate.py", str(REPO / bundle.BUNDLE), "--strict"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
    )
    assert run.returncode == 0, run.stdout + run.stderr
