"""RFC 3161 timestamps: request encoding, parsing, signature checks, storage and verification.

The four replies in fixtures/tsa/ are real tokens from DigiCert, Sectigo, FreeTSA and SSL.com
for the SHA-256 of a synthetic string. They cover RSA and ECDSA (P-256 and P-384) signers.
No test reaches a real authority: conftest blocks the network; the request test uses a
local fake server.
"""
from __future__ import annotations

import hashlib
import http.server
import json
import shutil
import sqlite3
import threading
from pathlib import Path

import pytest

from agent_ledger import timestamp as ts

FIX = Path(__file__).parent / "fixtures" / "tsa"
HASH = hashlib.sha256(b"agent-audit-ledger synthetic test").digest()
REPLIES = {p.stem: p.read_bytes() for p in sorted(FIX.glob("*.tsr"))}


def test_fixtures_are_the_four_authorities():
    assert set(REPLIES) == {"timestamp.digicert.com", "timestamp.sectigo.com", "freetsa.org", "ts.ssl.com"}


@pytest.mark.parametrize("name", sorted(REPLIES))
def test_real_tokens_check_out(name):
    tok = ts.parse_response(REPLIES[name])
    chk = ts.check_token(tok, HASH)
    assert chk.ok, chk.problems
    assert tok.hash_alg == "sha256" and tok.imprint == HASH
    assert chk.gen_time.year == 2026 and chk.tsa
    assert chk.trust in ("windows-root", "unknown-root", "incomplete-chain")


@pytest.mark.parametrize("name", sorted(REPLIES))
def test_tampering_is_caught(name):
    raw = REPLIES[name]
    tok = ts.parse_response(raw)
    other = bytearray(HASH)
    other[0] ^= 1
    assert "different hash" in ts.check_token(tok, bytes(other)).problems[0]

    i = raw.find(tok.gen_time.strftime("%Y%m%d%H%M%S").encode())
    edited_time = bytearray(raw)
    edited_time[i + 3] ^= 1                                  # 2026 -> 2027 inside the signed info
    chk = ts.check_token(ts.parse_response(bytes(edited_time)), HASH)
    assert not chk.ok and "signed digest doesn't match" in chk.problems[0]

    j = raw.find(tok.signature) + 20
    edited_sig = bytearray(raw)
    edited_sig[j] ^= 1
    chk = ts.check_token(ts.parse_response(bytes(edited_sig)), HASH)
    assert not chk.ok and any("signature doesn't check out" in p for p in chk.problems)


def test_signer_kinds_cover_rsa_and_both_curves():
    keys = {n: ts.parse_response(r).signer() for n, r in REPLIES.items()}
    assert keys["timestamp.digicert.com"].key_alg == ts.RSA_KEY
    assert keys["freetsa.org"].key_param == "1.3.132.0.34"            # P-384
    assert keys["ts.ssl.com"].key_param == "1.2.840.10045.3.1.7"      # P-256


@pytest.mark.parametrize("curve", sorted(ts.CURVES))
def test_curve_constants(curve):
    p, a, b, gx, gy, n = ts.CURVES[curve]
    assert (gy * gy - (gx ** 3 + a * gx + b)) % p == 0               # G is on the curve
    assert ts._ec_mul(n, (gx, gy), p, a) is None                      # and has order n


def test_der_helpers_round_trip():
    for o in ("2.16.840.1.101.3.4.2.1", "1.2.840.113549.1.9.16.1.4", "2.5.29.37"):
        assert ts.oid(ts.parse(ts.enc_oid(o))) == o
    for i in (0, 1, 127, 128, 255, 2 ** 63 - 1, -1):
        assert ts.integer(ts.parse(ts.enc_int(i))) == i
    with pytest.raises(ts.DerError):
        ts.parse(b"\x30\x05\x02\x01")                                # truncated
    with pytest.raises(ts.DerError):
        ts.parse(b"\x30\x80\x00\x00")                                # indefinite length


def test_request_encoding():
    req = ts.parse(ts.build_request(HASH, 12345)).kids()
    assert ts.integer(req[0]) == 1
    alg, digest = req[1].kids()
    assert ts.oid(alg.kids()[0]) == "2.16.840.1.101.3.4.2.1" and digest.value == HASH
    assert ts.integer(req[2]) == 12345 and req[3].raw == b"\x01\x01\xff"


def test_refusal_is_explained():
    status = ts.tlv(0x30, ts.enc_int(2) + ts.tlv(0x30, ts.tlv(0x0C, b"bad request")))
    with pytest.raises(ValueError, match="refused the request .status 2: bad request"):
        ts.parse_response(ts.tlv(0x30, status))


