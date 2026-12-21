"""The ledger store. `Ledger.append` is the only write path: there is no update
or delete function, and SQLite triggers reject UPDATE/DELETE and any INSERT
that does not extend the chain head.
"""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path
from typing import Iterator, NamedTuple

from .canonical import GENESIS, canonical_json, entry_hash, sha256_hex, utc_now
from .config import Config, load_config
from .payload import prepare

SCHEMA_VERSION = "1"

SCHEMA = f"""
CREATE TABLE IF NOT EXISTS entries (
    seq            INTEGER PRIMARY KEY,
    ts             TEXT NOT NULL,
    session_id     TEXT NOT NULL,
    agent          TEXT NOT NULL,
    event_type     TEXT NOT NULL,
    actor          TEXT NOT NULL,
    payload_json   TEXT NOT NULL,
    payload_sha256 TEXT NOT NULL,
    prev_hash      TEXT NOT NULL,
    entry_hash     TEXT NOT NULL UNIQUE
);
CREATE INDEX IF NOT EXISTS ix_entries_session ON entries(session_id, seq);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);

CREATE TRIGGER IF NOT EXISTS entries_no_update BEFORE UPDATE ON entries
BEGIN SELECT RAISE(ABORT, 'ledger is append-only: UPDATE is not allowed'); END;

CREATE TRIGGER IF NOT EXISTS entries_no_delete BEFORE DELETE ON entries
BEGIN SELECT RAISE(ABORT, 'ledger is append-only: DELETE is not allowed'); END;

CREATE TRIGGER IF NOT EXISTS entries_chain_insert BEFORE INSERT ON entries
WHEN NEW.seq IS NOT (SELECT COALESCE(MAX(seq), 0) + 1 FROM entries)
  OR NEW.prev_hash IS NOT COALESCE((SELECT entry_hash FROM entries ORDER BY seq DESC LIMIT 1), '{GENESIS}')
BEGIN SELECT RAISE(ABORT, 'ledger insert must extend the chain head'); END;
"""

# Signatures live in their own append-only table, written in the same transaction as the
# entry they sign. It is created when the first entry is signed (see signing.py).
SIG_SCHEMA = """
CREATE TABLE IF NOT EXISTS signatures (
    seq    INTEGER PRIMARY KEY,   -- the entry it signs
    key_id TEXT NOT NULL,         -- first 16 hex of sha256(public key)
    sig    TEXT NOT NULL          -- Ed25519 over the entry_hash bytes, hex
);
CREATE TRIGGER IF NOT EXISTS signatures_no_update BEFORE UPDATE ON signatures
BEGIN SELECT RAISE(ABORT, 'signatures are append-only: UPDATE is not allowed'); END;

CREATE TRIGGER IF NOT EXISTS signatures_no_delete BEFORE DELETE ON signatures
BEGIN SELECT RAISE(ABORT, 'signatures are append-only: DELETE is not allowed'); END;

CREATE TRIGGER IF NOT EXISTS signatures_newest_only BEFORE INSERT ON signatures
WHEN NEW.seq IS NOT (SELECT MAX(seq) FROM entries)
BEGIN SELECT RAISE(ABORT, 'a signature can only be added for the newest entry, as it is written'); END;
"""

# A reviewer's own signature on their sign-off entry, written in the same transaction. Created
# with the first signed sign-off (see reviewers.py). Only a signoff entry, and only the newest.
REVIEW_SIG_SCHEMA = """
CREATE TABLE IF NOT EXISTS review_signatures (
    seq         INTEGER PRIMARY KEY,  -- the signoff entry it signs
    reviewer_id TEXT NOT NULL,        -- the reviewer's key id (reviewers.jsonl)
    sig         TEXT NOT NULL         -- Ed25519 over the entry_hash bytes, hex
);
CREATE TRIGGER IF NOT EXISTS review_signatures_no_update BEFORE UPDATE ON review_signatures
BEGIN SELECT RAISE(ABORT, 'review signatures are append-only: UPDATE is not allowed'); END;

CREATE TRIGGER IF NOT EXISTS review_signatures_no_delete BEFORE DELETE ON review_signatures
BEGIN SELECT RAISE(ABORT, 'review signatures are append-only: DELETE is not allowed'); END;

CREATE TRIGGER IF NOT EXISTS review_signatures_newest_signoff BEFORE INSERT ON review_signatures
WHEN NEW.seq IS NOT (SELECT MAX(seq) FROM entries)
  OR (SELECT event_type FROM entries WHERE seq = NEW.seq) IS NOT 'signoff'
BEGIN SELECT RAISE(ABORT, 'a review signature can only be added to a sign-off, as it is written'); END;
"""

