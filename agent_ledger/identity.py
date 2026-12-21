"""Who is at the keyboard, as an opaque id. Imported by the hook, so stdlib and tiny.

account_id() is the first 16 hex of sha256("<computer>\\<windows user>"), lowercased. It lets a
check tell whether the account that ran a session is the one that reviewed it, without putting
names in the ledger or in the anchors repo (which is pushed to GitHub).
"""

from __future__ import annotations

import hashlib
import os


def account_id() -> str:
    computer = os.environ.get("COMPUTERNAME") or os.environ.get("HOSTNAME") or ""
    user = os.environ.get("USERNAME") or os.environ.get("USER") or ""
    if not computer and not user:
        return ""
    return hashlib.sha256(f"{computer}\\{user}".lower().encode("utf-8")).hexdigest()[:16]
