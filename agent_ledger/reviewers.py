"""Separate reviewers: each person who signs off has their own Ed25519 key.

- The key is made with signing.create_key, so it is encrypted for that person's Windows account
  (DPAPI). Default path ~/.agent-ledger/reviewer-key.json, override AGENT_LEDGER_REVIEWER_KEY.
- reviewers.jsonl in the anchors repo lists each reviewer: name, public key and an opaque
  account id (identity.account_id). Checks trust that list, like signing-keys.jsonl.
- A sign-off entry names reviewer_id in its payload and is signed by that key over its
  entry_hash, in the review_signatures table, in the same transaction (store.Ledger.append).
- With [review] independent = true, a reviewer can't sign off a session whose
  operator_account (recorded at session start) is their own account.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import NamedTuple

from .signing import Signer, key_id, read_key_info, verify


def reviewers_path(anchors_path: Path) -> Path:
    return Path(anchors_path).resolve().parent / "reviewers.jsonl"


def registered_reviewers(anchors_path: Path) -> dict[str, dict]:
    """reviewer_id -> {name, public_key (bytes), account, added_at}. The first line for an id wins."""
    out: dict[str, dict] = {}
    p = reviewers_path(anchors_path)
    if p.is_file():
        for line in p.read_text(encoding="utf-8").splitlines():
            try:
                d = json.loads(line)
                pub = bytes.fromhex(d["public_key"])
                rid = key_id(pub)
                if len(pub) != 32 or d.get("reviewer_id", rid) != rid or rid in out:
                    continue
                out[rid] = dict(name=str(d.get("name", "")).strip(), public_key=pub,
                                account=str(d.get("account", "")), added_at=str(d.get("added_at", "")))
            except (ValueError, KeyError, TypeError, AttributeError):
                continue
    return out


def register_reviewer(anchors_path: Path, signer: Signer, name: str, account: str, at: str) -> bool:
    """Add a reviewer line, once per key. Returns False if the key was already listed."""
    if signer.key_id in registered_reviewers(anchors_path):
        return False
    p = reviewers_path(anchors_path)
    p.parent.mkdir(parents=True, exist_ok=True)
    rec = dict(reviewer_id=signer.key_id, name=name, public_key=signer.public.hex(), algorithm="ed25519",
               account=account, added_at=at)
    with p.open("a", encoding="utf-8", newline="\n") as fh:
        fh.write(json.dumps(rec, sort_keys=True, separators=(",", ":"), ensure_ascii=False) + "\n")
    return True


def my_reviewer(key_path: Path | None, anchors_path: Path) -> dict | None:
    """This account's reviewer, from its key file (public parts only) and the registry."""
    info = read_key_info(Path(key_path)) if key_path else None
    if not info:
        return None
    reg = registered_reviewers(anchors_path).get(info["key_id"])
    return dict(reviewer_id=info["key_id"], name=reg["name"] if reg else "", registered=bool(reg),
                account=reg["account"] if reg else "", created_at=info["created_at"])


# --- checking sign-offs ---------------------------------------------------------------------------

class ReviewCheck(NamedTuple):
    ok: bool
    signed: int                     # sign-offs with a valid reviewer signature
    unsigned: int                   # sign-offs from before reviewer keys (or without one)
    failures: tuple = ()
    by_seq: dict = {}               # signoff seq -> dict(state=signed|unsigned|failed, text, independent)
    message: str = ""


def operators(conn: sqlite3.Connection) -> dict[str, str]:
    """session_id -> operator_account from its first session-start entry ("" if not recorded)."""
    out: dict[str, str] = {}
    for sid, p in conn.execute("SELECT session_id, payload_json FROM entries "
                               "WHERE event_type IN ('SessionStart', 'session_start') ORDER BY seq"):
        if sid in out:
            continue
        try:
            out[sid] = str(json.loads(p).get("operator_account") or "")
        except (ValueError, AttributeError):
            out[sid] = ""
    return out


def _independence(reviewer: dict, operator: str) -> str:
    if not operator or not reviewer.get("account"):
        return "unknown"
    return "no" if operator == reviewer["account"] else "yes"


def verify_reviews(conn: sqlite3.Connection, reviewers: dict[str, dict], independent: bool = False) -> ReviewCheck:
    """Every sign-off that names a reviewer key must be signed by it, and that key must be in
    reviewers.jsonl. With `independent`, a signed sign-off by the account that ran the session fails."""
    has_table = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='review_signatures'"
                             ).fetchone() is not None
    sigs = {}
    if has_table:
        sigs = {seq: (rid, sig) for seq, rid, sig in
                conn.execute("SELECT seq, reviewer_id, sig FROM review_signatures")}
    ops = operators(conn)
    failures, by_seq, signed, unsigned = [], {}, 0, 0
    seen = set()
    for seq, sid, eh, p in conn.execute("SELECT seq, session_id, entry_hash, payload_json FROM entries "
                                        "WHERE event_type = 'signoff' ORDER BY seq"):
        seen.add(seq)
        try:
            payload = json.loads(p)
        except ValueError:
            payload = {}
        named = payload.get("reviewer_id") if isinstance(payload, dict) else None
        row = sigs.get(seq)
        if row is None:
            if named:
                failures.append(f"seq {seq}: names reviewer key {named} but isn't signed by it")
                by_seq[seq] = dict(state="failed", text="Names a reviewer key but isn't signed by it")
            else:
                unsigned += 1
                by_seq[seq] = dict(state="unsigned", text="Not signed with a reviewer key")
            continue
        rid, sig = row
        reviewer = reviewers.get(rid)
        problem = ""
        if named != rid:
            problem = f"is signed by reviewer key {rid}, but names {named or 'none'}"
        elif reviewer is None:
            problem = f"is signed by reviewer key {rid}, which isn't in reviewers.jsonl"
        else:
            try:
                good = verify(reviewer["public_key"], bytes.fromhex(eh), bytes.fromhex(sig))
            except ValueError:
                good = False
            if not good:
                problem = "has a reviewer signature that doesn't match the entry"
            elif reviewer["name"] and str(payload.get("reviewer", "")).strip().lower() != reviewer["name"].lower():
                problem = f"names {payload.get('reviewer')!r}, but key {rid} belongs to {reviewer['name']!r}"
        if problem:
            failures.append(f"seq {seq}: the sign-off {problem}")
            by_seq[seq] = dict(state="failed", text=problem[0].upper() + problem[1:])
            continue
        ind = _independence(reviewer, ops.get(sid, ""))
        if independent and ind == "no":
            failures.append(f"seq {seq}: {reviewer['name']} signed off a session their own account ran")
            by_seq[seq] = dict(state="failed", text="The reviewer's own account ran this session", independent=ind)
            continue
        signed += 1
        by_seq[seq] = dict(state="signed", text=f"Signed with {reviewer['name']}'s reviewer key {rid}",
                           independent=ind)
    for seq in sorted(set(sigs) - seen):
        failures.append(f"seq {seq}: a reviewer signature on an entry that isn't a sign-off")
    ok = not failures
    if not seen:
        msg = "no sign-offs yet"
    elif ok:
        msg = f"{signed} signed by a reviewer key" + (f", {unsigned} from before reviewer keys" if unsigned else "")
    else:
        msg = f"{len(failures)} problem(s) with reviewer sign-offs"
    return ReviewCheck(ok, signed, unsigned, tuple(failures), by_seq, msg)
