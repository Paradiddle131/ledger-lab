"""The owner's signed access review (`access/signoff.py`): a current, signed review passes; an
unsigned, forged, outdated or overdue one is refused."""

import base64
import json
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import (
    Encoding,
    NoEncryption,
    PrivateFormat,
    PublicFormat,
)

from access.signoff import INTERVAL, Stale, sign, verify
from workflow import approval
from workflow.dsse import seal

REPO = Path(__file__).resolve().parents[2]
KEY = Ed25519PrivateKey.generate()
NOW = datetime(2026, 12, 13, tzinfo=UTC)


def test_a_signed_current_review_passes() -> None:
    verify(KEY.public_key(), [sign(KEY, "review", NOW)], "review", NOW + INTERVAL)


@pytest.mark.parametrize(
    ("records", "review", "at", "message"),
    [
        ([], "review", NOW, "no access review"),
        ([sign(Ed25519PrivateKey.generate(), "review", NOW)], "review", NOW, "signature"),
        (
            [{**sign(KEY, "review", NOW), "at": (NOW + timedelta(days=1)).isoformat()}],
            "review",
            NOW,
            "signature",
        ),
        ([sign(KEY, "review", NOW)], "the grants moved", NOW, "changed"),
        ([sign(KEY, "review", NOW)], "review", NOW + INTERVAL + timedelta(seconds=1), "older"),
        (
            [sign(KEY, "review", NOW - 2 * INTERVAL), sign(KEY, "old", NOW)],
            "review",
            NOW,
            "changed",
        ),
        ([sign(KEY, "review", NOW + timedelta(days=1))], "review", NOW, "future"),
        ([{"at": NOW.isoformat(), "review": "x"}], "review", NOW, "signature"),
    ],
    ids=[
        "unsigned",
        "another key",
        "date moved",
        "grants changed",
        "overdue",
        "newest outdated",
        "dated ahead",
        "no signature",
    ],
)
def test_a_stale_or_forged_review_is_refused(
    records: list[dict[str, str]], review: str, at: datetime, message: str
) -> None:
    with pytest.raises(Stale, match=message):
        verify(KEY.public_key(), records, review, at)


def test_the_command_signs_todays_review_and_verifies_it(tmp_path: Path) -> None:
    private, public = tmp_path / "key.pem", tmp_path / "key.pub"
    private.write_bytes(KEY.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption()))
    public.write_bytes(
        KEY.public_key().public_bytes(Encoding.PEM, PublicFormat.SubjectPublicKeyInfo)
    )
    records = tmp_path / "reviews.jsonl"

    def run(*args: str) -> int:
        command = [sys.executable, "-m", "access.signoff", *args]
        return subprocess.run(command, cwd=REPO, timeout=120, check=False).returncode

    assert run("verify", str(records), "--public-key", str(public)) == 1
    assert run("sign", str(records), "--key", str(private)) == 0
    assert run("verify", str(records), "--public-key", str(public)) == 0
    assert set(json.loads(records.read_text())) == {"at", "review", "signature"}


def test_an_approvals_envelope_is_refused_as_an_access_review() -> None:
    record = sign(KEY, "review", NOW)
    payload = base64.b64decode(record["signature"]["payload"])
    other = seal(KEY, approval.PAYLOAD_TYPE, payload)
    with pytest.raises(Stale, match="signature"):
        verify(KEY.public_key(), [record | {"signature": other}], "review", NOW)
