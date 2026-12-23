"""Operations shared by the CLI and the desktop app (app_gui.py).

Every function opens and closes its own Ledger, so each one can run in a
background thread. None of them touch Tkinter. That keeps them testable.
"""

from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .anchor import _git, last_anchor
from .config import ROOT, Config, load_config
from .store import Ledger
from .reviewers import my_reviewer, registered_reviewers, verify_reviews
from .signing import read_key_info, retired_keys, trusted_keys, verify_signatures
from .timestamp import verify_timestamps
from .verify import verify_anchors, verify_chain

REPORTS_DIR = ROOT / "reports"


def _open(db: Path | str | None, cfg: Config | None) -> Ledger:
    return Ledger(db, cfg) if (db or cfg) else Ledger()


# --- status -----------------------------------------------------------------

@dataclass
class PushStatus:
    state: str            # "up-to-date" | "ahead" | "behind" | "diverged" | "no-upstream" | "not-a-repo" | "error"
    ahead: int = 0
    upstream: str = ""
    message: str = ""
    behind: int = 0               # commits on the upstream this clone doesn't have (known after a fetch)
    remote_checked: bool = False  # True only right after a successful fetch
    oldest_unpushed: str | None = None   # commit time of the oldest commit not on the upstream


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
    unanchored_since: str | None = None   # ts of the oldest entry no anchor covers yet
    timestamps_ok: bool = True
    timestamps_message: str = ""
    timestamp_failures: list = field(default_factory=list)
    timestamp_count: int = 0
    last_timestamp: dict | None = None    # its index line, plus "trust_words"
    timestamps_enabled: bool = True
    signatures_ok: bool = True
    signatures_on: bool = False           # some entry has been signed
    signatures_message: str = ""
    signature_failures: list = field(default_factory=list)
    first_signed_seq: int | None = None
    signed_count: int = 0
    signing_key: dict | None = None       # this PC's key file (public parts), if there is one
    signing_key_trusted: bool = False     # its public key is in the anchors repo
    signing_enabled: bool = True
    signature_keys: list = field(default_factory=list)    # key ids that have signed entries
    retired_keys: dict = field(default_factory=dict)      # key id -> last seq it may sign
    reviews_ok: bool = True
    reviews_message: str = ""
    review_failures: list = field(default_factory=list)
    reviews_signed: int = 0
    reviews_unsigned: int = 0
    reviewers: int = 0                    # reviewers listed in the anchors repo
    me_reviewer: dict | None = None       # this account's reviewer (public parts), if any
    review_independent: bool = False

    @property
    def ok(self) -> bool:
        return self.chain_ok and self.anchors_ok and self.timestamps_ok and self.signatures_ok and self.reviews_ok


def sig_cache_path(db_path: Path) -> Path:
    """Where the app remembers how far signatures were checked (ignored like ledger.db*)."""
    return Path(db_path).with_name(Path(db_path).name + ".sigcheck")


def enable_signing(cfg: Config | None = None) -> dict:
    """Create this PC's signing key (or reuse it) and trust its public key in the anchors repo.
    Entries written from now on are signed. Back up now commits signing-keys.jsonl."""
    from .canonical import utc_now
    from .signing import add_trusted_key, create_key, keys_path, load_signer
    cfg = cfg or load_config()
    if not cfg.signing_enabled:
        raise RuntimeError("signing is turned off in config.toml ([signing] enabled = false)")
    if cfg.signing_key_path is None:
        raise RuntimeError("no signing key path is set")
    refuse_public_anchors(cfg.anchors_path)
    now = utc_now()
    key = Path(cfg.signing_key_path)
    created = not key.exists()
    signer = create_key(key, now) if created else load_signer(key)
    add_trusted_key(cfg.anchors_path, signer, now)
    return dict(key_id=signer.key_id, created=created, key_file=str(key), keys_file=str(keys_path(cfg.anchors_path)))


