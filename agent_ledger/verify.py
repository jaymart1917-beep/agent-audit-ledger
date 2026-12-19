"""Walk the chain and check every link; check anchors against the chain."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path

from .canonical import GENESIS, entry_hash, sha256_hex
from .store import COLUMNS, Entry, missing_triggers


@dataclass
class Problem:
    seq: int
    kind: str      # gap | payload_sha256_mismatch | entry_hash_mismatch | prev_hash_mismatch
    detail: str


@dataclass
class VerifyResult:
    ok: bool
    count: int
    head_seq: int
    head_hash: str
    first_broken_seq: int | None = None
    problems: list[Problem] = field(default_factory=list)
    gaps: list[tuple[int, int]] = field(default_factory=list)   # (first_missing, last_missing)
    missing_triggers: list[str] = field(default_factory=list)   # warning, not a chain failure


def verify_chain(conn: sqlite3.Connection) -> VerifyResult:
    problems: list[Problem] = []
    gaps: list[tuple[int, int]] = []
    expected_seq, prev = 1, GENESIS
    count, head_seq, head_hash = 0, 0, GENESIS

    for row in conn.execute(f"SELECT {', '.join(COLUMNS)} FROM entries ORDER BY seq"):
        e = Entry.from_row(row)
        count += 1
        if e.seq != expected_seq:
            if e.seq > expected_seq:
                gaps.append((expected_seq, e.seq - 1))
                missing = (f"seq {expected_seq}" if e.seq - 1 == expected_seq
                           else f"seq {expected_seq}-{e.seq - 1}")
                problems.append(Problem(expected_seq, "gap", f"{missing} missing"))
            else:  # cannot happen with INTEGER PRIMARY KEY, but never assume
                problems.append(Problem(e.seq, "gap", f"seq {e.seq} out of order (expected {expected_seq})"))
        computed_payload = sha256_hex(e.payload_json)
        if computed_payload != e.payload_sha256:
            problems.append(Problem(e.seq, "payload_sha256_mismatch",
                                    f"stored {e.payload_sha256[:16]}, computed {computed_payload[:16]}"))
        computed_entry = entry_hash(e.seq, e.ts, e.session_id, e.agent, e.event_type, e.actor,
                                    e.payload_sha256, e.prev_hash)
        if computed_entry != e.entry_hash:
            problems.append(Problem(e.seq, "entry_hash_mismatch",
                                    f"stored {e.entry_hash[:16]}, computed {computed_entry[:16]}"))
        if e.prev_hash != prev:
            problems.append(Problem(e.seq, "prev_hash_mismatch",
                                    f"prev_hash {e.prev_hash[:16]} != previous entry_hash {prev[:16]}"))
        # Continue from the stored values so one tampered row is reported once,
        # not as a cascade through the rest of the chain.
        prev, expected_seq = e.entry_hash, e.seq + 1
        head_seq, head_hash = e.seq, e.entry_hash

    first = min((p.seq for p in problems), default=None)
    return VerifyResult(ok=not problems, count=count, head_seq=head_seq, head_hash=head_hash,
                        first_broken_seq=first, problems=problems, gaps=gaps,
                        missing_triggers=missing_triggers(conn))


@dataclass
class AnchorCheck:
    ok: bool
    checked: int
    failures: list[str] = field(default_factory=list)
    message: str = ""


def verify_anchors(conn: sqlite3.Connection, anchors_path: Path) -> AnchorCheck:
    """Every anchored (seq, entry_hash) must still be in the chain, unchanged.

    No anchors at all is a failure: --anchors asks for assurance we can't give.
    """
    anchors_path = Path(anchors_path)
    if not anchors_path.is_file():
        return AnchorCheck(False, 0, message=f"no anchors file at {anchors_path}")
    failures: list[str] = []
    checked = 0
    for lineno, line in enumerate(anchors_path.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        try:
            a = json.loads(line)
            seq, want = int(a["seq"]), str(a["entry_hash"])
        except (ValueError, KeyError, TypeError):
            failures.append(f"line {lineno}: malformed anchor")
            continue
        checked += 1
        row = conn.execute("SELECT entry_hash FROM entries WHERE seq = ?", (seq,)).fetchone()
        if row is None:
            failures.append(f"line {lineno}: anchored seq {seq} is not in the ledger")
        elif row[0] != want:
            failures.append(f"line {lineno}: seq {seq} hash is {row[0][:16]}, anchor says {want[:16]}")
    if checked == 0 and not failures:
        return AnchorCheck(False, 0, message=f"anchors file {anchors_path} has no anchors")
    return AnchorCheck(not failures, checked, failures,
                       f"{checked} anchor(s) checked, {len(failures)} failure(s)")
