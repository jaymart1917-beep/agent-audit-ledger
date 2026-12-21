"""Ed25519-signed entries: the algorithm, the key file, signing on append, and verification."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from agent_ledger import service, signing
from agent_ledger.store import Ledger, missing_triggers
from conftest import bypass_triggers, fill

# RFC 8032 section 7.1, tests 1-3: (secret, public, message, signature)
RFC8032 = [
    ("9d61b19deffd5a60ba844af492ec2cc44449c5697b326919703bac031cae7f60",
     "d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a", "",
     "e5564300c360ac729086e2cc806e828a84877f1eb8e5d974d873e065224901555fb8821590a33bacc61e39701cf9b46bd25bf5f0595bbe24655141438e7a100b"),
    ("4ccd089b28ff96da9db6c346ec114e0f5b8a319f35aba624da8cf6ed4fb8a6fb",
     "3d4017c3e843895a92b70aa74d1b7ebc9c982ccf2ec4968cc0cd55f12af4660c", "72",
     "92a009a9f0d4cab8720e820b5f642540a2b27b5416503f8fb3762223ebdb69da085ac1e43e15996e458f3613d0f11d8c387b2eaeb4302aeeb00d291612bb0c00"),
    ("c5aa8df43f9f837bedb7442f31dcb7b166d38535076f094b85ce3a2e0b4458f7",
     "fc51cd8e6218a1a38da47ed00230f0580816ed13ba3303ac5deb911548908025", "af82",
     "6291d657deec24024827e69c3abe01a30ce548a284743a445e3680d7db5ac3ac18ff9b538d16f290ae67f760984dc6594a7c15e9716ed28dc027beceea1ec40a"),
]


@pytest.mark.parametrize("sk,pk,msg,sig", RFC8032)
def test_rfc8032_vectors(sk, pk, msg, sig):
    sk, pk, msg, sig = (bytes.fromhex(x) for x in (sk, pk, msg, sig))
    assert signing.public_key(sk) == pk
    assert signing.sign(sk, msg) == sig
    assert signing.verify(pk, msg, sig)


def test_verify_rejects():
    sk, pk, msg, sig = (bytes.fromhex(x) for x in RFC8032[1])
    assert not signing.verify(pk, msg + b"x", sig)                       # other message
    assert not signing.verify(bytes.fromhex(RFC8032[0][1]), msg, sig)    # other key
    flipped = bytearray(sig)
    flipped[5] ^= 1
    assert not signing.verify(pk, msg, bytes(flipped))
    s = int.from_bytes(sig[32:], "little") + signing._q                  # malleable copy: s >= q
    assert not signing.verify(pk, msg, sig[:32] + s.to_bytes(32, "little"))
    assert not signing.verify(pk[:31], msg, sig) and not signing.verify(pk, msg, sig[:63])
    assert not signing.verify(b"\xff" * 32, msg, sig)                    # not a point


@pytest.fixture
def key(tmp_path):
    return signing.create_key(tmp_path / "key" / "signing-key.json", "2026-12-20T00:00:00Z")


def test_key_file(tmp_path, key):
    path = tmp_path / "key" / "signing-key.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["key_id"] == key.key_id == signing.key_id(key.public)
    assert key.secret.hex() not in path.read_text(encoding="utf-8")
    if os.name == "nt":
        assert data["protected"] == "dpapi-user"
    assert signing.load_signer(path) == key
    assert signing.read_key_info(path)["public_key"] == key.public.hex()
    with pytest.raises(FileExistsError):
        signing.create_key(path, "x")
    other = signing.public_key(b"\x01" * 32).hex()
    path.write_text(json.dumps({**data, "public_key": other}), encoding="utf-8")
    with pytest.raises(ValueError, match="damaged"):
        signing.load_signer(path)


def test_trusted_keys_file(tmp_path, key):
    anchors = tmp_path / "anchors" / "anchors.jsonl"
    assert signing.trusted_keys(anchors) == {}
    signing.add_trusted_key(anchors, key, "now")
    signing.add_trusted_key(anchors, key, "now")                         # once only
    assert signing.trusted_keys(anchors) == {key.key_id: key.public}
    assert len(signing.keys_path(anchors).read_text(encoding="utf-8").splitlines()) == 1


def test_append_signs_and_table_is_append_only(cfg, key):
    with Ledger(cfg.db_path, cfg, signer=key) as led:
        fill(led, 3)
        rows = led.conn.execute("SELECT s.seq, s.key_id, s.sig, e.entry_hash FROM signatures s "
                                "JOIN entries e USING (seq) ORDER BY seq").fetchall()
        assert [r[0] for r in rows] == [1, 2, 3]
        assert all(signing.verify(key.public, bytes.fromhex(eh), bytes.fromhex(sig)) for _, _, sig, eh in rows)
        for sql in ("UPDATE signatures SET sig = 'x' WHERE seq = 1", "DELETE FROM signatures WHERE seq = 1",
                    "INSERT INTO signatures VALUES (2, 'k', 'x')"):
            with pytest.raises(Exception, match="append-only|newest entry|UNIQUE"):
                led.conn.execute(sql)
        assert missing_triggers(led.conn) == []
        led.conn.execute("DROP TRIGGER signatures_no_delete")
        assert missing_triggers(led.conn) == ["signatures_no_delete"]


def test_auto_signer_from_config(cfg, key, tmp_path):
    with Ledger(cfg.db_path, cfg._replace(signing_key_path=tmp_path / "key" / "signing-key.json")) as led:
        assert led.signer.key_id == key.key_id
    with Ledger(cfg.db_path, cfg._replace(signing_key_path=tmp_path / "key" / "signing-key.json",
                                          signing_enabled=False)) as led:
        assert led.signer is None
    broken = tmp_path / "broken.json"
    broken.write_text("{not json", encoding="utf-8")
    with Ledger(cfg.db_path, cfg._replace(signing_key_path=broken)) as led:
        assert led.signer is None and led.signer_error                    # still writes, unsigned
        assert led.append("s", "a", "note", "x", {}).seq == 1


def _check(led, key, cache=None):
    return signing.verify_signatures(led.conn, {key.key_id: key.public}, cache)


def test_verify_signatures(cfg, key):
    with Ledger(cfg.db_path, cfg, signer=None) as led:
        fill(led, 2)                                                       # before signing began
        assert _check(led, key).enabled is False
    with Ledger(cfg.db_path, cfg, signer=key) as led:
        fill(led, 3)
        r = _check(led, key)
        assert r.ok and (r.first_signed, r.signed, r.checked) == (3, 3, 3)
        assert signing.verify_signatures(led.conn, {}).failures[0].endswith("which isn't in the anchors repo")
    with Ledger(cfg.db_path, cfg, signer=None) as led:
        fill(led, 1)                                                       # written without the key
        assert _check(led, key).failures == ("seq 6: not signed",)
    other = signing.Signer(b"\x02" * 32, signing.public_key(b"\x02" * 32), "")
    other = other._replace(key_id=signing.key_id(other.public))
    with Ledger(cfg.db_path, cfg, signer=other) as led:
        fill(led, 1)
        bad = _check(led, key)
        assert "seq 7: signed by key" in bad.failures[1]


def test_edited_signature_or_entry_is_caught(cfg, key):
    with Ledger(cfg.db_path, cfg, signer=key) as led:
        fill(led, 3)
        bypass_triggers(led.conn)
        led.conn.execute("DROP TRIGGER signatures_no_update")
        sig = led.conn.execute("SELECT sig FROM signatures WHERE seq = 2").fetchone()[0]
        led.conn.execute("UPDATE signatures SET sig = ? WHERE seq = 2", (("0" if sig[0] != "0" else "1") + sig[1:],))
        assert _check(led, key).failures == ("seq 2: the signature doesn't match the entry",)
        led.conn.execute("UPDATE signatures SET sig = ? WHERE seq = 2", (sig,))
        led.conn.execute("UPDATE entries SET entry_hash = ? WHERE seq = 3", ("ab" * 32,))
        assert _check(led, key).failures == ("seq 3: the signature doesn't match the entry",)


def test_cache_skips_checked_rows_but_not_changes(cfg, key, tmp_path):
    cache = tmp_path / "ledger.db.sigcheck"
    with Ledger(cfg.db_path, cfg, signer=key) as led:
        fill(led, 4)
        assert _check(led, key, cache).checked == 4
        fill(led, 1)
        again = _check(led, key, cache)
        assert again.ok and again.checked == 1 and "the rest earlier" in again.message
        bypass_triggers(led.conn)
        led.conn.execute("DROP TRIGGER signatures_no_update")
        sig = led.conn.execute("SELECT sig FROM signatures WHERE seq = 1").fetchone()[0]
        led.conn.execute("UPDATE signatures SET sig = ? WHERE seq = 1", (sig[::-1],))
        r = _check(led, key, cache)                                       # a checked row changed: full check
        assert not r.ok and r.failures[0].startswith("seq 1:")


def test_enable_signing_and_status(cfg, tmp_path, monkeypatch):
    cfg = cfg._replace(signing_key_path=tmp_path / "home" / "signing-key.json")
    r = service.enable_signing(cfg)
    assert r["created"] and Path(r["keys_file"]).is_file()
    assert service.enable_signing(cfg)["created"] is False and service.enable_signing(cfg)["key_id"] == r["key_id"]
    with Ledger(cfg.db_path, cfg) as led:
        fill(led, 2)
    st = service.get_status(cfg=cfg)
    assert st.signatures_ok and st.signatures_on and st.signed_count == 2 and st.signing_key_trusted
    with pytest.raises(RuntimeError, match="turned off"):
        service.enable_signing(cfg._replace(signing_enabled=False))
    public = service.ROOT / "anchors" / "pytest-should-not-exist.jsonl"
    with pytest.raises(ValueError, match="inside this project"):
        service.enable_signing(cfg._replace(anchors_path=public))
    assert not public.exists() and not signing.keys_path(public).exists()


def test_hook_signs_with_the_configured_key(tmp_path):
    key_path = tmp_path / "key" / "signing-key.json"
    key = signing.create_key(key_path, "now")
    env = {**os.environ, "AGENT_LEDGER_DB": str(tmp_path / "ledger.db"), "AGENT_LEDGER_ERRORS": str(tmp_path / "e.log"),
           "AGENT_LEDGER_ANCHORS": str(tmp_path / "anchors.jsonl"), "AGENT_LEDGER_SIGNING_KEY": str(key_path)}
    event = {"session_id": "s1", "cwd": "C:\\work", "hook_event_name": "Stop", "stop_hook_active": False}
    p = subprocess.run([sys.executable, "-m", "agent_ledger.hooks"], input=json.dumps(event).encode(), env=env,
                       cwd=tmp_path, capture_output=True, timeout=30)
    assert p.returncode == 0 and p.stdout == b""
    with Ledger(tmp_path / "ledger.db", signer=None) as led:
        r = signing.verify_signatures(led.conn, {key.key_id: key.public})
    assert r.ok and r.signed == 1 and not (tmp_path / "e.log").exists()


# --- replacing the key --------------------------------------------------------------------------

@pytest.fixture
def signed_cfg(cfg, tmp_path):
    cfg = cfg._replace(signing_key_path=tmp_path / "home" / "signing-key.json")
    service.enable_signing(cfg)
    return cfg


def test_rotate_retires_the_old_key(signed_cfg, tmp_path):
    cfg = signed_cfg
    with Ledger(cfg.db_path, cfg) as led:
        fill(led, 2)
    leaked = tmp_path / "leaked-copy.json"                       # someone copied the old key file
    leaked.write_bytes(Path(cfg.signing_key_path).read_bytes())
    r = service.rotate_signing_key(cfg)
    assert r["last_seq"] == 2 and r["key_id"] != r["old_key_id"]
    assert signing.read_key_info(cfg.signing_key_path)["key_id"] == r["key_id"]
    assert not Path(str(cfg.signing_key_path) + ".new").exists()
    assert signing.retired_keys(cfg.anchors_path) == {r["old_key_id"]: 2}
    assert set(signing.trusted_keys(cfg.anchors_path)) == {r["key_id"], r["old_key_id"]}

    with Ledger(cfg.db_path, cfg) as led:
        fill(led, 2)
    st = service.get_status(cfg=cfg)
    assert st.signatures_ok and st.signed_count == 4 and st.signing_key_trusted
    assert sorted(st.signature_keys) == sorted([r["key_id"], r["old_key_id"]])

    with Ledger(cfg.db_path, cfg, signer=signing.load_signer(leaked)) as led:   # the old key, used again
        fill(led, 1)
    st = service.get_status(cfg=cfg)
    assert not st.signatures_ok
    assert st.signature_failures == [f"seq 5: signed by key {r['old_key_id']}, which was retired after seq 2"]


def test_a_running_ledger_picks_up_the_new_key(signed_cfg):
    cfg = signed_cfg
    with Ledger(cfg.db_path, cfg) as led:                        # e.g. the desktop app or the wrapper
        fill(led, 1)
        old = led.signer.key_id
        r = service.rotate_signing_key(cfg)
        fill(led, 1)
        assert led.signer.key_id == r["key_id"] != old
    assert service.get_status(cfg=cfg).signatures_ok


def test_rotate_refuses_without_a_key_or_into_the_public_repo(cfg, tmp_path):
    with pytest.raises(RuntimeError, match="turn on signing first"):
        service.rotate_signing_key(cfg._replace(signing_key_path=tmp_path / "none.json"))
    with pytest.raises(RuntimeError, match="turned off"):
        service.rotate_signing_key(cfg._replace(signing_enabled=False))
    key = tmp_path / "k" / "signing-key.json"
    signing.create_key(key, "now")
    public = service.ROOT / "anchors" / "pytest-should-not-exist.jsonl"
    with pytest.raises(ValueError, match="inside this project"):
        service.rotate_signing_key(cfg._replace(signing_key_path=key, anchors_path=public))
    assert not signing.keys_path(public).exists()


def test_cache_starts_over_when_a_key_is_retired(cfg, key, tmp_path):
    cache = tmp_path / "ledger.db.sigcheck"
    keys = {key.key_id: key.public}
    with Ledger(cfg.db_path, cfg, signer=key) as led:
        fill(led, 4)
        assert signing.verify_signatures(led.conn, keys, cache).ok
        r = signing.verify_signatures(led.conn, keys, cache, retired={key.key_id: 2})
        assert r.failures == (f"seq 3: signed by key {key.key_id}, which was retired after seq 2",
                              f"seq 4: signed by key {key.key_id}, which was retired after seq 2")


def test_retired_keys_reads_only_retire_lines(tmp_path, key):
    anchors = tmp_path / "a" / "anchors.jsonl"
    signing.add_trusted_key(anchors, key, "now")
    new = signing.create_key(tmp_path / "n.json", "now")
    signing.record_rotation(anchors, key.key_id, 7, new, "now")
    signing.record_rotation(anchors, key.key_id, 9, new, "later")     # a later, looser line doesn't widen it
    with signing.keys_path(anchors).open("a", encoding="utf-8") as fh:
        fh.write("not json\n" + '{"event":"retire","key_id":"x","last_seq":"3"}\n')
    assert signing.retired_keys(anchors) == {key.key_id: 7}
    assert set(signing.trusted_keys(anchors)) == {key.key_id, new.key_id}


def test_an_entry_written_during_rotation_waits_and_gets_the_new_key(signed_cfg, monkeypatch):
    import threading
    import time
    cfg = signed_cfg
    with Ledger(cfg.db_path, cfg) as led:
        fill(led, 1)
    inside = threading.Event()
    real_create = signing.create_key

    def slow_create(path, at):                  # rotation is now holding the write lock
        inside.set()
        time.sleep(0.6)
        return real_create(path, at)
    monkeypatch.setattr(signing, "create_key", slow_create)

    def writer():
        inside.wait(5)
        with Ledger(cfg.db_path, cfg) as led:   # like a hook firing mid-rotation
            fill(led, 1)
    t = threading.Thread(target=writer)
    t.start()
    r = service.rotate_signing_key(cfg)
    t.join(10)
    with Ledger(cfg.db_path, cfg, signer=None) as led:
        rows = led.conn.execute("SELECT seq, key_id FROM signatures ORDER BY seq").fetchall()
    assert r["last_seq"] == 1 and rows == [(1, r["old_key_id"]), (2, r["key_id"])]
    assert service.get_status(cfg=cfg).signatures_ok
