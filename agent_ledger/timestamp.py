"""RFC 3161 trusted timestamps for anchors, standard library only.

An anchor in git proves an entry hash existed when it was committed, but you control
both the PC and the GitHub account, so git dates can be faked. A timestamp authority
(TSA) signs "this hash existed at this time" with its own key. Only the 32-byte entry
hash and a random nonce are sent to it; nothing from the ledger itself.

What is checked here, without OpenSSL:
- the token's message imprint is the ledger entry's hash, and the nonce matches;
- the CMS signature over the token (RSA PKCS#1 v1.5, or ECDSA on P-256/P-384);
- the signing certificate is the one the token names, is for timestamping, and was
  valid at the time it gives;
- the chain of certificate signatures up to a root in Windows' own trusted store.
Revocation is not checked. `openssl ts -verify` can check any token independently.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

# --- DER --------------------------------------------------------------------------------------

class DerError(ValueError):
    pass


@dataclass
class Node:
    tag: int
    raw: bytes        # the whole TLV
    value: bytes      # its contents

    def kids(self) -> list["Node"]:
        return list(_iter(self.value))


def _read(buf: bytes, pos: int) -> tuple[Node, int]:
    if pos + 2 > len(buf):
        raise DerError("truncated")
    tag = buf[pos]
    if tag & 0x1F == 0x1F:
        raise DerError("high tag numbers aren't supported")
    ln, p = buf[pos + 1], pos + 2
    if ln & 0x80:
        k = ln & 0x7F
        if k == 0 or k > 4 or p + k > len(buf):
            raise DerError("indefinite or oversized length")
        ln, p = int.from_bytes(buf[p:p + k], "big"), p + k
    end = p + ln
    if end > len(buf):
        raise DerError("truncated")
    return Node(tag, bytes(buf[pos:end]), bytes(buf[p:end])), end


def _iter(buf: bytes):
    pos = 0
    while pos < len(buf):
        node, pos = _read(buf, pos)
        yield node


def parse(buf: bytes) -> Node:
    node, end = _read(buf, 0)
    if end != len(buf):
        raise DerError("trailing data")
    return node


def oid(n: Node) -> str:
    if n.tag != 0x06:
        raise DerError("expected an OID")
    v, parts, acc = n.value, [], 0
    for b in v:
        acc = (acc << 7) | (b & 0x7F)
        if not b & 0x80:
            parts.append(acc)
            acc = 0
    first = min(parts[0] // 40, 2)
    return ".".join(str(x) for x in [first, parts[0] - 40 * first, *parts[1:]])


def integer(n: Node) -> int:
    if n.tag != 0x02:
        raise DerError("expected an INTEGER")
    return int.from_bytes(n.value, "big", signed=True)


def bits(n: Node) -> bytes:
    if n.tag != 0x03 or not n.value:
        raise DerError("expected a BIT STRING")
    return n.value[1:]


def der_time(n: Node) -> datetime:
    s = n.value.decode("ascii")
    if n.tag == 0x17:                                   # UTCTime YYMMDDHHMMSSZ
        yy = int(s[:2])
        s = ("19" if yy >= 50 else "20") + s
    elif n.tag != 0x18:
        raise DerError("expected a time")
    s = s.rstrip("Z")
    main, _, frac = s.partition(".")
    dt = datetime.strptime(main, "%Y%m%d%H%M%S").replace(tzinfo=timezone.utc)
    if frac:
        dt = dt.replace(microsecond=int((frac + "000000")[:6]))
    return dt


def _len(n: int) -> bytes:
    if n < 0x80:
        return bytes([n])
    b = n.to_bytes((n.bit_length() + 7) // 8, "big")
    return bytes([0x80 | len(b)]) + b


def tlv(tag: int, value: bytes) -> bytes:
    return bytes([tag]) + _len(len(value)) + value


def enc_int(i: int) -> bytes:
    return tlv(0x02, i.to_bytes(max(1, (i.bit_length() + 8) // 8), "big", signed=True))


def enc_oid(dotted: str) -> bytes:
    p = [int(x) for x in dotted.split(".")]
    out = bytearray()
    for v in [40 * p[0] + p[1], *p[2:]]:
        chunk = [v & 0x7F]
        v >>= 7
        while v:
            chunk.append(0x80 | (v & 0x7F))
            v >>= 7
        out += bytes(reversed(chunk))
    return tlv(0x06, bytes(out))


# --- algorithms -------------------------------------------------------------------------------

HASH_OIDS = {"1.3.14.3.2.26": "sha1", "2.16.840.1.101.3.4.2.1": "sha256",
             "2.16.840.1.101.3.4.2.2": "sha384", "2.16.840.1.101.3.4.2.3": "sha512"}
OID_OF_HASH = {v: k for k, v in HASH_OIDS.items()}
SIG_ALGS = {"1.2.840.113549.1.1.1": ("rsa", None), "1.2.840.113549.1.1.5": ("rsa", "sha1"),
            "1.2.840.113549.1.1.11": ("rsa", "sha256"), "1.2.840.113549.1.1.12": ("rsa", "sha384"),
            "1.2.840.113549.1.1.13": ("rsa", "sha512"), "1.2.840.10045.4.3.2": ("ecdsa", "sha256"),
            "1.2.840.10045.4.3.3": ("ecdsa", "sha384"), "1.2.840.10045.4.3.4": ("ecdsa", "sha512"),
            "1.2.840.10045.4.1": ("ecdsa", "sha1")}
RSA_KEY, EC_KEY = "1.2.840.113549.1.1.1", "1.2.840.10045.2.1"
ID_SIGNED_DATA, ID_TSTINFO = "1.2.840.113549.1.7.2", "1.2.840.113549.1.9.16.1.4"
ATTR_CONTENT_TYPE, ATTR_DIGEST = "1.2.840.113549.1.9.3", "1.2.840.113549.1.9.4"
ATTR_SIGNING_CERT, ATTR_SIGNING_CERT_V2 = "1.2.840.113549.1.9.16.2.12", "1.2.840.113549.1.9.16.2.47"
EKU_TIMESTAMPING = "1.3.6.1.5.5.7.3.8"

# NIST curves: (p, a, b, Gx, Gy, n)
CURVES = {
    "1.2.840.10045.3.1.7": (  # P-256
        0xffffffff00000001000000000000000000000000ffffffffffffffffffffffff,
        0xffffffff00000001000000000000000000000000fffffffffffffffffffffffc,
        0x5ac635d8aa3a93e7b3ebbd55769886bc651d06b0cc53b0f63bce3c3e27d2604b,
        0x6b17d1f2e12c4247f8bce6e563a440f277037d812deb33a0f4a13945d898c296,
        0x4fe342e2fe1a7f9b8ee7eb4a7c0f9e162bce33576b315ececbb6406837bf51f5,
        0xffffffff00000000ffffffffffffffffbce6faada7179e84f3b9cac2fc632551),
    "1.3.132.0.34": (  # P-384
        0xfffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffeffffffff0000000000000000ffffffff,
        0xfffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffeffffffff0000000000000000fffffffc,
        0xb3312fa7e23ee7e4988e056be3f82d19181d9c6efe8141120314088f5013875ac656398d8a2ed19d2a85c8edd3ec2aef,
        0xaa87ca22be8b05378eb1c71ef320ad746e1d3b628ba79b9859f741e082542a385502f25dbf55296c3a545e3872760ab7,
        0x3617de4a96262c6f5d9e98bf9292dc29f8f41dbd289a147ce9da3113b5f0b8c00a60b1ce1d7e819d7a431d7c90ea0e5f,
        0xffffffffffffffffffffffffffffffffffffffffffffffffc7634d81f4372ddf581a0db248b0a77aecec196accc52973),
}


def _rsa_ok(key: bytes, hash_name: str, data: bytes, sig: bytes) -> bool:
    n, e = (integer(k) for k in parse(key).kids()[:2])
    k = (n.bit_length() + 7) // 8
    if len(sig) > k:
        return False
    m = pow(int.from_bytes(sig, "big"), e, n).to_bytes(k, "big")
    h = hashlib.new(hash_name, data).digest()
    for params in (b"\x05\x00", b""):          # the AlgorithmIdentifier may or may not carry NULL
        di = tlv(0x30, tlv(0x30, enc_oid(OID_OF_HASH[hash_name]) + params) + tlv(0x04, h))
        if k < len(di) + 11:
            return False
        if hmac.compare_digest(m, b"\x00\x01" + b"\xff" * (k - len(di) - 3) + b"\x00" + di):
            return True
    return False


def _ec_add(P, Q, p, a):
    if P is None:
        return Q
    if Q is None:
        return P
    if P[0] == Q[0]:
        if (P[1] + Q[1]) % p == 0:
            return None
        lam = (3 * P[0] * P[0] + a) * pow(2 * P[1], -1, p) % p
    else:
        lam = (Q[1] - P[1]) * pow(Q[0] - P[0], -1, p) % p
    x = (lam * lam - P[0] - Q[0]) % p
    return x, (lam * (P[0] - x) - P[1]) % p


def _ec_mul(k, P, p, a):
    R = None
    for bit in bin(k)[2:]:
        R = _ec_add(R, R, p, a)
        if bit == "1":
            R = _ec_add(R, P, p, a)
    return R


def _ecdsa_ok(curve_oid: str, key: bytes, hash_name: str, data: bytes, sig: bytes) -> bool:
    if curve_oid not in CURVES:
        raise ValueError(f"unsupported curve {curve_oid}")
    p, a, b, gx, gy, n = CURVES[curve_oid]
    size = (p.bit_length() + 7) // 8
    if len(key) != 1 + 2 * size or key[0] != 4:
        return False
    Q = (int.from_bytes(key[1:1 + size], "big"), int.from_bytes(key[1 + size:], "big"))
    if (Q[1] * Q[1] - (Q[0] ** 3 + a * Q[0] + b)) % p:
        return False                                    # not on the curve
    r, s = (integer(x) for x in parse(sig).kids()[:2])
    if not (0 < r < n and 0 < s < n):
        return False
    h = hashlib.new(hash_name, data).digest()
    e = int.from_bytes(h, "big") >> max(0, len(h) * 8 - n.bit_length())
    w = pow(s, -1, n)
    X = _ec_add(_ec_mul(e * w % n, (gx, gy), p, a), _ec_mul(r * w % n, Q, p, a), p, a)
    return X is not None and X[0] % n == r


# --- certificates -----------------------------------------------------------------------------

NAME_KEYS = {"2.5.4.3": "CN", "2.5.4.10": "O", "2.5.4.11": "OU", "2.5.4.6": "C"}


def _name(n: Node) -> dict:
    out = {}
    for rdn in n.kids():
        for atv in rdn.kids():
            k, v = atv.kids()[:2]
            key = NAME_KEYS.get(oid(k))
            if key and key not in out:
                out[key] = v.value.decode("utf-8", "replace")
    return out


@dataclass
class Cert:
    raw: bytes
    tbs: bytes
    sig_alg: str
    signature: bytes
    serial: int
    issuer_raw: bytes
    subject_raw: bytes
    subject: dict
    issuer: dict
    not_before: datetime
    not_after: datetime
    key_alg: str
    key_param: str
    key: bytes
    ski: bytes = b""
    eku: list = field(default_factory=list)

    @property
    def label(self) -> str:
        return self.subject.get("CN") or self.subject.get("O") or "unknown"

    @property
    def self_signed(self) -> bool:
        return self.subject_raw == self.issuer_raw

    def verifies(self, sig_alg: str, data: bytes, signature: bytes, digest: str | None = None) -> bool:
        kind, h = SIG_ALGS.get(sig_alg, (None, None))
        h = h or digest
        if kind is None or h is None:
            raise ValueError(f"unsupported signature algorithm {sig_alg}")
        if kind == "rsa" and self.key_alg == RSA_KEY:
            return _rsa_ok(self.key, h, data, signature)
        if kind == "ecdsa" and self.key_alg == EC_KEY:
            return _ecdsa_ok(self.key_param, self.key, h, data, signature)
        return False


def parse_cert(raw: bytes) -> Cert:
    top = parse(raw).kids()
    tbs, sig_alg, sig = top[0], top[1], top[2]
    f = tbs.kids()
    if f[0].tag == 0xA0:                                 # [0] version
        f = f[1:]
    serial, _alg, issuer, validity, subject, spki = f[:6]
    nb, na = validity.kids()
    alg = spki.kids()[0].kids()
    c = Cert(raw=raw, tbs=tbs.raw, sig_alg=oid(sig_alg.kids()[0]), signature=bits(sig),
             serial=integer(serial), issuer_raw=issuer.raw, subject_raw=subject.raw,
             subject=_name(subject), issuer=_name(issuer), not_before=der_time(nb), not_after=der_time(na),
             key_alg=oid(alg[0]), key_param=oid(alg[1]) if len(alg) > 1 and alg[1].tag == 0x06 else "",
             key=bits(spki.kids()[1]))
    for ext_block in (x for x in f[6:] if x.tag == 0xA3):
        for ext in ext_block.kids()[0].kids():
            parts = ext.kids()
            eid, val = oid(parts[0]), parse(parts[-1].value)
            if eid == "2.5.29.14":
                c.ski = val.value
            elif eid == "2.5.29.37":
                c.eku = [oid(x) for x in val.kids()]
    return c


_store_cache: dict[str, list[Cert]] = {}


def windows_store(name: str) -> list[Cert]:
    """Certificates from Windows' own store (ROOT or CA). Empty elsewhere."""
    if name not in _store_cache:
        out = []
        try:
            import ssl
            for der, enc, _trust in ssl.enum_certificates(name):   # type: ignore[attr-defined]
                if enc == "x509_asn":
                    try:
                        out.append(parse_cert(der))
                    except (DerError, ValueError, IndexError):
                        continue
        except (AttributeError, OSError):
            pass
        _store_cache[name] = out
    return _store_cache[name]


