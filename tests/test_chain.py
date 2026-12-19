from __future__ import annotations

import sqlite3
import threading

import pytest

from agent_ledger.canonical import GENESIS, canonical_json, entry_hash, sha256_hex
from agent_ledger.store import Ledger
from agent_ledger.verify import verify_chain

from conftest import fill


def test_empty_ledger_verifies(ledger):
    r = verify_chain(ledger.conn)
    assert r.ok and r.count == 0 and r.head_seq == 0 and r.head_hash == GENESIS


def test_clean_chain_verifies(ledger):
    fill(ledger, 10)
    r = verify_chain(ledger.conn)
    assert r.ok, r.problems
    assert r.count == 10 and r.head_seq == 10
    assert r.head_hash == ledger.head()[1]
    assert r.missing_triggers == []


def test_first_entry_uses_genesis_and_links(ledger):
    a = ledger.append("s", "agent", "ev", "claude", {"x": 1})
    b = ledger.append("s", "agent", "ev", "claude", {"x": 2})
    assert a.seq == 1 and a.prev_hash == GENESIS
    assert b.seq == 2 and b.prev_hash == a.entry_hash


def test_hash_formula_matches_spec(ledger):
    e = ledger.append("sess", "agent", "ev", "user", {"b": 2, "a": [1, "x"]})
    assert e.payload_json == '{"a":[1,"x"],"b":2}'          # canonical: sorted, compact
    assert e.payload_sha256 == sha256_hex(e.payload_json)
    want = sha256_hex(canonical_json([1, e.ts, "sess", "agent", "ev", "user", e.payload_sha256, GENESIS]))
    assert e.entry_hash == want == entry_hash(1, e.ts, "sess", "agent", "ev", "user", e.payload_sha256, GENESIS)
    assert e.ts.endswith("Z") and "T" in e.ts


def test_update_trigger_raises(ledger):
    fill(ledger, 3)
    with pytest.raises(sqlite3.DatabaseError, match="append-only"):
        ledger.conn.execute("UPDATE entries SET payload_json = '{}' WHERE seq = 2")


def test_delete_trigger_raises(ledger):
    fill(ledger, 3)
    with pytest.raises(sqlite3.DatabaseError, match="append-only"):
        ledger.conn.execute("DELETE FROM entries WHERE seq = 2")


def test_insert_trigger_rejects_out_of_chain_rows(ledger):
    fill(ledger, 3)
    head_seq, head_hash = ledger.head()
    with pytest.raises(sqlite3.DatabaseError, match="extend the chain"):   # wrong prev_hash
        ledger.conn.execute("INSERT INTO entries VALUES (4,'t','s','a','e','x','{}','h',?,'e4')", (GENESIS,))
    with pytest.raises(sqlite3.DatabaseError, match="extend the chain"):   # skips a seq
        ledger.conn.execute("INSERT INTO entries VALUES (9,'t','s','a','e','x','{}','h',?,'e9')", (head_hash,))


def test_no_update_or_delete_api():
    public = {n for n in dir(Ledger) if not n.startswith("_")}
    assert not {n for n in public if any(w in n for w in ("update", "delete", "remove", "edit", "set"))}


def test_concurrent_appends_stay_gapless(cfg):
    """Hooks fire in parallel: separate connections must serialize, never fork."""
    Ledger(cfg.db_path, cfg).close()
    errors = []

    def worker(n):
        try:
            with Ledger(cfg.db_path, cfg) as led:
                for i in range(25):
                    led.append(f"s{n}", "agent", "ev", "claude", {"n": n, "i": i})
        except Exception as e:  # pragma: no cover - surfaced by the assert below
            errors.append(e)

    threads = [threading.Thread(target=worker, args=(n,)) for n in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    with Ledger(cfg.db_path, cfg) as led:
        r = verify_chain(led.conn)
    assert r.ok and r.count == 200 and r.head_seq == 200