COLUMNS = ("seq", "ts", "session_id", "agent", "event_type", "actor",
           "payload_json", "payload_sha256", "prev_hash", "entry_hash")


class Entry(NamedTuple):
    seq: int
    ts: str
    session_id: str
    agent: str
    event_type: str
    actor: str
    payload_json: str
    payload_sha256: str
    prev_hash: str
    entry_hash: str

    @classmethod
    def from_row(cls, row) -> "Entry":
        return cls(*row)

    def as_dict(self) -> dict:
        return dict(self._asdict())


def connect(db_path: Path | str, busy_timeout_ms: int = 3000,
            check_same_thread: bool = True) -> sqlite3.Connection:
    """Open the ledger, creating the schema if needed. Autocommit mode:
    transactions are explicit (BEGIN IMMEDIATE in append)."""
    db_path = Path(db_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=busy_timeout_ms / 1000, isolation_level=None,
                           check_same_thread=check_same_thread)
    conn.execute(f"PRAGMA busy_timeout = {int(busy_timeout_ms)}")
    if conn.execute("PRAGMA journal_mode").fetchone()[0].lower() != "wal":
        conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA synchronous = NORMAL")
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='entries'").fetchone() is None:
        ensure_schema(conn)
    # If the table exists but a trigger was dropped, do NOT quietly recreate it
    # here: `verify` reports it, and `init` restores it explicitly.
    return conn


TRIGGERS = ("entries_no_update", "entries_no_delete", "entries_chain_insert")
SIG_TRIGGERS = ("signatures_no_update", "signatures_no_delete", "signatures_newest_only")
REVIEW_SIG_TRIGGERS = ("review_signatures_no_update", "review_signatures_no_delete",
                       "review_signatures_newest_signoff")


def _has_table(conn: sqlite3.Connection, name: str) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def has_signatures(conn: sqlite3.Connection) -> bool:
    return _has_table(conn, "signatures")


def has_review_signatures(conn: sqlite3.Connection) -> bool:
    return _has_table(conn, "review_signatures")


def ensure_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    if has_signatures(conn):
        conn.executescript(SIG_SCHEMA)
    if has_review_signatures(conn):
        conn.executescript(REVIEW_SIG_SCHEMA)
    conn.execute("INSERT OR IGNORE INTO meta VALUES ('schema_version', ?)", (SCHEMA_VERSION,))
    conn.execute("INSERT OR IGNORE INTO meta VALUES ('created_at', ?)", (utc_now(),))


def missing_triggers(conn: sqlite3.Connection) -> list[str]:
    have = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='trigger'")}
    wanted = (TRIGGERS + (SIG_TRIGGERS if has_signatures(conn) else ())
              + (REVIEW_SIG_TRIGGERS if has_review_signatures(conn) else ()))
    return [t for t in wanted if t not in have]


