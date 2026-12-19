"""Turn an arbitrary payload into what gets stored: normalized, redacted, truncated.

Pipeline: normalize -> redact -> truncate. The SHA-256 kept for a truncated
string covers the full *redacted* text (see README "Limitations").
"""

from __future__ import annotations

from .canonical import sha256_hex
from .redact import redact_obj


def _clean_str(s: str) -> str:
    # Lone surrogates (seen in some Windows tool output) cannot be stored as UTF-8.
    try:
        s.encode("utf-8")
        return s
    except UnicodeEncodeError:
        return s.encode("utf-8", "replace").decode("utf-8")


def normalize(obj):
    """Coerce to plain JSON types: str keys, lists for tuples/sets, str() for the rest."""
    if obj is None or isinstance(obj, (bool, int)):
        return obj
    if isinstance(obj, float):
        return obj if obj == obj and obj not in (float("inf"), float("-inf")) else str(obj)
    if isinstance(obj, str):
        return _clean_str(obj)
    if isinstance(obj, bytes):
        return _clean_str(obj.decode("utf-8", "replace"))
    if isinstance(obj, dict):
        return {_clean_str(str(k)): normalize(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple, set, frozenset)):
        return [normalize(v) for v in obj]
    return _clean_str(str(obj))


def truncate(obj, max_chars: int, preview_chars: int):
    """Replace long strings with {"truncated": true, "preview", "sha256", "length"}."""
    if isinstance(obj, str):
        if len(obj) <= max_chars:
            return obj
        return {"truncated": True, "preview": obj[:preview_chars],
                "sha256": sha256_hex(obj), "length": len(obj)}
    if isinstance(obj, dict):
        return {k: truncate(v, max_chars, preview_chars) for k, v in obj.items()}
    if isinstance(obj, list):
        return [truncate(v, max_chars, preview_chars) for v in obj]
    return obj


def prepare(payload, max_chars: int = 4000, preview_chars: int = 500,
            redact_emails: bool = True) -> dict:
    """Return the payload as stored. Non-dict payloads are wrapped as {"value": ...}.

    If anything was redacted, "_redactions" records the count per kind so a
    reviewer can see that redaction happened without seeing the secret.
    """
    data = normalize(payload)
    if not isinstance(data, dict):
        data = {"value": data}
    kinds: list[str] = []
    data = redact_obj(data, redact_emails, kinds)
    data = truncate(data, max_chars, preview_chars)
    if kinds:
        counts: dict[str, int] = {}
        for k in kinds:
            counts[k] = counts.get(k, 0) + 1
        data["_redactions"] = counts
    return data