def add_reviewer(name: str, cfg: Config | None = None) -> dict:
    """Make this Windows account a reviewer: create its reviewer key (or reuse it) and list it,
    with `name`, in reviewers.jsonl in the anchors repo. Back up now commits and pushes it."""
    from .canonical import utc_now
    from .identity import account_id
    from .reviewers import register_reviewer, registered_reviewers, reviewers_path
    from .signing import create_key, load_signer
    cfg = cfg or load_config()
    name = " ".join((name or "").split())
    if not name:
        raise ValueError("a reviewer name is required")
    if len(name) > 80:
        raise ValueError("keep the reviewer name under 80 characters")
    if cfg.reviewer_key_path is None:
        raise RuntimeError("no reviewer key path is set")
    refuse_public_anchors(cfg.anchors_path)
    key = Path(cfg.reviewer_key_path)
    created = not key.exists()
    signer = create_key(key, utc_now()) if created else load_signer(key)
    existing = registered_reviewers(cfg.anchors_path).get(signer.key_id)
    if existing is None:
        clash = [r for r in registered_reviewers(cfg.anchors_path).values() if r["name"].lower() == name.lower()]
        if clash:
            raise ValueError(f"there's already a reviewer called {clash[0]['name']}; pick a name that tells you apart")
        register_reviewer(cfg.anchors_path, signer, name, account_id(), utc_now())
    return dict(reviewer_id=signer.key_id, name=existing["name"] if existing else name, created=created,
                already=existing is not None, key_file=str(key), reviewers_file=str(reviewers_path(cfg.anchors_path)))


def review_check(db: Path | str | None = None, cfg: Config | None = None):
    """verify_reviews for the whole ledger, with the trusted reviewer list from the anchors repo."""
    from .reviewers import registered_reviewers, verify_reviews
    cfg = cfg or load_config()
    with _open(db, cfg) as led:
        return verify_reviews(led.conn, registered_reviewers(cfg.anchors_path), cfg.review_independent)


def rotate_signing_key(cfg: Config | None = None) -> dict:
    """Replace this PC's signing key. The old key is retired after the newest entry: its signatures
    up to there stay valid, and anything it signs later is flagged. The old secret is overwritten.

    Runs while holding the ledger's write lock, so no entry can be written (and signed with the old
    key) between choosing the last seq and swapping the key file. Programs that already loaded the
    old key notice the file changed and reload it (see Ledger.signer)."""
    import os
    from .canonical import utc_now
    from .signing import create_key, keys_path, load_signer, record_rotation
    cfg = cfg or load_config()
    if not cfg.signing_enabled:
        raise RuntimeError("signing is turned off in config.toml ([signing] enabled = false)")
    key = Path(cfg.signing_key_path) if cfg.signing_key_path else None
    if key is None or not key.is_file():
        raise RuntimeError("there's no signing key to replace yet; turn on signing first")
    refuse_public_anchors(cfg.anchors_path)
    old = load_signer(key)                       # refuses a damaged key file
    tmp = key.with_name(key.name + ".new")
    with Ledger(cfg=cfg, signer=None) as led:
        led.conn.execute("BEGIN IMMEDIATE")      # hooks wait (busy timeout) until the key is swapped
        try:
            last = led.conn.execute("SELECT COALESCE(MAX(seq), 0) FROM entries").fetchone()[0]
            now = utc_now()
            tmp.unlink(missing_ok=True)          # left over from an interrupted rotation
            new = create_key(tmp, now)
            record_rotation(cfg.anchors_path, old.key_id, last, new, now)
            os.replace(tmp, key)
        finally:
            led.conn.execute("ROLLBACK")         # nothing was written to the ledger
            tmp.unlink(missing_ok=True)
    return dict(key_id=new.key_id, old_key_id=old.key_id, last_seq=last, key_file=str(key),
                keys_file=str(keys_path(cfg.anchors_path)))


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
        cnt = _git(repo, "rev-list", "--left-right", "--count", "HEAD...@{u}")
        if cnt.returncode != 0:
            return PushStatus("error", upstream=upstream, message=cnt.stderr.strip())
        ahead, behind = (int(x) for x in cnt.stdout.split())
    except (OSError, subprocess.SubprocessError, ValueError) as e:
        return PushStatus("error", message=str(e))
    if ahead and behind:
        return PushStatus("diverged", ahead, upstream,
                          f"{ahead} commit(s) here and {behind} on {upstream} that the other side doesn't have", behind)
    if behind:
        return PushStatus("behind", 0, upstream, f"{upstream} has {behind} commit(s) this PC doesn't have", behind)
    if ahead:
        oldest = None
        try:
            log = _git(repo, "log", "--reverse", "--format=%cI", "@{u}..HEAD")
            oldest = (log.stdout.split() or [None])[0] if log.returncode == 0 else None
        except (OSError, subprocess.SubprocessError):
            pass
        return PushStatus("ahead", ahead, upstream, f"{ahead} commit(s) not pushed to {upstream}",
                          oldest_unpushed=oldest)
    return PushStatus("up-to-date", 0, upstream, f"up to date with {upstream}")