# --- tokens -----------------------------------------------------------------------------------

@dataclass
class Token:
    der: bytes                     # the TimeStampToken (CMS ContentInfo)
    gen_time: datetime
    hash_alg: str
    imprint: bytes
    serial: int
    nonce: int | None
    policy: str
    econtent: bytes
    digest_alg: str
    signed_attrs: bytes | None     # DER with the SET tag, as signed
    sig_alg: str
    signature: bytes
    sid_issuer: bytes | None
    sid_serial: int | None
    sid_ski: bytes | None
    message_digest: bytes | None
    ess: tuple[str, bytes] | None  # (hash name, hash of the signing certificate)
    certs: list[Cert]
    content_type: str = ""

    def signer(self) -> Cert | None:
        for c in self.certs:
            if self.sid_ski is not None and c.ski == self.sid_ski:
                return c
            if self.sid_issuer is not None and c.issuer_raw == self.sid_issuer and c.serial == self.sid_serial:
                return c
        return None


def parse_response(data: bytes) -> Token:
    """A TimeStampResp from a TSA. Raises ValueError with the TSA's reason if refused."""
    resp = parse(data).kids()
    status = resp[0].kids()
    code = integer(status[0])
    if code not in (0, 1):
        why = ""
        if len(status) > 1 and status[1].tag == 0x30:
            why = " ".join(x.value.decode("utf-8", "replace") for x in status[1].kids())
        raise ValueError(f"the timestamp authority refused the request (status {code}{': ' + why if why else ''})")
    if len(resp) < 2:
        raise ValueError("the reply had no timestamp token")
    return parse_token(resp[1].raw)


