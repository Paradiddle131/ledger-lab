"""The owner's signed record of each access review.

`python -m access.signoff sign <records> --key <private key>` appends the date, the review's hash
and a DSSE envelope signing both (`workflow/dsse.py`) to the records file (kept outside git).
`python -m access.signoff verify <records> --public-key <key>` exits 1 unless the newest record
is signed, covers today's review and is under `INTERVAL` old."""

import argparse
import hashlib
import json
import sys
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import rfc8785
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from cryptography.hazmat.primitives.serialization import load_pem_private_key, load_pem_public_key

from access.review import report
from workflow.dsse import Unopened, opened, seal

INTERVAL = timedelta(days=90)
PAYLOAD_TYPE = "application/vnd.ledger-lab.access-review+json"


class Stale(PermissionError):
    pass


def digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def sign(key: Ed25519PrivateKey, review: str, at: datetime) -> dict[str, Any]:
    body = {"at": at.isoformat(), "review": digest(review)}
    return body | {"signature": seal(key, PAYLOAD_TYPE, rfc8785.dumps(body))}


def verify(
    key: Ed25519PublicKey, records: Sequence[dict[str, Any]], review: str, at: datetime
) -> None:
    if not records:
        raise Stale("no access review is signed")
    newest = records[-1]
    try:
        body = {"at": newest["at"], "review": newest["review"]}
        if opened(key, newest["signature"], PAYLOAD_TYPE) != rfc8785.dumps(body):
            raise Unopened("the envelope signs another review or date")
        signed = datetime.fromisoformat(newest["at"])
        age = at - signed
    except (ValueError, KeyError, TypeError):
        raise Stale("the newest access review's signature does not match") from None
    if newest["review"] != digest(review):
        raise Stale("the grants changed since the newest signed access review")
    if age < timedelta(0):
        raise Stale("the newest signed access review is dated in the future")
    if age > INTERVAL:
        raise Stale(f"the newest signed access review is older than {INTERVAL.days} days")


def main(argv: Sequence[str]) -> int:
    parser = argparse.ArgumentParser(prog="python -m access.signoff")
    parser.add_argument("action", choices=["sign", "verify"])
    parser.add_argument("records", type=Path)
    parser.add_argument("--key", type=Path, help="the signer's PEM private key")
    parser.add_argument("--public-key", type=Path, help="the signer's PEM public key")
    a = parser.parse_args(argv)
    now = datetime.now(UTC)
    if a.action == "sign":
        key = load_pem_private_key(a.key.read_bytes(), None)
        if not isinstance(key, Ed25519PrivateKey):
            raise TypeError("the key must be Ed25519")
        with a.records.open("a") as out:
            out.write(json.dumps(sign(key, report(), now)) + "\n")
        return 0
    public = load_pem_public_key(a.public_key.read_bytes())
    if not isinstance(public, Ed25519PublicKey):
        raise TypeError("the key must be Ed25519")
    lines = a.records.read_text().splitlines() if a.records.is_file() else []
    try:
        verify(public, [json.loads(lines[-1])] if lines else [], report(), now)
    except (Stale, json.JSONDecodeError) as refused:
        print(f"access review refused: {refused}", file=sys.stderr)
        return 1
    print("access review signed and current")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