def fetch_anchors(anchors_path: Path | None = None, timeout: float = 20.0) -> tuple[bool, str]:
    """`git fetch` in the anchors repo, so push_status compares against what GitHub has now
    instead of what this PC last saw. Never raises; returns (ok, message)."""
    repo = anchors_repo(Path(anchors_path or load_config().anchors_path))
    if not repo.is_dir():
        return False, f"{repo} does not exist"
    try:
        if _git(repo, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}").returncode != 0:
            return False, "no upstream branch set"
        p = _git(repo, "fetch", "--quiet", timeout=timeout)
    except subprocess.TimeoutExpired:
        return False, f"git fetch timed out after {timeout:.0f} s"
    except (OSError, subprocess.SubprocessError) as e:
        return False, str(e)
    if p.returncode != 0:
        return False, (p.stderr.strip() or p.stdout.strip() or "git fetch failed").splitlines()[-1]
    return True, "fetched"


def get_status(db: Path | str | None = None, cfg: Config | None = None,
               anchors_path: Path | None = None) -> Status:
    cfg = cfg or load_config()
    anchors_path = Path(anchors_path or cfg.anchors_path)
    last = last_anchor(anchors_path)
    key_info = read_key_info(cfg.signing_key_path) if cfg.signing_key_path else None
    with _open(db, cfg) as led:
        r = verify_chain(led.conn)
        a = verify_anchors(led.conn, anchors_path)
        t = verify_timestamps(led.conn, anchors_path)
        keys, retired = trusted_keys(anchors_path), retired_keys(anchors_path)
        sg = verify_signatures(led.conn, keys, cache_path=sig_cache_path(led.db_path), retired=retired)
        people = registered_reviewers(anchors_path)
        rv = verify_reviews(led.conn, people, cfg.review_independent)
        db_path = led.db_path
        first_open = int(last.get("seq") or 0) + 1 if last else 1
        row = led.conn.execute("SELECT ts FROM entries WHERE seq >= ? ORDER BY seq LIMIT 1",
                               (first_open,)).fetchone()
    return Status(
        db_path=Path(db_path), anchors_path=anchors_path, count=r.count, head_seq=r.head_seq,
        head_hash=r.head_hash, chain_ok=r.ok, first_broken_seq=r.first_broken_seq,
        problems=[f"seq {p.seq}: {p.kind}: {p.detail}" for p in r.problems],
        missing_triggers=list(r.missing_triggers), anchors_ok=a.ok, anchors_message=a.message,
        anchor_failures=[str(f) for f in a.failures],
        last_anchor_seq=last.get("seq") if last else None,
        last_anchor_at=last.get("anchored_at") if last else None,
        push=push_status(anchors_repo(anchors_path)),
        unanchored_since=row[0] if row else None,
        timestamps_ok=t.ok, timestamps_message=t.message, timestamp_failures=list(t.failures),
        timestamp_count=t.count, timestamps_enabled=cfg.timestamp_enabled,
        last_timestamp=dict(t.latest, trust_words=t.latest_check.trust_words) if t.latest else None,
        signatures_ok=sg.ok, signatures_on=sg.enabled, signatures_message=sg.message,
        signature_failures=list(sg.failures), first_signed_seq=sg.first_signed, signed_count=sg.signed,
        signing_key=key_info, signing_key_trusted=bool(key_info and key_info["key_id"] in keys
                                                       and key_info["key_id"] not in retired),
        signature_keys=list(sg.keys), retired_keys=retired,
        reviews_ok=rv.ok, reviews_message=rv.message, review_failures=list(rv.failures),
        reviews_signed=rv.signed, reviews_unsigned=rv.unsigned, reviewers=len(people),
        me_reviewer=my_reviewer(cfg.reviewer_key_path, anchors_path), review_independent=cfg.review_independent,
        signing_enabled=cfg.signing_enabled)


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
    ts_check = verify_timestamps(led.conn, anchors_path)
    sig_check = verify_signatures(led.conn, trusted_keys(anchors_path), retired=retired_keys(anchors_path))
    review = verify_reviews(led.conn, registered_reviewers(anchors_path), cfg.review_independent)
    text = model = None
    if narrative:
        try:
            text, model = generate_narrative(narrative_facts(audits, chain, controls), cfg)
        except Exception as e:   # the report must not depend on the LLM
            text, model = f"(Narrative unavailable: {e})", "none"
    md = build_report(audits, chain, anchor_check, anchors_path, controls, scope, title, text, model or "",
                      timestamp_check=ts_check, signature_check=sig_check, review_check=review)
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
    from .reviewers import operators, registered_reviewers
    from .signing import load_signer
    cfg = cfg or load_config()
    reviewer = (reviewer or "").strip()
    cosigner, me = None, None
    key = Path(cfg.reviewer_key_path) if cfg.reviewer_key_path else None
    if key is not None and key.is_file():
        cosigner = load_signer(key)              # only this Windows account can decrypt it
        me = registered_reviewers(cfg.anchors_path).get(cosigner.key_id)
        if me is None:
            raise ValueError("your reviewer key isn't in reviewers.jsonl in the anchors repo. "
                             "Add yourself as a reviewer again (Settings > Reviewers).")
        if reviewer and reviewer.lower() != me["name"].lower():
            raise ValueError(f"this Windows account's reviewer key belongs to {me['name']}. "
                             "Sign off from the reviewer's own account.")
        reviewer = me["name"]
    elif cfg.review_independent:
        raise ValueError("independent review is on ([review] independent = true), so a sign-off needs a "
                         "reviewer key. Add yourself as a reviewer first (Settings > Reviewers).")
    if not reviewer:
        raise ValueError("reviewer name is required")
    controls = load_controls(controls_path)
    with _open(db, cfg) as led:
        sid = resolve_session(led, session)
        if cfg.review_independent and me and me["account"] and operators(led.conn).get(sid) == me["account"]:
            raise ValueError("your Windows account ran this session, so someone else has to sign it off "
                             "([review] independent = true).")
        _chain, (audit,) = audit_sessions(led, [sid], controls)
        path = Path(report_path) if report_path else report_path_for(sid)
        entry, payload, warning = record_signoff(led, audit, reviewer, conclusion, notes or "",
                                                 path, force=force, cosigner=cosigner)
    return SignoffResult(entry.seq, entry.entry_hash, payload["conclusion_label"], payload["reviewer"],
                         path, payload["report_sha256"], warning)


