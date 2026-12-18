"""Signed records as DSSE envelopes (Ed25519), the format in-toto and Sigstore tools verify.

`seal` signs a payload under its type; `opened` returns the payload only when the envelope is
signed by the key and carries that type, so a record of one kind never passes as another."""

import copy
from typing import Any

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from securesystemslib.dsse import Envelope
from securesystemslib.exceptions import VerificationError
from securesystemslib.signer import CryptoSigner, SSlibKey  # pyright: ignore[reportPrivateImportUsage]


class Unopened(ValueError):
    pass


def seal(key: Ed25519PrivateKey, payload_type: str, payload: bytes) -> dict[str, Any]:
    envelope = Envelope(payload, payload_type, {})
    envelope.sign(CryptoSigner(key))
    return envelope.to_dict()


def opened(key: Ed25519PublicKey, envelope: Any, payload_type: str) -> bytes:
    try:
        read = Envelope.from_dict(copy.deepcopy(envelope))  # from_dict empties what it reads
        read.verify([SSlibKey.from_crypto(key)], 1)
    except (VerificationError, ValueError, KeyError, TypeError, AttributeError):
        raise Unopened("the signature does not match") from None
    if read.payload_type != payload_type:
        raise Unopened(f"the envelope holds a {read.payload_type!r}, not a {payload_type!r}")
    return read.payload
