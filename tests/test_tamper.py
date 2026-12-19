"""Tampering directly in SQLite (triggers dropped first) must be detected at the right seq."""

from __future__ import annotations

from agent_ledger.canonical import canonical_json, entry_hash, sha256_hex
from agent_ledger.verify import verify_chain

from conftest import bypass_triggers, fill


def test_payload_edit_detected_at_exact_seq(ledger):
    fill(ledger, 6)
    bypass_triggers(ledger.conn)
    ledger.conn.execute("""UPDATE entries SET payload_json = '{"cmd":"echo innocent","i":3}' WHERE seq = 3""")
    r = verify_chain(ledger.conn)
    assert not r.ok
    assert r.first_broken_seq == 3
    assert [(p.seq, p.kind) for p in r.problems] == [(3, "payload_sha256_mismatch")]
    assert set(r.missing_triggers) == {"entries_no_update", "entries_no_delete", "entries_chain_insert"}


def test_payload_and_payload_hash_edit_detected(ledger):
    fill(ledger, 6)
    bypass_triggers(ledger.conn)
    new = canonical_json({"cmd": "echo innocent", "i": 3})
    ledger.conn.execute("UPDATE entries SET payload_json = ?, payload_sha256 = ? WHERE seq = 3",
                        (new, sha256_hex(new)))
    r = verify_chain(ledger.conn)
    assert r.first_broken_seq == 3
    assert [(p.seq, p.kind) for p in r.problems] == [(3, "entry_hash_mismatch")]


def test_recomputed_entry_hash_breaks_next_link(ledger):
    """Recomputing the edited row's own hash just moves the break to the next link."""
    fill(ledger, 6)
    bypass_triggers(ledger.conn)
    row = ledger.conn.execute("SELECT ts, session_id, agent, event_type, actor, prev_hash FROM entries WHERE seq=3").fetchone()
    new = canonical_json({"cmd": "echo innocent", "i": 3})
    ps = sha256_hex(new)
    h = entry_hash(3, row[0], row[1], row[2], row[3], row[4], ps, row[5])
    ledger.conn.execute("UPDATE entries SET payload_json=?, payload_sha256=?, entry_hash=? WHERE seq=3", (new, ps, h))
    r = verify_chain(ledger.conn)
    assert not r.ok
    assert [(p.seq, p.kind) for p in r.problems] == [(4, "prev_hash_mismatch")]


def test_actor_edit_detected(ledger):
    """actor is part of entry_hash (deviation 1 from the original spec)."""
    fill(ledger, 4)
    bypass_triggers(ledger.conn)
    ledger.conn.execute("UPDATE entries SET actor = 'user' WHERE seq = 2")
    r = verify_chain(ledger.conn)
    assert r.first_broken_seq == 2
    assert [(p.seq, p.kind) for p in r.problems] == [(2, "entry_hash_mismatch")]


def test_delete_detected(ledger):
    fill(ledger, 6)
    bypass_triggers(ledger.conn)
    ledger.conn.execute("DELETE FROM entries WHERE seq = 3")
    r = verify_chain(ledger.conn)
    assert not r.ok
    assert r.first_broken_seq == 3
    assert r.gaps == [(3, 3)]
    kinds = [(p.seq, p.kind) for p in r.problems]
    assert (3, "gap") in kinds and (4, "prev_hash_mismatch") in kinds


def test_delete_tail_needs_anchor(ledger):
    """Deleting the newest rows leaves a valid shorter chain: only anchors catch it.
    (Covered in test_anchor.py; asserted here so the limitation is explicit.)"""
    fill(ledger, 6)
    bypass_triggers(ledger.conn)
    ledger.conn.execute("DELETE FROM entries WHERE seq >= 5")
    assert verify_chain(ledger.conn).ok


def test_reorder_detected(ledger):
    fill(ledger, 6)
    bypass_triggers(ledger.conn)
    # Swap the positions of entries 2 and 4 (each row keeps its own content).
    ledger.conn.execute("UPDATE entries SET seq = -2 WHERE seq = 2")
    ledger.conn.execute("UPDATE entries SET seq = 2 WHERE seq = 4")
    ledger.conn.execute("UPDATE entries SET seq = 4 WHERE seq = -2")
    r = verify_chain(ledger.conn)
    assert not r.ok
    assert r.first_broken_seq == 2
    assert {p.seq for p in r.problems} >= {2, 4}