# --- used by the desktop app ---------------------------------------------------------

def audit_all(db: Path | str | None = None, cfg: Config | None = None, controls_path: Path | None = None):
    """(chain result, [SessionAudit]) for every session, oldest first."""
    from .audit import audit_sessions
    from .controls import load_controls
    controls = load_controls(controls_path)
    with _open(db, cfg) as led:
        ids = [r[0] for r in led.sessions()]
        chain, audits = audit_sessions(led, ids, controls)
    return chain, audits, controls


def audit_one(session: str, db: Path | str | None = None, cfg: Config | None = None,
              controls_path: Path | None = None):
    from .audit import audit_sessions, resolve_session
    from .controls import load_controls
    controls = load_controls(controls_path)
    with _open(db, cfg) as led:
        sid = resolve_session(led, session)
        _chain, (audit,) = audit_sessions(led, [sid], controls)
    return audit, controls


def report_state(audit, out_dir: Path | None = None) -> dict:
    """Whether the session's report exists and still covers all its activity."""
    from .audit import read_report_marker
    path = report_path_for(audit.session.session_id, out_dir)
    if not path.is_file():
        return dict(state="missing", path=str(path), name=path.name, made_at=None)
    marker = read_report_marker(path.read_text(encoding="utf-8", errors="replace")[:2000])
    covered = int(marker.get("covers_last_seq", "-1") or -1)
    from datetime import datetime, timezone
    made = datetime.fromtimestamp(path.stat().st_mtime, timezone.utc).isoformat()
    state = "current" if covered == audit.last_activity_seq else "stale"
    return dict(state=state, path=str(path), name=path.name, made_at=made)