def parse_token(der: bytes) -> Token:
    ci = parse(der).kids()
    if oid(ci[0]) != ID_SIGNED_DATA:
        raise ValueError("not a CMS SignedData token")
    sd = ci[1].kids()[0].kids()
    encap = sd[2].kids()
    content_type = oid(encap[0])
    econtent = encap[1].kids()[0].value
    certs, rest = [], sd[3:]
    for n in rest:
        if n.tag == 0xA0:
            certs = [parse_cert(c.raw) for c in n.kids() if c.tag == 0x30]
    signer_infos = rest[-1].kids()
    if len(signer_infos) != 1:
        raise ValueError("expected exactly one signer")
    si = signer_infos[0].kids()
    sid = si[1]
    sid_issuer = sid_serial = sid_ski = None
    if sid.tag == 0x30:
        sid_issuer, sid_serial = sid.kids()[0].raw, integer(sid.kids()[1])
    else:
        sid_ski = sid.value
    digest_alg = HASH_OIDS.get(oid(si[2].kids()[0]), "")
    idx, signed_attrs, md, ess = 3, None, None, None
    if si[3].tag == 0xA0:
        signed_attrs = b"\x31" + si[3].raw[1:]           # signed as a SET, stored as [0] IMPLICIT
        for attr in si[3].kids():
            a = attr.kids()
            aid, vals = oid(a[0]), a[1].kids()
            if aid == ATTR_DIGEST:
                md = vals[0].value
            elif aid in (ATTR_SIGNING_CERT, ATTR_SIGNING_CERT_V2):
                first = vals[0].kids()[0].kids()[0].kids()
                if aid == ATTR_SIGNING_CERT:
                    ess = ("sha1", first[0].value)
                elif first[0].tag == 0x30:               # hashAlgorithm present (default sha256)
                    ess = (HASH_OIDS.get(oid(first[0].kids()[0]), "sha256"), first[1].value)
                else:
                    ess = ("sha256", first[0].value)
        idx = 4
    sig_alg = oid(si[idx].kids()[0])
    signature = si[idx + 1].value
    tst = parse(econtent).kids()
    imprint = tst[2].kids()
    nonce = None
    for n in tst[5:]:
        if n.tag == 0x02:
            nonce = integer(n)
    return Token(der=der, gen_time=der_time(tst[4]), hash_alg=HASH_OIDS.get(oid(imprint[0].kids()[0]), "?"),
                 imprint=imprint[1].value, serial=integer(tst[3]), nonce=nonce, policy=oid(tst[1]),
                 econtent=econtent, digest_alg=digest_alg, signed_attrs=signed_attrs, sig_alg=sig_alg,
                 signature=signature, sid_issuer=sid_issuer, sid_serial=sid_serial, sid_ski=sid_ski,
                 message_digest=md, ess=ess, certs=certs, content_type=content_type)