class Ledger:
    def __init__(self, db_path: Path | str | None = None, cfg: Config | None = None,
                 check_same_thread: bool = True, signer="auto"):
        self.cfg = cfg or load_config()
        self.db_path = Path(db_path) if db_path else self.cfg.db_path
        self.conn = connect(self.db_path, self.cfg.busy_timeout_ms, check_same_thread)
        self._auto = signer == "auto"   # loaded from config on first use (reads never need it)
        self._signer = None if self._auto else signer
        self._signer_error = ""
        self._key_stamp = None          # the key file as last loaded: a replaced key is picked up
        self._sig_table = None

    @property
    def signer(self):
        if not self._auto:
            return self._signer
        key = self.cfg.signing_key_path
        stamp = ()
        if self.cfg.signing_enabled and key is not None:
            try:
                st = os.stat(key)
                stamp = (st.st_mtime_ns, st.st_size, st.st_ino)
            except OSError:
                stamp = ()
        if stamp != self._key_stamp:
            self._key_stamp, self._signer, self._signer_error = stamp, None, ""
            if stamp:
                try:                     # never lose an entry over the key: write it unsigned, and
                    from .signing import load_signer     # verify reports the unsigned entry
                    self._signer = load_signer(Path(key))
                except Exception as e:   # noqa: BLE001
                    self._signer_error = f"{type(e).__name__}: {e}"
        return self._signer

    @property
    def signer_error(self) -> str:
        self.signer
        return self._signer_error

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> "Ledger":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    # --- write path (the only one) ----------------------------------------
    def append(self, session_id: str, agent: str, event_type: str, actor: str,
               payload=None, cosigner=None) -> Entry:
        """Append one entry. `cosigner` (a reviewer's Signer) also signs it, into review_signatures:
        the sign-off and the reviewer's signature are written together or not at all."""
        stored = prepare(payload if payload is not None else {}, self.cfg.max_field_chars,
                         self.cfg.preview_chars, self.cfg.redact_emails)
        payload_json = canonical_json(stored)
        payload_sha = sha256_hex(payload_json)
        session_id, agent, event_type, actor = (str(x) for x in (session_id, agent, event_type, actor))
        if self.signer is not None and not self._sig_table:
            self.conn.executescript(SIG_SCHEMA)          # outside the transaction: it commits
            self._sig_table = True

        if cosigner is not None:
            self.conn.executescript(REVIEW_SIG_SCHEMA)   # outside the transaction: it commits

        self.conn.execute("BEGIN IMMEDIATE")
        try:
            # Look at the key again inside the write lock: replacing the key holds this lock, so
            # an entry is never signed with a key that was retired while we waited.
            signer = self.signer
            if signer is not None and not self._sig_table:
                signer = None                            # the table appeared too late: write it unsigned
            row = self.conn.execute(
                "SELECT seq, entry_hash FROM entries ORDER BY seq DESC LIMIT 1").fetchone()
            seq, prev = (row[0] + 1, row[1]) if row else (1, GENESIS)
            ts = utc_now()
            h = entry_hash(seq, ts, session_id, agent, event_type, actor, payload_sha, prev)
            self.conn.execute(
                f"INSERT INTO entries ({', '.join(COLUMNS)}) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (seq, ts, session_id, agent, event_type, actor, payload_json, payload_sha, prev, h))
            if signer is not None:
                self.conn.execute("INSERT INTO signatures (seq, key_id, sig) VALUES (?,?,?)",
                                  (seq, signer.key_id, signer.sign(h)))
            if cosigner is not None:
                self.conn.execute("INSERT INTO review_signatures (seq, reviewer_id, sig) VALUES (?,?,?)",
                                  (seq, cosigner.key_id, cosigner.sign(h)))
            self.conn.execute("COMMIT")
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise
        return Entry(seq, ts, session_id, agent, event_type, actor, payload_json, payload_sha, prev, h)

    # --- read path ---------------------------------------------------------
    def head(self) -> tuple[int, str]:
        row = self.conn.execute("SELECT seq, entry_hash FROM entries ORDER BY seq DESC LIMIT 1").fetchone()
        return (row[0], row[1]) if row else (0, GENESIS)

    def count(self) -> int:
        return self.conn.execute("SELECT COUNT(*) FROM entries").fetchone()[0]

    def entries(self, session_id: str | None = None, since: str | None = None) -> Iterator[Entry]:
        sql, args = f"SELECT {', '.join(COLUMNS)} FROM entries", []
        where = []
        if session_id:
            where.append("session_id = ?")
            args.append(session_id)
        if since:
            where.append("ts >= ?")
            args.append(since)
        if where:
            sql += " WHERE " + " AND ".join(where)
        for row in self.conn.execute(sql + " ORDER BY seq", args):
            yield Entry.from_row(row)

    def tail(self, n: int = 20, session_id: str | None = None) -> list[Entry]:
        sql, args = f"SELECT {', '.join(COLUMNS)} FROM entries", []
        if session_id:
            sql += " WHERE session_id = ?"
            args.append(session_id)
        rows = self.conn.execute(sql + " ORDER BY seq DESC LIMIT ?", [*args, n]).fetchall()
        return [Entry.from_row(r) for r in reversed(rows)]

    def sessions(self) -> list[tuple[str, str, int, str, str]]:
        """(session_id, agent, entries, first_ts, last_ts) per session."""
        return self.conn.execute(
            "SELECT session_id, MIN(agent), COUNT(*), MIN(ts), MAX(ts) FROM entries "
            "GROUP BY session_id ORDER BY MIN(seq)").fetchall()