def list_reports(out_dir: Path | None = None) -> list[dict]:
    """Report files in reports/, newest first, with the session each one covers."""
    from datetime import datetime, timezone
    from .audit import read_report_marker
    out_dir = Path(out_dir or REPORTS_DIR)
    rows = []
    for p in out_dir.glob("*.md") if out_dir.is_dir() else []:
        try:
            head = p.read_text(encoding="utf-8", errors="replace")[:2000]
        except OSError:
            continue
        scope = read_report_marker(head).get("scope", "")
        rows.append(dict(name=p.name, path=str(p), size=p.stat().st_size,
                         session=scope.split(":", 1)[1] if scope.startswith("session:") else "",
                         scope=scope, made_at=datetime.fromtimestamp(p.stat().st_mtime, timezone.utc).isoformat()))
    return sorted(rows, key=lambda r: r["made_at"], reverse=True)


def refuse_public_anchors(anchors_path: Path) -> None:
    """Real anchors belong in a private repo. The default anchors/ folder inside this
    project is for the synthetic demo and is published with it."""
    p, root = Path(anchors_path).resolve(), ROOT.resolve()
    if p != root and root not in p.parents:
        return
    folder = p.parent
    while not folder.exists() and folder != root:
        folder = folder.parent
    try:      # a separate repo nested in an ignored folder (my-tests/...) is fine; this repo isn't
        top = _git(folder, "rev-parse", "--show-toplevel")
        if top.returncode == 0 and Path(top.stdout.strip()).resolve() != root:
            return
    except (OSError, subprocess.SubprocessError):
        pass
    raise ValueError("the anchors folder is inside this project, which is public. "
                     "Pick your private anchors repo in Settings first")


def anchor_now(db: Path | str | None = None, cfg: Config | None = None, commit: bool = True) -> dict:
    """Write the current head to the anchors file and commit it there (never pushes)."""
    from .anchor import commit_anchor, write_anchor
    cfg = cfg or load_config()
    refuse_public_anchors(cfg.anchors_path)
    with _open(db, cfg) as led:
        r = verify_chain(led.conn)
        if not r.ok:
            raise ValueError(f"the chain is broken at seq {r.first_broken_seq}, so it can't be anchored")
        anchor, written = write_anchor(led.conn, cfg.anchors_path)
    sha = None
    if written and commit and cfg.anchor_git_commit:
        sha = commit_anchor(cfg.anchors_path, anchor, forbidden_repo=ROOT)
    return dict(seq=anchor["seq"], written=written, commit=sha)


def restore_protection(db: Path | str | None = None, cfg: Config | None = None) -> list[str]:
    """Recreate dropped append-only triggers. Returns the ones restored."""
    from .store import ensure_schema, missing_triggers
    with _open(db, cfg) as led:
        missing = missing_triggers(led.conn)
        ensure_schema(led.conn)
    return missing


# --- recording health: is the hook actually writing? --------------------------------

ALL_PROJECTS = "your user settings"      # hooks there run in every project
NOT_ACTIVITY = ("signoff", "correction_note")


def hook_settings_files() -> list[tuple[str, Path]]:
    from .hooksetup import user_settings_path
    return [("this project", ROOT / ".claude" / "settings.json"),
            ("this project", ROOT / ".claude" / "settings.local.json"),
            (ALL_PROJECTS, user_settings_path())]


