"""Operations shared by the CLI and the desktop app (app_gui.py).

Every function opens and closes its own Ledger, so each one can run in a
background thread. None of them touch Tkinter. That keeps them testable.
"""

from __future__ import annotations

import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from .anchor import _git, last_anchor
from .config import ROOT, Config, load_config
from .store import Ledger
from .verify import verify_anchors, verify_chain

REPORTS_DIR = ROOT / "reports"


def _open(db: Path | str | None, cfg: Config | None) -> Ledger:
    return Ledger(db, cfg) if (db or cfg) else Ledger()


# --- status -----------------------------------------------------------------

@dataclass
class PushStatus:
    state: str            # "up-to-date" | "ahead" | "no-upstream" | "not-a-repo" | "error"
    ahead: int = 0
    upstream: str = ""
    message: str = ""


@dataclass
class Status:
    db_path: Path
    anchors_path: Path
    count: int
    head_seq: int
    head_hash: str
    chain_ok: bool
    first_broken_seq: int | None
    problems: list[str]
    missing_triggers: list[str]
    anchors_ok: bool
    anchors_message: str
    anchor_failures: list[str]
    last_anchor_seq: int | None
    last_anchor_at: str | None
    push: PushStatus = field(default_factory=lambda: PushStatus("error"))

    @property
    def ok(self) -> bool:
        return self.chain_ok and self.anchors_ok


def anchors_repo(anchors_path: Path) -> Path:
    return Path(anchors_path).resolve().parent


def push_status(repo: Path) -> PushStatus:
    """How far the anchors repo is ahead of its upstream, from local refs only
    (no network). Accurate right after a push; a push from another clone is
    not seen until the next fetch."""
    repo = Path(repo)
    if not repo.is_dir():
        return PushStatus("not-a-repo", message=f"{repo} does not exist")
    try:
        top = _git(repo, "rev-parse", "--show-toplevel")
        if top.returncode != 0:
            return PushStatus("not-a-repo", message=f"{repo} is not a git repository")
        up = _git(repo, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}")
        if up.returncode != 0:
            return PushStatus("no-upstream", message="no upstream branch set: run `git push -u origin main` once")
        upstream = up.stdout.strip()
        cnt = _git(repo, "rev-list", "--count", "@{u}..HEAD")
        if cnt.returncode != 0:
            return PushStatus("error", upstream=upstream, message=cnt.stderr.strip())
        ahead = int(cnt.stdout.strip() or 0)
    except (OSError, subprocess.SubprocessError, ValueError) as e:
        return PushStatus("error", message=str(e))
    if ahead:
        return PushStatus("ahead", ahead, upstream, f"{ahead} commit(s) not pushed to {upstream}")
    return PushStatus("up-to-date", 0, upstream, f"up to date with {upstream}")


def get_status(db: Path | str | None = None, cfg: Config | None = None,
               anchors_path: Path | None = None) -> Status:
    cfg = cfg or load_config()
    anchors_path = Path(anchors_path or cfg.anchors_path)
    with _open(db, cfg) as led:
        r = verify_chain(led.conn)
        a = verify_anchors(led.conn, anchors_path)
        db_path = led.db_path
    last = last_anchor(anchors_path)
    return Status(
        db_path=Path(db_path), anchors_path=anchors_path, count=r.count, head_seq=r.head_seq,
        head_hash=r.head_hash, chain_ok=r.ok, first_broken_seq=r.first_broken_seq,
        problems=[f"seq {p.seq}: {p.kind}: {p.detail}" for p in r.problems],
        missing_triggers=list(r.missing_triggers), anchors_ok=a.ok, anchors_message=a.message,
        anchor_failures=[str(f) for f in a.failures],
        last_anchor_seq=last.get("seq") if last else None,
        last_anchor_at=last.get("anchored_at") if last else None,
        push=push_status(anchors_repo(anchors_path)))


# --- pushing anchors ---------------------------------------------------------

@dataclass
class PushResult:
    ok: bool
    output: str
    status: PushStatus


def push_anchors(anchors_path: Path | None = None, timeout: float = 90.0) -> PushResult:
    """`git -C <anchors repo> push`. Never pushes this project's own repo."""
    anchors_path = Path(anchors_path or load_config().anchors_path)
    repo = anchors_repo(anchors_path)
    top = _git(repo, "rev-parse", "--show-toplevel") if repo.is_dir() else None
    if top is None or top.returncode != 0:
        raise RuntimeError(f"{repo} is not a git repository")
    if Path(top.stdout.strip()).resolve() == ROOT.resolve():
        raise RuntimeError(f"refusing to push {ROOT}: anchors belong in their own private repo")
    try:
        p = _git(repo, "push", timeout=timeout)
    except subprocess.TimeoutExpired:
        return PushResult(False, f"git push timed out after {timeout:.0f} s", push_status(repo))
    out = "\n".join(s for s in (p.stdout.strip(), p.stderr.strip()) if s) or "(no output)"
    return PushResult(p.returncode == 0, f"$ git -C {repo} push\n{out}", push_status(repo))


