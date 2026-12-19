"""Canonical JSON and the hash formulas that define the chain.

Changing anything in this file changes every hash: treat it as a format spec.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone

GENESIS = "0" * 64


def canonical_json(obj) -> str:
    """Sorted keys, no extra whitespace, UTF-8 kept as-is, no NaN/Infinity."""
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def sha256_hex(data: str | bytes) -> str:
    if isinstance(data, str):
        data = data.encode("utf-8")
    return hashlib.sha256(data).hexdigest()


def entry_hash(seq: int, ts: str, session_id: str, agent: str, event_type: str, actor: str,
               payload_sha256: str, prev_hash: str) -> str:
    """SHA-256 over a canonical JSON array of the entry's fields.

    A JSON array (rather than joining with "|") keeps field boundaries
    unambiguous: ("a|b", "c") and ("a", "b|c") hash differently.
    """
    fields = [seq, ts, session_id, agent, event_type, actor, payload_sha256, prev_hash]
    return sha256_hex(canonical_json(fields))


def utc_now() -> str:
    """UTC ISO-8601 with microseconds and a Z suffix."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