class FakeTSA(http.server.BaseHTTPRequestHandler):
    reply = b""
    seen: list = []

    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        FakeTSA.seen.append((self.headers["Content-Type"], body))
        self.send_response(200)
        self.send_header("Content-Type", "application/timestamp-reply")
        self.end_headers()
        self.wfile.write(FakeTSA.reply)

    def log_message(self, *a):
        pass


@pytest.fixture
def fake_tsa():
    srv = http.server.HTTPServer(("127.0.0.1", 0), FakeTSA)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    FakeTSA.seen = []
    yield f"http://127.0.0.1:{srv.server_address[1]}/tsr"
    srv.shutdown()


def test_request_round_trip(fake_tsa, monkeypatch):
    FakeTSA.reply = REPLIES["timestamp.digicert.com"]
    nonce = ts.parse_response(FakeTSA.reply).nonce
    monkeypatch.setattr(ts.secrets, "randbits", lambda n: nonce)       # the saved reply's nonce
    reply, tok, chk = ts.request(HASH, fake_tsa)
    assert chk.ok and reply == FakeTSA.reply
    ctype, body = FakeTSA.seen[0]
    assert ctype == "application/timestamp-query" and body == ts.build_request(HASH, nonce)

    monkeypatch.setattr(ts.secrets, "randbits", lambda n: 7)           # a replayed reply: wrong nonce
    with pytest.raises(ValueError, match="nonce"):
        ts.request(HASH, fake_tsa)


def test_no_network_in_tests():
    with pytest.raises(OSError, match="don't use the network"):
        ts.request(HASH, "http://timestamp.digicert.com", timeout=1)


# --- storage and verification against a ledger ---------------------------------------------------

def tiny_ledger(entry_hash: str) -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE entries (seq INTEGER PRIMARY KEY, entry_hash TEXT)")
    conn.execute("INSERT INTO entries VALUES (1, ?)", (entry_hash,))
    return conn


def test_timestamp_anchor_and_verify(tmp_path, fake_tsa, monkeypatch):
    anchors = tmp_path / "anchors" / "anchors.jsonl"
    anchors.parent.mkdir()
    FakeTSA.reply = REPLIES["ts.ssl.com"]
    monkeypatch.setattr(ts.secrets, "randbits", lambda n: ts.parse_response(FakeTSA.reply).nonce)
    rec = ts.timestamp_anchor(anchors, {"seq": 1, "entry_hash": HASH.hex()},
                              ["http://127.0.0.1:1/down", fake_tsa])          # the first one fails over
    assert rec["seq"] == 1 and rec["file"] == "seq-00000001-127.0.0.1.tsr"
    assert (ts.ts_dir(anchors) / rec["file"]).read_bytes() == FakeTSA.reply
    assert ts.last_timestamp(anchors) == rec

    good = ts.verify_timestamps(tiny_ledger(HASH.hex()), anchors)
    assert good.ok and good.count == 1 and "latest covers seq 1" in good.message

    changed = ts.verify_timestamps(tiny_ledger("00" * 32), anchors)       # the ledger was rewritten
    assert not changed.ok and "different hash" in changed.failures[0]

    (ts.ts_dir(anchors) / rec["file"]).unlink()
    gone = ts.verify_timestamps(tiny_ledger(HASH.hex()), anchors)
    assert not gone.ok and "is missing" in gone.failures[0]


def test_timestamp_beyond_the_ledger_fails(tmp_path):
    anchors = tmp_path / "anchors.jsonl"
    d = ts.ts_dir(anchors)
    d.mkdir()
    shutil.copy(FIX / "freetsa.org.tsr", d / "x.tsr")
    ts.index_path(anchors).write_text(json.dumps({"seq": 9, "entry_hash": HASH.hex(), "file": "x.tsr"}) + "\n",
                                      encoding="utf-8")
    r = ts.verify_timestamps(tiny_ledger(HASH.hex()), anchors)
    assert not r.ok and "no such entry" in r.failures[0]
    assert ts.verify_timestamps(tiny_ledger(HASH.hex()), tmp_path / "none" / "a.jsonl").message == \
        "no trusted timestamps yet"


def test_all_authorities_down(tmp_path):
    with pytest.raises(RuntimeError, match="no timestamp authority answered: 127.0.0.1"):
        ts.timestamp_anchor(tmp_path / "a.jsonl", {"seq": 1, "entry_hash": HASH.hex()},
                            ["http://127.0.0.1:1/x"], timeout=2)
    assert not ts.ts_dir(tmp_path / "a.jsonl").exists()