@dataclass
class TokenCheck:
    ok: bool                        # imprint, signature and signing certificate all check out
    trust: str                      # "windows-root", "unknown-root" or "incomplete-chain"
    problems: list[str]
    gen_time: datetime | None = None
    tsa: str = ""
    root: str = ""

    @property
    def trust_words(self) -> str:
        return {"windows-root": f"its certificate chains to {self.root}, a root Windows trusts",
                "unknown-root": f"its root certificate ({self.root}) isn't in Windows' trusted store",
                "incomplete-chain": "its certificate chain couldn't be completed on this PC"}.get(self.trust, self.trust)


def _chain(signer: Cert, certs: list[Cert]) -> tuple[str, str, list[str]]:
    roots = windows_store("ROOT")
    pool = certs + windows_store("CA") + roots
    cur, problems = signer, []
    for _ in range(8):
        root_hit = next((r for r in roots if r.raw == cur.raw), None)
        if root_hit is not None:
            return "windows-root", cur.label, problems
        issuers = [c for c in pool if c.subject_raw == cur.issuer_raw and c.raw != cur.raw]
        if cur.self_signed:
            issuers = [cur]
        ok_issuer = None
        for cand in issuers:
            try:
                if cand.verifies(cur.sig_alg, cur.tbs, cur.signature):
                    ok_issuer = cand
                    break
            except ValueError:
                continue
        if ok_issuer is None:
            if issuers:
                problems.append(f"the signature on {cur.label}'s certificate doesn't check out")
            return "incomplete-chain", cur.issuer.get("CN", ""), problems
        if ok_issuer is cur or ok_issuer.raw == cur.raw:
            in_store = any(r.raw == cur.raw or r.key == cur.key for r in roots)
            return ("windows-root" if in_store else "unknown-root"), cur.label, problems
        cur = ok_issuer
    return "incomplete-chain", cur.label, problems