def hooks_found(files: list[tuple[str, Path]] | None = None) -> list[str]:
    """Which Claude Code settings files register the ledger hook (by label, no duplicates)."""
    from .hooksetup import registered
    found: list[str] = []
    for label, path in files if files is not None else hook_settings_files():
        if registered(path) and label not in found:
            found.append(label)
    return found


def recorded_projects(conn) -> list[str]:
    """Folder names Claude Code sessions were recorded in, most recent first."""
    names: list[str] = []
    for (cwd,) in conn.execute("SELECT json_extract(payload_json, '$.cwd') FROM entries "
                               "WHERE event_type = 'SessionStart' ORDER BY seq DESC"):
        name = project_name(cwd)
        if name and name not in names:
            names.append(name)
    return names


def project_name(cwd: str | None) -> str:
    """The last folder of a path, whichever way its slashes lean."""
    from pathlib import PureWindowsPath
    return (PureWindowsPath(cwd).name or str(cwd)) if cwd else ""


def recent_errors(path: Path, since: datetime, max_bytes: int = 512_000) -> list[dict]:
    """Recording errors (hook, auto-anchor, wrapper) logged since `since`, oldest first.
    The app's own errors (source app_web) are left out. Only stage and error type are
    returned, never the message, which can contain paths or input."""
    try:
        with open(path, "rb") as fh:
            fh.seek(0, 2)
            size = fh.tell()
            fh.seek(max(0, size - max_bytes))
            raw = fh.read().decode("utf-8", "replace")
    except OSError:
        return []
    out = []
    for line in raw.splitlines():
        try:
            rec = json.loads(line)
            ts = datetime.fromisoformat(str(rec["ts"]).replace("Z", "+00:00"))
        except (ValueError, KeyError, TypeError):
            continue
        if rec.get("source") == "app_web" or ts.tzinfo is None or ts < since:
            continue
        err = str(rec.get("error") or "")
        out.append(dict(ts=rec["ts"], stage=str(rec.get("stage") or "unknown"),
                        kind=err.split(":", 1)[0] if err else "problem"))
    return out


def recording_health(db: Path | str | None = None, cfg: Config | None = None, days: int = 7,
                     settings_files: list[tuple[str, Path]] | None = None,
                     now: datetime | None = None) -> dict:
    """Raw facts for the Home "Recording" card: the newest activity per agent,
    recent recording errors and where the hook is registered."""
    cfg = cfg or load_config()
    now = now or datetime.now(timezone.utc)
    with _open(db, cfg) as led:
        q = ("SELECT e.agent, e.ts, e.session_id FROM entries e JOIN "
             "(SELECT agent, MAX(seq) AS m FROM entries WHERE event_type NOT IN (?, ?) GROUP BY agent) x "
             "ON e.seq = x.m ORDER BY e.seq DESC")
        last = [dict(agent=a, ts=ts, session=sid) for a, ts, sid in led.conn.execute(q, NOT_ACTIVITY)]
        projects = recorded_projects(led.conn)
    return dict(last=last, errors=recent_errors(cfg.errors_log, now - timedelta(days=days)), days=days,
                hooks=hooks_found(settings_files), projects=projects, errors_log=str(cfg.errors_log))


# --- auto-refresh: has anything changed? ---------------------------------------------

def change_stamp(session_id: str = "", cfg: Config | None = None) -> dict:
    """A cheap fingerprint of the ledger head, the anchors file and the errors log, read
    without taking any lock (read-only SQLite). session_last is the newest seq in one session."""
    import sqlite3
    from urllib.parse import quote
    cfg = cfg or load_config()
    head = count = last = 0
    if Path(cfg.db_path).is_file():
        uri = "file:" + quote(Path(cfg.db_path).resolve().as_posix(), safe="/:") + "?mode=ro"
        con = sqlite3.connect(uri, uri=True, timeout=1)
        try:
            head, count = con.execute("SELECT COALESCE(MAX(seq), 0), COUNT(*) FROM entries").fetchone()
            if session_id:
                last = con.execute("SELECT COALESCE(MAX(seq), 0) FROM entries WHERE session_id = ?",
                                   (session_id,)).fetchone()[0]
        finally:
            con.close()

    def size(path) -> int:
        try:
            return Path(path).stat().st_size
        except OSError:
            return -1
    stamp = f"{head}:{count}:{size(cfg.anchors_path)}:{size(cfg.errors_log)}"
    return dict(stamp=stamp, head=head, session_last=last)


