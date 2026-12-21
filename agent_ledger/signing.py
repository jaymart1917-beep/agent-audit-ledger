"""Ed25519-signed entries, standard library only.

Every entry's hash is signed with a key kept on this PC, so an entry added by anything
that doesn't hold the key (a direct SQLite edit, a copied or synced ledger, another
program writing to the file) shows up as unsigned or wrongly signed. The public key is
kept in the private anchors repo, which is what `verify` trusts.

The private key is stored outside the project, encrypted with Windows DPAPI for the
current user. That keeps it out of backups, repos and other accounts. It does NOT keep
it from a program running as you: Claude Code runs as you, and could read it. Signing
says "written by something that held this PC's key", not "written by the hook".

Ed25519 follows RFC 8032 (section 6 reference code, with extended coordinates).
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import sqlite3
from pathlib import Path
from typing import NamedTuple       # not dataclasses: ~30 ms to import, and the hook loads this

# --- Ed25519 (RFC 8032) ---------------------------------------------------------------------

_p = 2 ** 255 - 19
_d = -121665 * pow(121666, _p - 2, _p) % _p
_q = 2 ** 252 + 27742317777372353535851937790883648493
_SQRT_M1 = pow(2, (_p - 1) // 4, _p)


def _add(P, Q):
    A = (P[1] - P[0]) * (Q[1] - Q[0]) % _p
    B = (P[1] + P[0]) * (Q[1] + Q[0]) % _p
    C = 2 * P[3] * Q[3] * _d % _p
    D = 2 * P[2] * Q[2] % _p
    E, F, G, H = B - A, D - C, D + C, B + A
    return E * F % _p, G * H % _p, F * G % _p, E * H % _p


def _double(P):
    A = P[0] * P[0] % _p
    B = P[1] * P[1] % _p
    C = 2 * P[2] * P[2] % _p
    H = A + B
    E = H - (P[0] + P[1]) * (P[0] + P[1])
    G = A - B
    F = C + G
    return E * F % _p, G * H % _p, F * G % _p, E * H % _p


def _mul(s: int, P):
    Q = (0, 1, 1, 0)
    while s > 0:
        if s & 1:
            Q = _add(Q, P)
        P = _double(P)
        s >>= 1
    return Q


def _equal(P, Q) -> bool:
    return (P[0] * Q[2] - Q[0] * P[2]) % _p == 0 and (P[1] * Q[2] - Q[1] * P[2]) % _p == 0


def _recover_x(y: int, sign: int):
    if y >= _p:
        return None
    x2 = (y * y - 1) * pow(_d * y * y + 1, _p - 2, _p) % _p
    if x2 == 0:
        return None if sign else 0
    x = pow(x2, (_p + 3) // 8, _p)
    if (x * x - x2) % _p:
        x = x * _SQRT_M1 % _p
    if (x * x - x2) % _p:
        return None
    if (x & 1) != sign:
        x = _p - x
    return x


_gy = 4 * pow(5, _p - 2, _p) % _p
_gx = _recover_x(_gy, 0)
_G = (_gx, _gy, 1, _gx * _gy % _p)

# Fixed-base table: _G_TABLE[i] = 2^i * G, so multiples of G need only additions.
_G_TABLE = []
_P = _G
for _ in range(256):
    _G_TABLE.append(_P)
    _P = _double(_P)
del _P


def _mul_g(s: int):
    Q, i = (0, 1, 1, 0), 0
    while s > 0:
        if s & 1:
            Q = _add(Q, _G_TABLE[i])
        s >>= 1
        i += 1
    return Q


def _compress(P) -> bytes:
    zinv = pow(P[2], _p - 2, _p)
    x, y = P[0] * zinv % _p, P[1] * zinv % _p
    return int.to_bytes(y | ((x & 1) << 255), 32, "little")


def _decompress(s: bytes):
    if len(s) != 32:
        return None
    y = int.from_bytes(s, "little")
    sign = y >> 255
    y &= (1 << 255) - 1
    x = _recover_x(y, sign)
    return None if x is None else (x, y, 1, x * y % _p)


def _expand(secret: bytes) -> tuple[int, bytes]:
    if len(secret) != 32:
        raise ValueError("an Ed25519 secret key is 32 bytes")
    h = hashlib.sha512(secret).digest()
    a = int.from_bytes(h[:32], "little")
    a &= (1 << 254) - 8
    a |= 1 << 254
    return a, h[32:]


def public_key(secret: bytes) -> bytes:
    return _compress(_mul_g(_expand(secret)[0]))


def sign(secret: bytes, msg: bytes, public: bytes | None = None) -> bytes:
    a, prefix = _expand(secret)
    A = public or _compress(_mul_g(a))
    r = int.from_bytes(hashlib.sha512(prefix + msg).digest(), "little") % _q
    R = _compress(_mul_g(r))
    h = int.from_bytes(hashlib.sha512(R + A + msg).digest(), "little") % _q
    return R + int.to_bytes((r + h * a) % _q, 32, "little")


def verify(public: bytes, msg: bytes, signature: bytes) -> bool:
    if len(public) != 32 or len(signature) != 64:
        return False
    A, R = _decompress(public), _decompress(signature[:32])
    if A is None or R is None:
        return False
    s = int.from_bytes(signature[32:], "little")
    if s >= _q:
        return False
    h = int.from_bytes(hashlib.sha512(signature[:32] + public + msg).digest(), "little") % _q
    return _equal(_mul_g(s), _add(R, _mul(h, A)))


def key_id(public: bytes) -> str:
    return hashlib.sha256(public).hexdigest()[:16]


# --- keeping the private key (DPAPI on Windows) ------------------------------------------------

_ENTROPY = b"agent-audit-ledger signing key v1"


def _dpapi(data: bytes, protect: bool) -> bytes:
    import ctypes
    from ctypes import wintypes

    class Blob(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

    def blob(b: bytes):
        buf = ctypes.create_string_buffer(b, len(b))
        return Blob(len(b), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char))), buf

    crypt32, kernel32 = ctypes.windll.crypt32, ctypes.windll.kernel32
    (inp, _k1), (ent, _k2), out = blob(data), blob(_ENTROPY), Blob()
    fn = crypt32.CryptProtectData if protect else crypt32.CryptUnprotectData
    ok = fn(ctypes.byref(inp), None, ctypes.byref(ent), None, None, 0x1, ctypes.byref(out))  # UI_FORBIDDEN
    if not ok:
        raise OSError(f"DPAPI {'protect' if protect else 'unprotect'} failed (error {ctypes.GetLastError()})")
    try:
        return ctypes.string_at(out.pbData, out.cbData)
    finally:
        kernel32.LocalFree(out.pbData)


class Signer(NamedTuple):
    secret: bytes
    public: bytes
    key_id: str

    def sign(self, entry_hash_hex: str) -> str:
        return sign(self.secret, bytes.fromhex(entry_hash_hex), self.public).hex()


def create_key(path: Path, created_at: str) -> Signer:
    """A new key file. Refuses to overwrite one."""
    path = Path(path)
    if path.exists():
        raise FileExistsError(f"a signing key already exists at {path}")
    secret = os.urandom(32)
    pub = public_key(secret)
    if os.name == "nt":
        protected, blob = "dpapi-user", _dpapi(secret, True)
    else:
        protected, blob = "none", secret
    data = dict(v=1, key_id=key_id(pub), public_key=pub.hex(), created_at=created_at, protected=protected,
                secret=base64.b64encode(blob).decode("ascii"))
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2)
    return Signer(secret, pub, data["key_id"])


def read_key_info(path: Path) -> dict | None:
    """The key file's public parts, without decrypting anything."""
    try:
        d = json.loads(Path(path).read_text(encoding="utf-8"))
        return {k: d[k] for k in ("key_id", "public_key", "created_at", "protected")}
    except (OSError, ValueError, KeyError):
        return None


