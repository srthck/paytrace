from __future__ import annotations

import hashlib


def stable_id(*parts: str, length: int = 32) -> str:
    value = "|".join(parts).encode("utf-8")
    return hashlib.sha256(value).hexdigest()[:length]


def payload_hash(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()

