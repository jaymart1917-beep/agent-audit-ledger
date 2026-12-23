"""Agent Audit Ledger desktop app: pywebview window with an offline HTML front end.

    .venv\\Scripts\\pythonw.exe app_web.py

The page in app_ui/ calls the Api class below through pywebview's JS bridge.
pywebview runs each call on its own thread, so the window never waits on the
ledger, git or the LLM. No web server is started and nothing is loaded from the
internet. If pywebview or Edge WebView2 is not available, the classic Tkinter
app (app_gui.py) opens instead.
"""

from __future__ import annotations

import functools
import json
import os
import sqlite3
import subprocess
import sys
import time
import traceback
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from agent_ledger import __version__, appsettings, service  # noqa: E402
from agent_ledger import advisor, mdview                     # noqa: E402
from agent_ledger import viewmodel as vm                     # noqa: E402
from agent_ledger.audit import read_report_marker            # noqa: E402
from agent_ledger.config import load_config                  # noqa: E402

UI_DIR = ROOT / "app_ui"
TITLE = "Agent Audit Ledger"


# --- errors: friendly words for the page, the full story for errors.log ----------------

def log_error(where: str, exc: BaseException) -> None:
    try:
        path = load_config().errors_log
        path.parent.mkdir(parents=True, exist_ok=True)
        rec = {"ts": datetime.now(timezone.utc).isoformat(), "source": "app_web", "where": where,
               "error": f"{type(exc).__name__}: {exc}",
               "traceback": "".join(traceback.format_exception(exc))[-4000:]}
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec) + "\n")
    except Exception:
        pass


def friendly_error(exc: BaseException) -> str:
    msg = str(exc).strip()
    low = msg.lower()
    if isinstance(exc, sqlite3.OperationalError) and "locked" in low:
        return "The log is busy because another program is writing to it. Try again in a moment."
    if isinstance(exc, subprocess.TimeoutExpired):
        return "Git took too long to answer. Check your internet connection and try again."
    if "report is stale" in low:
        return ("This session changed after the report was made. Make the report again, read it, "
                "then sign off.")
    if isinstance(exc, FileNotFoundError) and "report" in low:
        return "There's no report for this session yet. Make the report first."
    if type(exc) is LookupError:              # audit.find_session; KeyError/IndexError are bugs, not this
        if "matches" in low and "sessions" in low:
            return "That matches more than one session. Open it from the Sessions list."
        return "Couldn't find that session. Refresh the list and try again."
    if "not a git repository" in low or "not inside a git repository" in low:
        return "The anchors folder isn't a git repository. Pick the right folder in Settings."
    if isinstance(exc, (ValueError, RuntimeError)) and msg and len(msg) < 300 and "\n" not in msg:
        return msg[0].upper() + msg[1:] + ("" if msg.endswith(".") else ".")
    return f"Something went wrong ({type(exc).__name__}). The details were saved to errors.log."


def exposed(fn):
    """Wrap an API method: return {"ok": True, "data": ...} or {"ok": False, "error": ...}."""
    @functools.wraps(fn)
    def wrapper(self, *args):
        try:
            return {"ok": True, "data": fn(self, *args)}
        except Exception as e:   # never let a traceback reach the page
            log_error(fn.__name__, e)
            return {"ok": False, "error": friendly_error(e)}
    return wrapper


def open_path(path: Path) -> None:
    path = Path(path)
    try:
        os.startfile(str(path))                  # type: ignore[attr-defined]
    except OSError:
        if path.is_file():
            subprocess.Popen(["notepad.exe", str(path)])
        else:
            raise


def windows_prefers_dark() -> bool:
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                            r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize") as k:
            return winreg.QueryValueEx(k, "AppsUseLightTheme")[0] == 0
    except OSError:
        return False


# --- reports ----------------------------------------------------------------------------------

PREVIEW_MAX_CHARS = 2_000_000


def report_file(name) -> Path:
    """Only Markdown files directly in reports/: the page can't name anything else."""
    path = (service.REPORTS_DIR / Path(str(name)).name).resolve()
    if path.parent != service.REPORTS_DIR.resolve() or path.suffix.lower() != ".md" or not path.is_file():
        raise FileNotFoundError("report not found")
    return path