def load_signer(path: Path) -> Signer:
    d = json.loads(Path(path).read_text(encoding="utf-8"))
    blob = base64.b64decode(d["secret"])
    secret = _dpapi(blob, False) if d.get("protected") == "dpapi-user" else blob
    pub = bytes.fromhex(d["public_key"])
    if len(secret) != 32 or public_key(secret) != pub:
        raise ValueError("the signing key file is damaged: its secret doesn't match its public key")
    return Signer(secret, pub, key_id(pub))


# --- trusted public keys, kept in the anchors repo ------------------------------------------------

def keys_path(anchors_path: Path) -> Path:
    return Path(anchors_path).resolve().parent / "signing-keys.jsonl"


def trusted_keys(anchors_path: Path) -> dict[str, bytes]:
    out: dict[str, bytes] = {}
    p = keys_path(anchors_path)
    if p.is_file():
        for line in p.read_text(encoding="utf-8").splitlines():
            try:
                d = json.loads(line)
                pub = bytes.fromhex(d["public_key"])
                if len(pub) == 32 and key_id(pub) == d.get("key_id", key_id(pub)):
                    out[key_id(pub)] = pub
            except (ValueError, KeyError, TypeError):
                continue
    return out


def add_trusted_key(anchors_path: Path, signer: Signer, created_at: str, label: str = "this PC") -> None:
    p = keys_path(anchors_path)
    if signer.key_id in trusted_keys(anchors_path):
        return
    p.parent.mkdir(parents=True, exist_ok=True)
    rec = dict(key_id=signer.key_id, public_key=signer.public.hex(), algorithm="ed25519",
               created_at=created_at, label=label)
    with p.open("a", encoding="utf-8", newline="\n") as fh:
        fh.write(json.dumps(rec, sort_keys=True, separators=(",", ":")) + "\n")


def retired_keys(anchors_path: Path) -> dict[str, int]:
    """key_id -> the last seq it may sign, from "retire" lines. Its signatures up to there stay valid."""
    out: dict[str, int] = {}
    p = keys_path(anchors_path)
    if p.is_file():
        for line in p.read_text(encoding="utf-8").splitlines():
            try:
                d = json.loads(line)
                if d.get("event") == "retire" and isinstance(d.get("last_seq"), int):
                    kid = str(d["key_id"])
                    out[kid] = min(out.get(kid, d["last_seq"]), d["last_seq"])   # the earliest one wins
            except (ValueError, KeyError, TypeError, AttributeError):
                continue
    return out