def check_token(t: Token, expected: bytes | None = None, nonce: int | None = None) -> TokenCheck:
    problems: list[str] = []
    if t.content_type != ID_TSTINFO:
        problems.append("the token doesn't hold timestamp info")
    if expected is not None and (t.hash_alg != "sha256" or not hmac.compare_digest(t.imprint, expected)):
        problems.append("the token is for a different hash than this ledger entry")
    if nonce is not None and t.nonce != nonce:
        problems.append("the reply's nonce doesn't match the request")
    signer = t.signer()
    tsa = signer.label if signer else ""
    if signer is None:
        problems.append("the token doesn't include its signing certificate")
        return TokenCheck(False, "incomplete-chain", problems, t.gen_time, tsa)
    try:
        if t.signed_attrs is not None:
            if not t.digest_alg or t.message_digest is None or \
                    not hmac.compare_digest(hashlib.new(t.digest_alg, t.econtent).digest(), t.message_digest):
                problems.append("the signed digest doesn't match the timestamp info")
            signed = t.signed_attrs
        else:
            signed = t.econtent
        if not signer.verifies(t.sig_alg, signed, t.signature, t.digest_alg):
            problems.append("the timestamp authority's signature doesn't check out")
    except (ValueError, DerError) as e:
        problems.append(f"the signature couldn't be checked: {e}")
    if t.ess is not None and not hmac.compare_digest(hashlib.new(t.ess[0], signer.raw).digest(), t.ess[1]):
        problems.append("the signed certificate reference doesn't match the signing certificate")
    if EKU_TIMESTAMPING not in signer.eku:
        problems.append("the signing certificate isn't for timestamping")
    if not signer.not_before <= t.gen_time <= signer.not_after:
        problems.append("the signing certificate wasn't valid at the time it gives")
    trust, root, chain_problems = _chain(signer, t.certs)
    problems += chain_problems
    return TokenCheck(not problems, trust, problems, t.gen_time, tsa, root)


