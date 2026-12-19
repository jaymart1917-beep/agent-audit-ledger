"""Write the current chain head to an anchors file meant to be committed to git.

The hash chain proves entries weren't edited relative to each other; it can't
stop someone from rebuilding the whole chain. A committed (and pushed) anchor
is an outside witness: a rebuilt chain won't contain the anchored hashes.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from .canonical import canonical_json, utc_now
from .store import Entry, COLUMNS


def last_anchor(anchors_path: Path) -> dict | None:
    anchors_path = Path(anchors_path)
    if not anchors_path.is_file():
        return None
    last = None
    for line in anchors_path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            try:
                last = json.loads(line)
            except ValueError:
                continue
    return last


def write_anchor(conn: sqlite3.Connection, anchors_path: Path) -> tuple[dict, bool]:
    """Append {seq, entry_hash, ts, anchored_at}. Returns (anchor, written).
    Does not write a duplicate when the head is already anchored."""
    row = conn.execute(f"SELECT {', '.join(COLUMNS)} FROM entries ORDER BY seq DESC LIMIT 1").fetchone()
    if row is None:
        raise ValueError("ledger is empty: nothing to anchor")
    head = Entry.from_row(row)
    prev = last_anchor(anchors_path)
    if prev and prev.get("seq") == head.seq and prev.get("entry_hash") == head.entry_hash:
        return prev, False
    anchor = {"seq": head.seq, "entry_hash": head.entry_hash, "ts": head.ts, "anchored_at": utc_now()}
    anchors_path = Path(anchors_path)
    anchors_path.parent.mkdir(parents=True, exist_ok=True)
    with anchors_path.open("a", encoding="utf-8", newline="\n") as fh:
        fh.write(canonical_json(anchor) + "\n")
    return anchor, True
