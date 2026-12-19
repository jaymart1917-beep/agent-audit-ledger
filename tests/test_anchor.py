from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from agent_ledger.anchor import write_anchor
from agent_ledger.store import Ledger
from agent_ledger.verify import verify_anchors, verify_chain

from conftest import bypass_triggers, fill

ROOT = Path(__file__).resolve().parent.parent


def test_anchor_then_verify(ledger, cfg):
    fill(ledger, 4)
    a, written = write_anchor(ledger.conn, cfg.anchors_path)
    assert written and a["seq"] == 4 and a["entry_hash"] == ledger.head()[1]
    _, again = write_anchor(ledger.conn, cfg.anchors_path)
    assert not again                          # head unchanged: no duplicate line
    fill(ledger, 3)
    write_anchor(ledger.conn, cfg.anchors_path)
    lines = cfg.anchors_path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2 and json.loads(lines[1])["seq"] == 7
    chk = verify_anchors(ledger.conn, cfg.anchors_path)
    assert chk.ok and chk.checked == 2


def test_no_anchors_is_not_assurance(ledger, cfg):
    fill(ledger, 2)
    chk = verify_anchors(ledger.conn, cfg.anchors_path)
    assert not chk.ok and "no anchors" in chk.message


def test_full_rewrite_passes_verify_but_fails_anchors(cfg, tmp_path):
    led = Ledger(cfg.db_path, cfg)
    fill(led, 6)
    write_anchor(led.conn, cfg.anchors_path)
    rows = [e for e in led.entries()]
    led.close()

    # Attacker rebuilds the entire chain from scratch with entry 3 changed.
    cfg.db_path.unlink()
    for suffix in ("-wal", "-shm"):
        Path(str(cfg.db_path) + suffix).unlink(missing_ok=True)
    with Ledger(cfg.db_path, cfg) as forged:
        for e in rows:
            payload = json.loads(e.payload_json)
            if e.seq == 3:
                payload["cmd"] = "echo innocent"
            forged.append(e.session_id, e.agent, e.event_type, e.actor, payload)
        assert verify_chain(forged.conn).ok            # plain verify cannot tell
        chk = verify_anchors(forged.conn, cfg.anchors_path)
        assert not chk.ok                              # the anchor can
        assert "seq 6" in chk.failures[0]


def test_tail_truncation_caught_by_anchor(ledger, cfg):
    fill(ledger, 6)
    write_anchor(ledger.conn, cfg.anchors_path)
    bypass_triggers(ledger.conn)
    ledger.conn.execute("DELETE FROM entries WHERE seq >= 5")
    assert verify_chain(ledger.conn).ok
    chk = verify_anchors(ledger.conn, cfg.anchors_path)
    assert not chk.ok and "not in the ledger" in chk.failures[0]


def _cli(*args, env_extra=None):
    env = {**os.environ, **(env_extra or {})}
    return subprocess.run([sys.executable, "-m", "agent_ledger", *args], cwd=ROOT, env=env,
                          capture_output=True, text=True)


def test_cli_payload_file(cfg, tmp_path):
    db = str(cfg.db_path)
    f = tmp_path / "note.json"
    f.write_bytes(b"\xef\xbb\xbf" + json.dumps({"hello": "world"}).encode())   # with a BOM
    assert _cli("--db", db, "record", "--session", "pf", "--payload-file", str(f)).returncode == 0
    env = {**os.environ}
    p = subprocess.run([sys.executable, "-m", "agent_ledger", "--db", db, "record", "--session", "pf",
                        "--payload-file", "-"], cwd=ROOT, env=env, input='{"from":"stdin"}',
                       capture_output=True, text=True)
    assert p.returncode == 0, p.stdout + p.stderr
    bad = _cli("--db", db, "record", "--session", "pf", "--payload-file", str(tmp_path / "missing.json"))
    assert bad.returncode == 2 and "--payload-file" in bad.stdout
    both = _cli("--db", db, "record", "--session", "pf", "--payload", "{}", "--payload-file", str(f))
    assert both.returncode == 2                     # mutually exclusive
    with Ledger(cfg.db_path, cfg) as led:
        assert [json.loads(e.payload_json) for e in led.entries("pf")] == [{"hello": "world"}, {"from": "stdin"}]


def test_cli_exit_codes(cfg):
    db, anchors = str(cfg.db_path), str(cfg.anchors_path)
    assert _cli("--db", db, "init").returncode == 0
    for i in range(3):
        assert _cli("--db", db, "record", "--session", "cli", "--payload", json.dumps({"i": i})).returncode == 0
    ok = _cli("--db", db, "verify")
    assert ok.returncode == 0 and "Chain:   OK" in ok.stdout
    assert _cli("--db", db, "verify", "--anchors", "--anchors-file", anchors).returncode == 1  # none yet
    assert _cli("--db", db, "anchor", "--anchors-file", anchors).returncode == 0
    assert _cli("--db", db, "verify", "--anchors", "--anchors-file", anchors).returncode == 0
    with Ledger(cfg.db_path, cfg) as led:
        bypass_triggers(led.conn)
        led.conn.execute("""UPDATE entries SET payload_json = '{"i":99}' WHERE seq = 2""")
    bad = _cli("--db", db, "verify")
    assert bad.returncode == 1 and "First broken seq: 2" in bad.stdout
    js = json.loads(_cli("--db", db, "verify", "--json").stdout)
    assert js["ok"] is False and js["first_broken_seq"] == 2