# --- asking a TSA -----------------------------------------------------------------------------

def build_request(digest: bytes, nonce: int) -> bytes:
    alg = tlv(0x30, enc_oid(OID_OF_HASH["sha256"]) + b"\x05\x00")
    imprint = tlv(0x30, alg + tlv(0x04, digest))
    return tlv(0x30, enc_int(1) + imprint + enc_int(nonce) + b"\x01\x01\xff")   # certReq TRUE


def request(digest: bytes, url: str, timeout: float = 15.0) -> tuple[bytes, Token, TokenCheck]:
    """POST one request; return (reply, token, check). Raises if the reply doesn't check out."""
    nonce = secrets.randbits(63)
    req = urllib.request.Request(url, data=build_request(digest, nonce), method="POST",
                                 headers={"Content-Type": "application/timestamp-query",
                                          "User-Agent": "agent-audit-ledger"})
    with urllib.request.urlopen(req, timeout=timeout) as r:       # noqa: S310 - configured TSA URL
        reply = r.read(1_000_000)
    token = parse_response(reply)
    chk = check_token(token, digest, nonce)
    if not chk.ok:
        raise ValueError("; ".join(chk.problems))
    return reply, token, chk


# --- the timestamps kept next to the anchors ---------------------------------------------------

def ts_dir(anchors_path: Path) -> Path:
    return Path(anchors_path).resolve().parent / "timestamps"


