"""Pick sessions, run the controls on each, and record reviewer sign-offs."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from .controls import REVIEW_EVENTS, ControlResult, EXCEPTION, Session, build_session, evaluate
from .store import Ledger
from .verify import VerifyResult, verify_chain

CONCLUSIONS = {
    "approved": "Approved",
    "approved-with-exceptions": "Approved with exceptions",
    "rejected": "Rejected",
}


@dataclass
class SessionAudit:
    session: Session
    results: list[ControlResult]

    @property
    def exception_count(self) -> int:
        return sum(len(r.exceptions) for r in self.results)

    @property
    def last_activity_seq(self) -> int:
        return max((e.seq for e in self.session.activity), default=0)


def resolve_session(led: Ledger, ident: str) -> str:
    """Exact session id, or a unique prefix of one."""
    ids = [r[0] for r in led.sessions()]
    if ident in ids:
        return ident
    matches = [i for i in ids if i.startswith(ident)]
    if len(matches) == 1:
        return matches[0]
    if not matches:
        raise LookupError(f"no session matches {ident!r}")
    raise LookupError(f"{ident!r} matches {len(matches)} sessions: " + ", ".join(m[:12] for m in matches[:5]))


def parse_since(text: str) -> str:
    """'2026-12-18' or a full ISO timestamp -> UTC ISO string comparable with ts."""
    try:
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
            return f"{text}T00:00:00.000000Z"
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    except ValueError as e:
        raise ValueError(f"--since must be a date like 2026-12-18 or an ISO timestamp: {text!r}") from e


def sessions_since(led: Ledger, since_ts: str) -> list[str]:
    """Sessions with any agent activity at or after since_ts (whole sessions are included)."""
    return [sid for sid, _agent, _n, _first, last in led.sessions()
            if last >= since_ts and any(e.event_type not in REVIEW_EVENTS for e in led.entries(sid))]


def audit_sessions(led: Ledger, session_ids: list[str], controls_cfg: dict,
                   chain: VerifyResult | None = None) -> tuple[VerifyResult, list[SessionAudit]]:
    chain = chain or verify_chain(led.conn)
    audits = []
    for sid in session_ids:
        s = build_session(sid, list(led.entries(sid)))
        audits.append(SessionAudit(s, evaluate(s, controls_cfg, chain)))
    return chain, audits


def signoffs(s: Session) -> list[dict]:
    out = []
    for e in s.entries:
        if e.event_type == "signoff":
            d = dict(s.payloads[e.seq])
            d["_seq"], d["_ts"], d["_entry_hash"] = e.seq, e.ts, e.entry_hash
            out.append(d)
    return out


REPORT_MARKER = re.compile(r"<!-- agent-ledger-report v1 (?P<fields>[^>]*) -->")


def read_report_marker(text: str) -> dict:
    m = REPORT_MARKER.search(text)
    if not m:
        return {}
    return dict(kv.split("=", 1) for kv in m.group("fields").split() if "=" in kv)


def record_signoff(led: Ledger, audit: SessionAudit, reviewer: str, conclusion: str, notes: str,
                   report_path: Path, force: bool = False, cosigner=None):
    """Append a `signoff` entry bound to the exact report the reviewer read. With `cosigner`
    (the reviewer's Signer) it names their key and they sign the entry itself."""
    from .canonical import sha256_hex, utc_now

    if conclusion not in CONCLUSIONS:
        raise ValueError(f"conclusion must be one of: {', '.join(CONCLUSIONS)}")
    report_path = Path(report_path)
    if not report_path.is_file():
        raise FileNotFoundError(f"report not found: {report_path} (run `report --session` first)")
    data = report_path.read_bytes()
    marker = read_report_marker(data.decode("utf-8", "replace"))
    sid = audit.session.session_id
    if marker.get("scope") != f"session:{sid}":
        raise ValueError(f"{report_path} is not a report for session {sid}")
    covered = int(marker.get("covers_last_seq", "0"))
    if covered != audit.last_activity_seq and not force:
        raise ValueError(f"report is stale: it covers activity up to seq {covered}, but the session now "
                         f"has activity up to seq {audit.last_activity_seq}. Regenerate the report "
                         "(or pass --force).")
    head_seq, head_hash = led.head()
    payload = {
        "reviewer": reviewer,
        "conclusion": conclusion,
        "conclusion_label": CONCLUSIONS[conclusion],
        "notes": notes,
        "signed_at": utc_now(),
        "report_file": report_path.name,
        "report_sha256": sha256_hex(data),
        "report_covers_last_seq": covered,
        "report_head_seq": int(marker.get("head_seq", "0")),
        "report_head_hash": marker.get("head_hash", ""),
        "ledger_head_seq_at_signoff": head_seq,
        "ledger_head_hash_at_signoff": head_hash,
        "control_results": {r.id: r.result for r in audit.results},
        "exception_count": audit.exception_count,
    }
    if cosigner is not None:
        payload["reviewer_id"] = cosigner.key_id
    entry = led.append(sid, "agent-ledger", "signoff", f"reviewer:{reviewer}", payload, cosigner=cosigner)
    warning = ""
    if conclusion == "approved" and audit.exception_count:
        warning = (f"note: the report lists {audit.exception_count} exception(s); "
                   "'approved-with-exceptions' may describe this better")
    return entry, payload, warning


def any_exception(audits: list[SessionAudit]) -> bool:
    return any(r.result == EXCEPTION for a in audits for r in a.results)