# --- sessions ----------------------------------------------------------------

@dataclass
class SessionRow:
    session_id: str
    agent: str
    entries: int
    first_ts: str
    last_ts: str
    signoff: str = ""          # last sign-off conclusion label, "" if none


def list_sessions(db: Path | str | None = None, cfg: Config | None = None) -> list[SessionRow]:
    from .audit import CONCLUSIONS
    import json
    with _open(db, cfg) as led:
        rows = led.sessions()
        last_signoff: dict[str, str] = {}
        for sid, payload in led.conn.execute(
                "SELECT session_id, payload_json FROM entries WHERE event_type = 'signoff' ORDER BY seq"):
            try:
                c = json.loads(payload).get("conclusion", "")
            except ValueError:
                c = ""
            last_signoff[sid] = CONCLUSIONS.get(c, c)
    return [SessionRow(sid, agent, n, first, last, last_signoff.get(sid, ""))
            for sid, agent, n, first, last in rows]


def report_path_for(session_id: str, out_dir: Path | None = None) -> Path:
    from .report import safe_name
    return Path(out_dir or REPORTS_DIR) / f"{safe_name(session_id)}.md"


# --- reports -----------------------------------------------------------------

@dataclass
class ReportResult:
    path: Path
    sessions: int
    chain_ok: bool
    anchors_ok: bool
    exceptions: int


def write_report(led: Ledger, ids: list[str], scope: str, title: str, path: Path,
                 controls: dict, anchors_path: Path, cfg: Config, narrative: bool = False) -> ReportResult:
    """Audit `ids`, build the Markdown report and write it to `path`."""
    from .audit import audit_sessions
    from .report import build_report, generate_narrative, narrative_facts
    chain, audits = audit_sessions(led, ids, controls)
    anchor_check = verify_anchors(led.conn, anchors_path)
    text = model = None
    if narrative:
        try:
            text, model = generate_narrative(narrative_facts(audits, chain, controls), cfg)
        except Exception as e:   # the report must not depend on the LLM
            text, model = f"(Narrative unavailable: {e})", "none"
    md = build_report(audits, chain, anchor_check, anchors_path, controls, scope, title, text, model or "")
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(md, encoding="utf-8", newline="\n")
    return ReportResult(path, len(audits), chain.ok, anchor_check.ok, sum(a.exception_count for a in audits))


def make_session_report(session: str, db: Path | str | None = None, cfg: Config | None = None,
                        narrative: bool = False, out_dir: Path | None = None,
                        controls_path: Path | None = None) -> ReportResult:
    from .audit import resolve_session
    from .controls import load_controls
    cfg = cfg or load_config()
    controls = load_controls(controls_path)
    with _open(db, cfg) as led:
        sid = resolve_session(led, session)
        return write_report(led, [sid], f"session:{sid}", f"Agent audit report: session {sid}",
                            report_path_for(sid, out_dir), controls, cfg.anchors_path, cfg, narrative)


# --- sign-off ----------------------------------------------------------------

@dataclass
class SignoffResult:
    seq: int
    entry_hash: str
    conclusion_label: str
    reviewer: str
    report_path: Path
    report_sha256: str
    warning: str | None


def sign_off(session: str, reviewer: str, conclusion: str, notes: str = "",
             report_path: Path | None = None, db: Path | str | None = None, cfg: Config | None = None,
             force: bool = False, controls_path: Path | None = None) -> SignoffResult:
    """Append a reviewer sign-off for `session`, bound to its report file.
    Raises ValueError or FileNotFoundError with a readable message if refused."""
    from .audit import audit_sessions, record_signoff, resolve_session
    from .controls import load_controls
    if not reviewer.strip():
        raise ValueError("reviewer name is required")
    controls = load_controls(controls_path)
    with _open(db, cfg) as led:
        sid = resolve_session(led, session)
        _chain, (audit,) = audit_sessions(led, [sid], controls)
        path = Path(report_path) if report_path else report_path_for(sid)
        entry, payload, warning = record_signoff(led, audit, reviewer.strip(), conclusion, notes or "",
                                                 path, force=force)
    return SignoffResult(entry.seq, entry.entry_hash, payload["conclusion_label"], payload["reviewer"],
                         path, payload["report_sha256"], warning)
