"""Pattern-based secret redaction.

`redact_text` replaces matches with "[REDACTED:<kind>]". `find_secrets` runs the
same patterns without replacing anything; control C6 uses it to check that
nothing secret-shaped survived redaction. Redacted markers never match again,
so redact -> find_secrets is empty by construction (and tested).

This is pattern matching, not a guarantee: see README "Limitations".
"""

from __future__ import annotations

import re

_NOT_REDACTED = r"(?!\[REDACTED)"

# Key names whose values are secrets (used for "key = value" text and for dict keys).
_SECRET_KEY = (
    r"[A-Za-z0-9_.\-]*(?:password|passwd|passphrase|secret|token(?!s)|api[_\-]?key|apikey"
    r"|access[_\-]?key|private[_\-]?key|credential(?!s?[._]?helper)"
    r"|ntfy[A-Za-z0-9_\-]*?topic)[A-Za-z0-9_.\-]*"
)
SECRET_KEY_RE = re.compile(rf"^{_SECRET_KEY}$", re.IGNORECASE)

# (kind, pattern, replacement). Order matters: specific token formats first,
# then generic "key = value", then emails.
_PATTERNS: list[tuple[str, str, str]] = [
    ("private_key",
     r"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY-----[\s\S]*?-----END (?:[A-Z0-9]+ )*PRIVATE KEY-----",
     "[REDACTED:private_key]"),
    ("anthropic_key", r"(?<![A-Za-z0-9])sk-ant-[A-Za-z0-9_\-]{20,}", "[REDACTED:anthropic_key]"),
    ("openai_key", r"(?<![A-Za-z0-9])sk-(?:proj-|svcacct-|admin-)?[A-Za-z0-9_\-]{20,}",
     "[REDACTED:openai_key]"),
    ("github_token", r"(?<![A-Za-z0-9])(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{22,})",
     "[REDACTED:github_token]"),
    ("aws_access_key", r"(?<![A-Z0-9])(?:AKIA|ASIA)[0-9A-Z]{16}(?![A-Z0-9])", "[REDACTED:aws_access_key]"),
    ("slack_token", r"(?<![A-Za-z0-9])xox[abposr]-[A-Za-z0-9\-]{10,}", "[REDACTED:slack_token]"),
    ("google_api_key", r"(?<![A-Za-z0-9])AIza[0-9A-Za-z_\-]{35}", "[REDACTED:google_api_key]"),
    ("jwt", r"(?<![A-Za-z0-9])eyJ[A-Za-z0-9_\-]{8,}\.eyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}",
     "[REDACTED:jwt]"),
    ("bearer", rf"(?i)(\bBearer\s+){_NOT_REDACTED}[A-Za-z0-9._~+/\-]{{16,}}=*", r"\1[REDACTED:bearer]"),
    # ntfy topics work like passwords: anyone who knows one can read and post.
    # Matches ntfy.sh and any host whose name starts with "ntfy.", with or
    # without a scheme; the first path segment is the topic.
    ("ntfy_topic",
     rf"(?i)((?<![A-Za-z0-9.\-])(?:https?://)?(?:ntfy\.sh|ntfy\.[A-Za-z0-9.\-]+\.[A-Za-z]{{2,}})(?::\d+)?/)"
     rf"{_NOT_REDACTED}(?![{{$])[A-Za-z0-9_\-]{{1,64}}",
     r"\1[REDACTED:ntfy_topic]"),
    ("url_credentials", rf"(?i)(\b[a-z][a-z0-9+.\-]*://[^\s/:@]+:){_NOT_REDACTED}[^\s/@]+(@)",
     r"\1[REDACTED:url_password]\2"),
    ("key_value",
     rf"(?i)(\b{_SECRET_KEY}[\"']?\s*[:=]\s*[\"']?){_NOT_REDACTED}"
     rf"(?=[^\s\"',;]*[A-Za-z])[^\s\"',;{{}}()\[\]]{{4,}}",
     r"\1[REDACTED:secret]"),
]
_EMAIL = ("email", r"(?<![A-Za-z0-9._%+\-])(?!git@)[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}(?![A-Za-z])",
          "[REDACTED:email]")

_COMPILED = [(k, re.compile(p), r) for k, p, r in _PATTERNS]
_EMAIL_RE = (_EMAIL[0], re.compile(_EMAIL[1]), _EMAIL[2])


def _active(redact_emails: bool):
    return _COMPILED + ([_EMAIL_RE] if redact_emails else [])


def redact_text(text: str, redact_emails: bool = True) -> tuple[str, list[str]]:
    """Return (redacted_text, kinds) where kinds lists one entry per redaction."""
    kinds: list[str] = []
    for kind, rx, repl in _active(redact_emails):
        text, n = rx.subn(repl, text)
        kinds.extend([kind] * n)
    return text, kinds


def find_secrets(text: str, redact_emails: bool = True) -> list[tuple[str, str]]:
    """Return (kind, matched_text) for every secret-shaped match. Used by C6."""
    hits: list[tuple[str, str]] = []
    for kind, rx, _ in _active(redact_emails):
        hits.extend((kind, m.group(0)) for m in rx.finditer(text))
    return hits


def find_secrets_obj(obj, redact_emails: bool = True) -> list[tuple[str, str]]:
    """find_secrets over every string in a JSON-like object, plus the dict-key
    rule redact_obj applies. Scanning parsed values (not the JSON text) avoids
    missing secrets hidden behind JSON escaping."""
    hits: list[tuple[str, str]] = []

    def walk(o):
        if isinstance(o, str):
            hits.extend(find_secrets(o, redact_emails))
        elif isinstance(o, dict):
            for key, val in o.items():
                if (isinstance(val, str) and val and SECRET_KEY_RE.match(str(key))
                        and not val.startswith("[REDACTED")):
                    hits.append(("secret_field", f"{key}=..."))
                else:
                    walk(val)
        elif isinstance(o, list):
            for v in o:
                walk(v)

    walk(obj)
    return hits


def redact_obj(obj, redact_emails: bool = True, kinds: list[str] | None = None):
    """Recursively redact strings in a JSON-like object.

    Values under secret-looking dict keys ("password", "api_key", ...) are
    replaced whole, since the key and value are separate strings there.
    """
    if kinds is None:
        kinds = []
    if isinstance(obj, str):
        out, k = redact_text(obj, redact_emails)
        kinds.extend(k)
        return out
    if isinstance(obj, dict):
        res = {}
        for key, val in obj.items():
            if (isinstance(val, str) and val and SECRET_KEY_RE.match(str(key))
                    and not val.startswith("[REDACTED")):
                res[key] = "[REDACTED:secret]"
                kinds.append("secret_field")
            else:
                res[key] = redact_obj(val, redact_emails, kinds)
        return res
    if isinstance(obj, list):
        return [redact_obj(v, redact_emails, kinds) for v in obj]
    return obj