def record_rotation(anchors_path: Path, old_key_id: str, last_seq: int, new: Signer, at: str,
                    label: str = "this PC") -> None:
    """Trust the new key and retire the old one after last_seq, in one write."""
    p = keys_path(anchors_path)
    p.parent.mkdir(parents=True, exist_ok=True)
    lines = []
    if new.key_id not in trusted_keys(anchors_path):
        lines.append(dict(key_id=new.key_id, public_key=new.public.hex(), algorithm="ed25519",
                          created_at=at, label=label))
    lines.append(dict(event="retire", key_id=old_key_id, last_seq=int(last_seq), retired_at=at,
                      replaced_by=new.key_id))
    with p.open("a", encoding="utf-8", newline="\n") as fh:
        fh.write("".join(json.dumps(d, sort_keys=True, separators=(",", ":")) + "\n" for d in lines))


# --- checking the signatures in a ledger ---------------------------------------------------------

class SignatureCheck(NamedTuple):
    ok: bool
    enabled: bool                  # some entry has ever been signed
    first_signed: int | None
    checked: int                   # signatures verified this time (the rest came from the cache)
    signed: int
    failures: tuple = ()
    keys: tuple = ()               # key ids that signed entries
    message: str = ""


def _has_table(conn: sqlite3.Connection) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='signatures'").fetchone() is not None


def verify_signatures(conn: sqlite3.Connection, keys: dict[str, bytes], cache_path: Path | None = None,
                      max_failures: int = 20, retired: dict[str, int] | None = None) -> SignatureCheck:
    """From the first signed entry on, every entry must carry a valid signature by a trusted key,
    and a retired key (see retired_keys) only up to the last seq it was allowed to sign.

    `cache_path` remembers how far a full check got (a digest of every row up to there), so later
    checks only verify new signatures. Any change to an earlier row changes the digest and forces
    a full check. `verify` on the command line never uses the cache.
    """
    if not _has_table(conn):
        return SignatureCheck(True, False, None, 0, 0, message="entries aren't signed")
    first = conn.execute("SELECT MIN(seq) FROM signatures").fetchone()[0]
    if first is None:
        return SignatureCheck(True, False, None, 0, 0, message="entries aren't signed")
    cache = {}
    if cache_path is not None:
        try:
            cache = json.loads(Path(cache_path).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            cache = {}
    retired = dict(retired or {})
    if cache.get("keys") != sorted(keys) or cache.get("first") != first or cache.get("retired", {}) != retired:
        cache = {}
    cached_seq, cached_digest = int(cache.get("seq", 0)), cache.get("digest", "")
    running = hashlib.sha256()
    failures, used, checked, signed, last_seq, trusted_to = [], set(), 0, 0, 0, 0
    rows = conn.execute("SELECT e.seq, e.entry_hash, s.key_id, s.sig FROM entries e "
                        "LEFT JOIN signatures s ON s.seq = e.seq WHERE e.seq >= ? ORDER BY e.seq", (first,))
    for seq, eh, kid, sig in rows:
        last_seq = seq
        running.update(f"{seq}:{eh}:{kid}:{sig}|".encode())
        if sig is None:
            failures.append(f"seq {seq}: not signed")
        else:
            signed += 1
            used.add(kid)
            if seq <= cached_seq:
                if seq == cached_seq and running.hexdigest() == cached_digest:
                    trusted_to = seq            # everything so far matches what was checked before
                continue
            if kid not in keys:
                failures.append(f"seq {seq}: signed by key {kid}, which isn't in the anchors repo")
            elif kid in retired and seq > retired[kid]:
                failures.append(f"seq {seq}: signed by key {kid}, which was retired after seq {retired[kid]}")
            else:
                checked += 1
                try:
                    good = verify(keys[kid], bytes.fromhex(eh), bytes.fromhex(sig))
                except ValueError:
                    good = False
                if not good:
                    failures.append(f"seq {seq}: the signature doesn't match the entry")
        if len(failures) >= max_failures:
            failures.append("(stopped after the first problems)")
            break
    if cached_seq and trusted_to != cached_seq:
        # the cached range changed: start again without the cache
        return verify_signatures(conn, keys, None, max_failures, retired)
    ok = not failures
    if ok and cache_path is not None and last_seq:
        try:
            Path(cache_path).write_text(json.dumps(dict(seq=last_seq, digest=running.hexdigest(), first=first,
                                                        keys=sorted(keys), retired=retired)), encoding="utf-8")
        except OSError:
            pass
    if ok:
        msg = (f"{signed} entries signed since seq {first} by key{'s' if len(used) > 1 else ''} "
               f"{', '.join(sorted(used))}"
               + (f" ({checked} checked now, the rest earlier)" if checked < signed else ""))
    else:
        msg = f"{len([f for f in failures if f.startswith('seq')])} problem(s) from seq {first} on"
    return SignatureCheck(ok, True, first, checked, signed, tuple(failures), tuple(sorted(used)), msg)