def print_to_pdf(win, pdf: Path, timeout: float = 60.0) -> None:
    """WebView2's PrintToPdfAsync on the UI thread; wait for it here. Print CSS shapes the page."""
    from System import Action
    box: dict = {}

    def start():
        try:
            core = win.native.webview.CoreWebView2
            ps = core.Environment.CreatePrintSettings()
            ps.ShouldPrintBackgrounds = True
            ps.ShouldPrintHeaderAndFooter = False
            box["task"] = core.PrintToPdfAsync(str(pdf), ps)
        except Exception as e:                 # noqa: BLE001 - reported to the page below
            box["error"] = e

    win.native.Invoke(Action(start))
    if "error" in box:
        raise RuntimeError(f"WebView2 couldn't print: {box['error']}")
    end = time.monotonic() + timeout
    task = box["task"]
    while not task.IsCompleted:
        if time.monotonic() > end:
            raise TimeoutError("saving the PDF took too long")
        time.sleep(0.1)
    if task.IsFaulted or not task.Result:
        raise RuntimeError("WebView2 couldn't write the PDF. Is the file open in another app?")


# --- the API the page calls -------------------------------------------------------------------

class Api:
    """Public methods are callable from JavaScript as window.pywebview.api.<name>()."""

    def __init__(self):
        self._window = None          # underscore: not exposed to the page

    # startup and home
    @exposed
    def boot(self):
        s = appsettings.load_app_settings()
        return dict(version=__version__, theme=s["theme"], welcome_seen=s["welcome_seen"],
                    last_reviewer=s["last_reviewer"], **self._reviewer_words(load_config()))

    @staticmethod
    def _reviewer_words(cfg):
        from agent_ledger.identity import account_id
        from agent_ledger.reviewers import my_reviewer, registered_reviewers
        me = my_reviewer(cfg.reviewer_key_path, cfg.anchors_path)
        people = registered_reviewers(cfg.anchors_path)
        mine = me["reviewer_id"] if me else ""
        here = account_id()
        return dict(reviewer=dict(name=me["name"], id=me["reviewer_id"]) if me and me["registered"] else None,
                    reviewer_key_unlisted=bool(me and not me["registered"]),
                    review_independent=cfg.review_independent,
                    reviewers=[dict(id=rid, name=r["name"], you=rid == mine,
                                    this_account=bool(here) and r["account"] == here,
                                    added=vm.friendly_when(r["added_at"]) if r["added_at"] else "")
                               for rid, r in people.items()])

    @exposed
    def add_reviewer(self, name):
        r = service.add_reviewer(str(name or ""))
        return dict(name=r["name"], reviewer_id=r["reviewer_id"], already=r["already"], **self._reviewer_words(load_config()))

    def _cards(self):
        _chain, audits, _ = service.audit_all()
        return [vm.session_card(a) for a in reversed(audits)]

    @exposed
    def home(self, check_remote=False):
        remote = dict(checked=False, ok=False, message="")
        if check_remote:                     # "Check again": ask GitHub, not just this PC's refs
            ok, msg = service.fetch_anchors()
            remote = dict(checked=True, ok=ok, message="" if ok or "no upstream" in msg
                          else vm.push_problem(msg)["title"])
        st = service.get_status()
        if remote["ok"]:
            st.push.remote_checked = True
        state = vm.home_state(st)
        cards = self._cards()
        counts = {k: sum(1 for c in cards if c["badge"]["kind"] == k) for k in ("review", "exceptions", "signed")}
        counts["needs"] = counts["review"] + counts["exceptions"]
        try:
            recording = vm.recording_card(service.recording_health())
        except Exception as e:               # the card is extra: never let it break Home
            log_error("recording_health", e)
            recording = None
        who = self._reviewer_words(load_config())
        advice = advisor.home_advice(state, counts, recording, who["reviewer"], len(who["reviewers"]))
        return dict(state=state, advice=advice, recent=cards[:4], counts=counts, total=len(cards),
                    recording=recording, remote=remote)

    @exposed
    def sessions(self):
        return self._cards()

    @exposed
    def session(self, session_id):
        audit, controls = service.audit_one(str(session_id))
        return dict(vm.session_detail(audit, controls, self._report_info(audit), reviews=service.review_check()),
                    timeline=vm.session_timeline(audit),
                    last_seq=max((e.seq for e in audit.session.entries), default=0))

    def changes(self, session_id=""):
        """A cheap fingerprint of everything the pages show, polled every few seconds.
        Not @exposed on purpose: a failure here must not write to errors.log every poll."""
        try:
            return {"ok": True, "data": service.change_stamp(str(session_id or ""))}
        except Exception:
            return {"ok": True, "data": {"stamp": "unavailable", "session_last": 0}}

    def _report_info(self, audit):
        r = service.report_state(audit)
        r["made"] = vm.friendly_when(r["made_at"]) if r["made_at"] else ""
        return r

    # the fixes the status card offers
    @exposed
    def push(self):
        r = service.push_anchors()
        return dict(pushed=r.ok, output=r.output, status=r.status.message,
                    problem=None if r.ok else vm.push_problem(r.output))

    @exposed
    def backup(self):
        r = service.back_up_now()
        failed = r.push_tried and not r.pushed
        return dict(anchored=r.anchored, seq=r.anchor_seq, pushed=r.pushed, reason=r.reason,
                    output=r.push_output, summary=vm.backup_summary(r),
                    problem=vm.push_problem(r.push_output) if failed else None)

    @exposed
    def open_anchors_terminal(self):
        repo = service.anchors_repo(load_config().anchors_path)
        if not repo.is_dir():
            raise RuntimeError(f"the anchors folder {repo} doesn't exist. Pick the right one in Settings")
        for cmd in (["wt.exe", "-d", str(repo)], ["pwsh.exe", "-NoExit"], ["powershell.exe", "-NoExit"]):
            try:
                subprocess.Popen(cmd, cwd=str(repo), creationflags=getattr(subprocess, "CREATE_NEW_CONSOLE", 0))
                return str(repo)
            except OSError:
                continue
        raise RuntimeError("couldn't open a terminal. Open one yourself in " + str(repo))

    @exposed
    def open_errors_log(self):
        path = load_config().errors_log
        if not path.is_file():
            raise RuntimeError("errors.log doesn't exist yet, so nothing has gone wrong")
        open_path(path)
        return True

    @exposed
    def anchor(self):
        return service.anchor_now()

    @exposed
    def protect(self):
        return dict(restored=service.restore_protection())

    # reports and sign-off
    @exposed
    def make_report(self, session_id, narrative=False):
        r = service.make_session_report(str(session_id), narrative=bool(narrative))
        return dict(name=r.path.name, exceptions=r.exceptions)

    @exposed
    def open_report(self, name):
        open_path(report_file(name))
        return True

    @exposed
    def report_preview(self, name):
        path = report_file(name)
        text = path.read_text(encoding="utf-8", errors="replace")
        marker = read_report_marker(text[:2000])
        scope = marker.get("scope", "")
        session = scope.split(":", 1)[1] if scope.startswith("session:") else ""
        made_at = datetime.fromtimestamp(path.stat().st_mtime, timezone.utc).isoformat()
        out = dict(name=path.name, session=session, title="Several sessions" if scope else "Report",
                   made=vm.friendly_when(made_at), state="none", signed=False, too_big=False)
        if session:
            try:
                audit, _ = service.audit_one(session)
                card = vm.session_card(audit)
                covered = int(marker.get("covers_last_seq", "-1") or -1)
                out.update(title=card["name"], when=card.get("when", ""), signed=card["badge"]["kind"] == "signed",
                           state="current" if covered == audit.last_activity_seq else "stale")
            except LookupError:
                out["state"] = "gone"                  # the session isn't in this ledger
        if len(text) > PREVIEW_MAX_CHARS:
            out["too_big"] = True
            text = text[:PREVIEW_MAX_CHARS]
        out.update(mdview.render(text))
        return out

    @exposed
    def save_report_pdf(self, name):
        """Print the preview on screen to reports/<name>.pdf with WebView2, then open it."""
        pdf = report_file(name).with_suffix(".pdf")
        if self._window is None:
            raise RuntimeError("the app window isn't ready yet")
        print_to_pdf(self._window, pdf)
        open_path(pdf)
        return dict(name=pdf.name)

    @exposed
    def reports(self):
        names = {}
        try:
            names = {c["id"]: c["name"] for c in self._cards()}
        except Exception:
            pass
        rows = service.list_reports()
        for r in rows:
            r["title"] = names.get(r["session"]) or ("Several sessions" if r["scope"] else "Report")
            r["made"] = vm.friendly_when(r["made_at"])
        return rows

    @exposed
    def open_reports_folder(self):
        service.REPORTS_DIR.mkdir(parents=True, exist_ok=True)
        open_path(service.REPORTS_DIR)
        return True

    @exposed
    def sign_off(self, session_id, reviewer, conclusion, notes=""):
        r = service.sign_off(str(session_id), str(reviewer), str(conclusion), str(notes or ""))
        appsettings.save_app_settings({"last_reviewer": r.reviewer})
        return dict(entry=r.seq, conclusion=r.conclusion_label, reviewer=r.reviewer, warning=r.warning or "")

    # settings
    @exposed
    def settings(self):
        cfg = load_config()
        s = appsettings.load_app_settings()
        return dict(theme=s["theme"], anchors_repo=str(cfg.anchors_path.parent), anchors_file=str(cfg.anchors_path),
                    env_override=bool(os.environ.get("AGENT_LEDGER_ANCHORS")), ledger=str(cfg.db_path),
                    local_config=str(ROOT / "config.local.toml"), version=__version__,
                    backup=(push := service.push_status(service.anchors_repo(cfg.anchors_path))).message,
                    backup_ok=push.state == "up-to-date",
                    timestamps=self._timestamp_words(cfg), signing=self._signing_words(cfg),
                    **self._reviewer_words(cfg))

    @staticmethod
    def _signing_words(cfg):
        from agent_ledger.signing import read_key_info, retired_keys, trusted_keys
        if not cfg.signing_enabled:
            return dict(on=False, can=False, text="Signing is turned off in config.toml ([signing]).")
        info = read_key_info(cfg.signing_key_path) if cfg.signing_key_path else None
        if not info:
            return dict(on=False, can=True, text="Off. Turn it on to sign every new entry with a key kept on this PC.")
        retired = retired_keys(cfg.anchors_path)
        trusted = info["key_id"] in trusted_keys(cfg.anchors_path) and info["key_id"] not in retired
        replaced = len(retired)
        return dict(on=True, can=not trusted, rotate=trusted, key_id=info["key_id"],
                    text=f"On: key {info['key_id']}, made {vm.friendly_when(info['created_at'])}"
                         + (", locked to your Windows account." if info["protected"] == "dpapi-user" else ".")
                         + (f" It replaced {vm.plural(replaced, 'earlier key')}." if replaced and trusted else "")
                         + ("" if trusted else " Its public key isn't in the anchors repo yet."))

    @exposed
    def rotate_signing_key(self):
        r = service.rotate_signing_key()
        return dict(key_id=r["key_id"], old_key_id=r["old_key_id"], last_seq=r["last_seq"])

    @exposed
    def record_all_projects(self):
        from agent_ledger import hooksetup
        return hooksetup.install()

    @exposed
    def enable_signing(self):
        r = service.enable_signing()
        return dict(key_id=r["key_id"], created=r["created"])

    @staticmethod
    def _timestamp_words(cfg):
        if not cfg.timestamp_enabled or not cfg.timestamp_urls:
            return "Trusted timestamps are off ([timestamp] in config.toml)."
        from agent_ledger.timestamp import last_timestamp
        names = [vm.tsa_name({"tsa_url": u}) for u in cfg.timestamp_urls]
        who = names[0] + (f", or {', '.join(names[1:])} if it doesn't answer" if names[1:] else "")
        last = last_timestamp(cfg.anchors_path)
        when = (f" Latest: entry #{last['seq']}, {vm.friendly_when(last['gen_time'])}, from {vm.tsa_name(last)}."
                if last else " None yet.")
        return f"Trusted timestamps from {who}.{when}"

    @exposed
    def save_theme(self, theme):
        return appsettings.save_app_settings({"theme": str(theme)})["theme"]

    @exposed
    def welcome_done(self, seen=True):
        appsettings.save_app_settings({"welcome_seen": bool(seen)})
        return True

    @exposed
    def set_anchors_repo(self, folder):
        f = appsettings.set_anchors_repo(str(folder))
        return dict(anchors_file=str(f), anchors_repo=str(f.parent),
                    backup=service.push_status(f.parent).message)

    @exposed
    def browse_folder(self, start=""):
        import webview
        if self._window is None:
            return ""
        picked = self._window.create_file_dialog(webview.FileDialog.FOLDER, directory=str(start or ""))
        return str(picked[0]) if picked else ""

    @exposed
    def open_classic(self):
        exe = Path(sys.executable)
        pyw = exe.with_name("pythonw.exe") if exe.with_name("pythonw.exe").exists() else exe
        subprocess.Popen([str(pyw), str(ROOT / "app_gui.py")], cwd=str(ROOT))
        return True


def run_classic() -> None:
    import app_gui
    app_gui.main()


def main() -> None:
    try:
        import webview
    except Exception as e:   # pywebview not installed: fall back to the classic app
        log_error("import webview", e)
        return run_classic()
    theme = appsettings.load_app_settings()["theme"]
    dark = theme == "dark" or (theme == "system" and windows_prefers_dark())
    api = Api()
    try:
        win = webview.create_window(TITLE, url=(UI_DIR / "index.html").as_uri(), js_api=api, width=1180, height=800,
                                    min_size=(900, 620), background_color="#111418" if dark else "#f6f7f9",
                                    text_select=True)
        api._window = win
        webview.start(gui="edgechromium", debug=bool(os.environ.get("AGENT_LEDGER_UI_DEBUG")),
                      icon=str(ROOT / "assets" / "agent-audit-ledger.ico"))
    except Exception as e:   # no WebView2 runtime, or it failed to start
        log_error("webview start", e)
        run_classic()


if __name__ == "__main__":
    main()