# --- one click: anchor what's new, commit it, push it ------------------------------------

@dataclass
class BackupResult:
    anchored: bool                # a new anchor was written this time
    anchor_seq: int | None
    committed: bool               # an anchors commit was made this time
    push_tried: bool
    pushed: bool
    push_output: str
    status: PushStatus            # the anchors repo after all of this
    reason: str = ""              # why there was no push: not-a-repo, no-upstream, behind, diverged,
                                  # nothing-to-push, error; or push-failed
    pushed_count: int = 0         # anchors commits the push sent
    timestamp: dict | None = None # a timestamp made this time (its index line)
    timestamp_error: str = ""     # why one couldn't be made, if it was tried


def _anchors_dirty(anchors_path: Path) -> bool:
    p = Path(anchors_path).resolve()
    r = _git(p.parent, "status", "--porcelain", "--untracked-files=all", "--", p.name, "timestamps",
             "signing-keys.jsonl", "reviewers.jsonl")
    return r.returncode == 0 and bool(r.stdout.strip())


def timestamp_latest(cfg: Config | None = None) -> tuple[dict | None, str]:
    """Timestamp the newest anchor if it has no timestamp yet. Returns (new index line or None, error)."""
    from .timestamp import last_timestamp, timestamp_anchor
    cfg = cfg or load_config()
    last = last_anchor(cfg.anchors_path)
    if not last or not cfg.timestamp_enabled or not cfg.timestamp_urls:
        return None, ""
    done_ = last_timestamp(cfg.anchors_path)
    if done_ and done_.get("seq") == last.get("seq") and done_.get("entry_hash") == last.get("entry_hash"):
        return None, ""
    refuse_public_anchors(cfg.anchors_path)
    try:
        return timestamp_anchor(cfg.anchors_path, last, cfg.timestamp_urls, cfg.timestamp_timeout), ""
    except (RuntimeError, OSError) as e:
        return None, str(e)


def back_up_now(db: Path | str | None = None, cfg: Config | None = None, timeout: float = 90.0) -> BackupResult:
    """Anchor the head if it isn't yet, commit the anchors file if it has changes (also ones an
    earlier failed commit left behind), then push. Each step is skipped when there's nothing to
    do. Refuses on a broken chain (anchor_now). Never pushes this project's own repo."""
    from .anchor import commit_anchor
    cfg = cfg or load_config()
    repo = anchors_repo(cfg.anchors_path)
    is_repo = push_status(repo).state != "not-a-repo"
    from .timestamp import host, ts_dir
    a = anchor_now(db, cfg, commit=False)
    ts_rec, ts_err = timestamp_latest(cfg)
    committed = False
    if is_repo and cfg.anchor_git_commit and _anchors_dirty(cfg.anchors_path):
        last = last_anchor(cfg.anchors_path) or {"seq": a["seq"], "entry_hash": ""}
        from .reviewers import reviewers_path
        from .signing import keys_path
        commit_anchor(cfg.anchors_path, last, forbidden_repo=ROOT,
                      extra=(ts_dir(cfg.anchors_path), keys_path(cfg.anchors_path), reviewers_path(cfg.anchors_path)),
                      note=f"timestamped by {host(ts_rec['tsa_url'])}" if ts_rec else "")
        committed = True
    st = push_status(repo)

    def done(reason: str, tried=False, ok=False, out="", status=st) -> BackupResult:
        return BackupResult(a["written"], a["seq"], committed, tried, ok, out, status, reason,
                            st.ahead if ok else 0, ts_rec, ts_err)
    if st.state in ("not-a-repo", "no-upstream", "error", "behind", "diverged"):
        return done(st.state)
    if st.state == "up-to-date":
        return done("nothing-to-push")
    r = push_anchors(cfg.anchors_path, timeout)
    return done("" if r.ok else "push-failed", True, r.ok, r.output, r.status)