def index_path(anchors_path: Path) -> Path:
    return ts_dir(anchors_path) / "timestamps.jsonl"


def read_index(anchors_path: Path) -> list[dict]:
    p = index_path(anchors_path)
    out = []
    if p.is_file():
        for line in p.read_text(encoding="utf-8").splitlines():
            try:
                if line.strip():
                    out.append(json.loads(line))
            except ValueError:
                out.append({"bad_line": line[:80]})
    return out


def last_timestamp(anchors_path: Path) -> dict | None:
    rows = [r for r in read_index(anchors_path) if "seq" in r]
    return rows[-1] if rows else None


def host(url: str) -> str:
    from urllib.parse import urlparse
    return urlparse(url).hostname or url


def timestamp_anchor(anchors_path: Path, anchor: dict, urls: list[str] | tuple[str, ...],
                     timeout: float = 15.0) -> dict:
    """Ask each TSA in turn to timestamp the anchored entry hash; keep the first good reply."""
    digest = bytes.fromhex(anchor["entry_hash"])
    errors = []
    for url in urls:
        try:
            reply, token, chk = request(digest, url, timeout)
        except Exception as e:                       # noqa: BLE001 - try the next authority
            errors.append(f"{host(url)}: {e}")
            continue
        d = ts_dir(anchors_path)
        d.mkdir(parents=True, exist_ok=True)
        name = f"seq-{int(anchor['seq']):08d}-{host(url)}.tsr"
        (d / name).write_bytes(reply)
        rec = dict(seq=int(anchor["seq"]), entry_hash=anchor["entry_hash"], tsa_url=url, tsa=chk.tsa,
                   gen_time=token.gen_time.isoformat().replace("+00:00", "Z"), serial=format(token.serial, "x"),
                   file=name, sha256=hashlib.sha256(reply).hexdigest(), trust=chk.trust)
        with index_path(anchors_path).open("a", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps(rec, sort_keys=True, separators=(",", ":")) + "\n")
        return rec
    raise RuntimeError("no timestamp authority answered: " + "; ".join(errors))


@dataclass
class TimestampCheck:
    ok: bool
    count: int
    failures: list[str]
    latest: dict | None
    latest_check: TokenCheck | None
    message: str


def verify_timestamps(conn, anchors_path: Path) -> TimestampCheck:
    """Every stored token must name the hash the ledger has at that seq, and be validly signed."""
    rows = read_index(anchors_path)
    failures, latest, latest_chk = [], None, None
    for r in rows:
        if "seq" not in r:
            failures.append(f"unreadable line in timestamps.jsonl: {r.get('bad_line', '')}")
            continue
        seq = r["seq"]
        f = ts_dir(anchors_path) / Path(str(r.get("file", ""))).name
        if not f.is_file():
            failures.append(f"seq {seq}: token file {f.name} is missing")
            continue
        row = conn.execute("SELECT entry_hash FROM entries WHERE seq = ?", (seq,)).fetchone()
        if row is None:
            failures.append(f"seq {seq}: timestamped, but the ledger has no such entry")
            continue
        try:
            chk = check_token(parse_response(f.read_bytes()), bytes.fromhex(row[0]))
        except (ValueError, DerError, IndexError) as e:
            failures.append(f"seq {seq}: the token can't be read: {e}")
            continue
        if not chk.ok:
            failures.append(f"seq {seq}: " + "; ".join(chk.problems))
            continue
        if latest is None or seq >= latest["seq"]:
            latest, latest_chk = r, chk
    n = len(rows)
    if failures:
        msg = f"{len(failures)} of {n} timestamp(s) don't check out"
    elif n == 0:
        msg = "no trusted timestamps yet"
    else:
        msg = (f"{n} timestamp(s) checked; latest covers seq {latest['seq']} at "
               f"{latest['gen_time']} from {latest_chk.tsa} ({latest_chk.trust_words})")
    return TimestampCheck(not failures, n, failures, latest, latest_chk, msg)
