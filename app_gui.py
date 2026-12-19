"""Agent Audit Ledger: a small desktop app over the ledger (Tkinter, stdlib only).

Run it without a console window:

    .venv\\Scripts\\pythonw.exe app_gui.py

Every operation calls agent_ledger.service directly and runs in a background
thread, so the window never freezes. Errors go to a message box and to the
errors log. The app never writes to the ledger except through a sign-off.
"""

from __future__ import annotations

import json
import os
import queue
import subprocess
import sys
import threading
import traceback
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

import tkinter as tk                                    # noqa: E402
from tkinter import messagebox, ttk                     # noqa: E402

from agent_ledger import service                        # noqa: E402
from agent_ledger.audit import CONCLUSIONS              # noqa: E402

TITLE = "Agent Audit Ledger"
GREEN, RED, AMBER, GREY = "#1a7f37", "#cf222e", "#9a6700", "#57606a"


# --- small helpers (no Tk state) ----------------------------------------------

def log_error(where: str, exc: BaseException) -> None:
    """Append a JSON line to the errors log. Never raises."""
    try:
        from agent_ledger.config import load_config
        path = load_config().errors_log
        path.parent.mkdir(parents=True, exist_ok=True)
        rec = {"ts": datetime.now(timezone.utc).isoformat(), "source": "app_gui", "where": where,
               "error": f"{type(exc).__name__}: {exc}",
               "traceback": "".join(traceback.format_exception(exc))[-4000:]}
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec) + "\n")
    except Exception:
        pass


def open_path(path: Path) -> None:
    """Open a file or folder with its default Windows app. A .md file with no
    associated app opens in Notepad."""
    path = Path(path)
    try:
        os.startfile(str(path))                         # type: ignore[attr-defined]
    except OSError:
        if path.is_file():
            subprocess.Popen(["notepad.exe", str(path)])
        else:
            raise


def short_ts(ts: str | None) -> str:
    return (ts or "")[:19].replace("T", " ")


# --- the window ------------------------------------------------------------------

class App:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.q: queue.Queue = queue.Queue()
        self.busy = False
        self.last_reviewer = ""
        self.last_push = ""
        self.rows: dict[str, service.SessionRow] = {}

        root.title(TITLE)
        root.geometry("1060x680")
        root.minsize(820, 520)
        root.report_callback_exception = self._callback_error
        try:
            root.iconbitmap(default=str(ROOT / "assets" / "agent-audit-ledger.ico"))
        except tk.TclError:
            pass
        style = ttk.Style(root)
        if "vista" in style.theme_names():
            style.theme_use("vista")
        style.configure("Value.TLabel", font=("Segoe UI", 10))
        style.configure("Key.TLabel", font=("Segoe UI", 10, "bold"))

        self._build_status()
        self._build_buttons()
        self._build_sessions()
        self._build_output()
        self._build_statusbar()

        root.after(100, self._poll)
        root.after(150, self.refresh)

    # --- layout --------------------------------------------------------------
    def _build_status(self):
        f = ttk.LabelFrame(self.root, text="Ledger status", padding=(10, 6))
        f.pack(fill="x", padx=10, pady=(10, 4))
        self.status_vals: dict[str, ttk.Label] = {}
        for i, key in enumerate(("Chain", "Head", "Anchors", "Anchor push", "Ledger file", "Anchors file")):
            ttk.Label(f, text=key + ":", style="Key.TLabel").grid(row=i, column=0, sticky="w", padx=(0, 10))
            lab = ttk.Label(f, text="...", style="Value.TLabel")
            lab.grid(row=i, column=1, sticky="w")
            self.status_vals[key] = lab
        f.columnconfigure(1, weight=1)

    def _build_buttons(self):
        f = ttk.Frame(self.root, padding=(10, 4))
        f.pack(fill="x")
        self.buttons = []
        for text, cmd in (("Verify (with anchors)", self.verify),
                          ("Push anchors", self.push),
                          ("Refresh sessions", self.refresh),
                          ("Make report", self.make_report),
                          ("Sign off...", self.sign_off),
                          ("Open reports folder", self.open_reports)):
            b = ttk.Button(f, text=text, command=cmd)
            b.pack(side="left", padx=(0, 6))
            self.buttons.append(b)
        self.narrative = tk.BooleanVar(value=False)
        ttk.Checkbutton(f, text="AI narrative in report (slow, needs LM Studio)",
                        variable=self.narrative).pack(side="left", padx=(12, 0))

    def _build_sessions(self):
        f = ttk.LabelFrame(self.root, text="Sessions (newest first). Select one to report on or sign off.",
                           padding=(6, 4))
        f.pack(fill="both", expand=True, padx=10, pady=4)
        cols = (("session", "Session", 330), ("agent", "Agent", 120), ("entries", "Entries", 70),
                ("first", "First (UTC)", 150), ("last", "Last (UTC)", 150), ("signoff", "Sign-off", 170))
        self.tree = ttk.Treeview(f, columns=[c[0] for c in cols], show="headings", selectmode="browse", height=10)
        for cid, text, width in cols:
            self.tree.heading(cid, text=text)
            self.tree.column(cid, width=width, anchor="e" if cid == "entries" else "w",
                             stretch=cid == "session")
        sb = ttk.Scrollbar(f, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=sb.set)
        self.tree.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        self.tree.bind("<Double-1>", lambda _e: self.make_report())

    def _build_output(self):
        f = ttk.LabelFrame(self.root, text="Output", padding=(6, 4))
        f.pack(fill="both", padx=10, pady=4)
        self.out = tk.Text(f, height=9, wrap="word", font=("Consolas", 9), state="disabled",
                           relief="flat", background="#f6f8fa")
        sb = ttk.Scrollbar(f, orient="vertical", command=self.out.yview)
        self.out.configure(yscrollcommand=sb.set)
        self.out.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        for tag, color in (("ok", GREEN), ("bad", RED), ("warn", AMBER), ("dim", GREY)):
            self.out.tag_configure(tag, foreground=color)

    def _build_statusbar(self):
        f = ttk.Frame(self.root, padding=(10, 2, 10, 8))
        f.pack(fill="x")
        self.activity = ttk.Label(f, text="Ready", foreground=GREY)
        self.activity.pack(side="left")
        self.progress = ttk.Progressbar(f, mode="determinate", length=160)
        self.progress.pack(side="right")

    # --- background work -------------------------------------------------------
    def run(self, label: str, fn, on_done=None, on_error=None) -> None:
        """Run fn() in a thread; on_done(result) or on_error(exc) runs back on the Tk thread."""
        if self.busy:
            messagebox.showinfo(TITLE, "Still working on the last action. Try again in a moment.",
                                parent=self.root)
            return
        self.busy = True
        for b in self.buttons:
            b.state(["disabled"])
        self.activity.configure(text=label + "...")
        self.progress.configure(mode="indeterminate")
        self.progress.start(12)

        def work():
            try:
                self.q.put((on_done, on_error, label, fn(), None))
            except BaseException as e:   # reported on the Tk thread, never lost
                self.q.put((on_done, on_error, label, None, e))

        threading.Thread(target=work, name=label, daemon=True).start()

    def _poll(self):
        try:
            while True:
                on_done, on_error, label, result, err = self.q.get_nowait()
                self.busy = False
                for b in self.buttons:
                    b.state(["!disabled"])
                self.progress.stop()
                self.progress.configure(mode="determinate", value=0)
                self.activity.configure(text="Ready")
                try:
                    if err is not None:
                        if on_error:
                            on_error(err)
                        else:
                            self.error(label, err)
                    elif on_done:
                        on_done(result)
                except Exception as e:
                    self.error(label, e)
        except queue.Empty:
            pass
        self.root.after(100, self._poll)

    def error(self, label: str, exc: BaseException) -> None:
        log_error(label, exc)
        self.log(f"{label} failed: {exc}", "bad")
        messagebox.showerror(TITLE, f"{label} failed:\n\n{exc}", parent=self.root)

    def _callback_error(self, exc_type, exc, tb):
        self.error("Unexpected error", exc)

    def log(self, text: str, tag: str | None = None) -> None:
        self.out.configure(state="normal")
        self.out.insert("end", datetime.now().strftime("%H:%M:%S  "), "dim")
        self.out.insert("end", text.rstrip() + "\n", tag or ())
        self.out.see("end")
        self.out.configure(state="disabled")

    # --- status ------------------------------------------------------------------
    def show_status(self, st: service.Status) -> None:
        v = self.status_vals
        chain = f"OK, {st.count} entries" if st.chain_ok else f"BROKEN at seq {st.first_broken_seq}"
        if st.missing_triggers:
            chain += f"   (warning: append-only trigger(s) missing: {', '.join(st.missing_triggers)})"
        v["Chain"].configure(text=chain, foreground=GREEN if st.chain_ok and not st.missing_triggers
                             else (AMBER if st.chain_ok else RED))
        v["Head"].configure(text=f"seq {st.head_seq}   {st.head_hash[:16]}...", foreground="")
        anchors = ("OK" if st.anchors_ok else "FAILED") + f": {st.anchors_message}"
        if st.last_anchor_seq is not None:
            anchors += f"   Last anchor: seq {st.last_anchor_seq} at {short_ts(st.last_anchor_at)} UTC"
            behind = st.head_seq - st.last_anchor_seq
            if behind > 0:
                anchors += f" ({behind} newer entries not anchored yet)"
        v["Anchors"].configure(text=anchors, foreground=GREEN if st.anchors_ok else RED)
        p = st.push
        push = p.message + (f"   Last push from this app: {self.last_push}" if self.last_push else "")
        v["Anchor push"].configure(text=push, foreground={"up-to-date": GREEN, "ahead": AMBER}.get(p.state, RED))
        v["Ledger file"].configure(text=str(st.db_path), foreground=GREY)
        v["Anchors file"].configure(text=str(st.anchors_path), foreground=GREY)

    def show_sessions(self, rows: list[service.SessionRow]) -> None:
        keep = self.selected()
        self.tree.delete(*self.tree.get_children())
        self.rows = {r.session_id: r for r in rows}
        for r in reversed(rows):
            self.tree.insert("", "end", iid=r.session_id, values=(
                r.session_id, r.agent, r.entries, short_ts(r.first_ts), short_ts(r.last_ts), r.signoff or "-"))
        if keep and keep in self.rows:
            self.tree.selection_set(keep)
            self.tree.see(keep)

    def selected(self) -> str | None:
        sel = self.tree.selection()
        return sel[0] if sel else None

    def need_selection(self) -> str | None:
        sid = self.selected()
        if not sid:
            messagebox.showinfo(TITLE, "Select a session in the list first.", parent=self.root)
        return sid

    # --- actions -----------------------------------------------------------------
    def refresh(self):
        def done(res):
            st, rows = res
            self.show_status(st)
            self.show_sessions(rows)
            self.log(f"Loaded {len(rows)} sessions. Chain {'OK' if st.chain_ok else 'BROKEN'}, "
                     f"anchors {'OK' if st.anchors_ok else 'FAILED'}.", "ok" if st.ok else "bad")
        self.run("Loading", lambda: (service.get_status(), service.list_sessions()), done)

    def verify(self):
        def done(st: service.Status):
            self.show_status(st)
            self.log(f"Verify: chain {'OK' if st.chain_ok else 'BROKEN'} ({st.count} entries, head seq "
                     f"{st.head_seq}), anchors {'OK' if st.anchors_ok else 'FAILED'}: {st.anchors_message}",
                     "ok" if st.ok else "bad")
            for line in st.problems + st.anchor_failures:
                self.log("  " + line, "bad")
            if st.missing_triggers:
                self.log("  append-only trigger(s) missing: " + ", ".join(st.missing_triggers)
                         + ". Run `python -m agent_ledger init` to restore them.", "warn")
            if not st.ok:
                messagebox.showwarning(TITLE, "Verification found problems. See the Output panel.",
                                       parent=self.root)
        self.run("Verifying chain and anchors", service.get_status, done)

    def push(self):
        def done(res: service.PushResult):
            when = datetime.now().strftime("%H:%M")
            self.last_push = f"{'OK' if res.ok else 'FAILED'} at {when}"
            self.log(res.output, "ok" if res.ok else "bad")
            self.refresh_status_only()
            (messagebox.showinfo if res.ok else messagebox.showerror)(
                TITLE, ("Anchors pushed." if res.ok else "Push failed.") + "\n\n" + res.output[-1500:],
                parent=self.root)
        self.run("Pushing anchors", service.push_anchors, done)

    def refresh_status_only(self):
        self.root.after(50, lambda: self.run("Loading", service.get_status, self.show_status)
                        if not self.busy else None)

    def make_report(self, then=None):
        sid = self.need_selection()
        if not sid:
            return
        narrative = self.narrative.get()

        def done(r: service.ReportResult):
            self.log(f"Report: {r.path}   Chain {'OK' if r.chain_ok else 'BROKEN'}, anchors "
                     f"{'OK' if r.anchors_ok else 'not OK'}, exceptions {r.exceptions}",
                     "ok" if r.exceptions == 0 and r.chain_ok else "warn")
            open_path(r.path)
            if then:
                then(r)
        label = "Writing report" + (" (with AI narrative, this can take minutes)" if narrative else "")
        self.run(label, lambda: service.make_session_report(sid, narrative=narrative), done)

    def sign_off(self):
        sid = self.need_selection()
        if not sid:
            return
        report = service.report_path_for(sid)
        if not report.is_file():
            if messagebox.askyesno(TITLE, "There is no report for this session yet. A sign-off has to "
                                   "point at the report you read.\n\nMake the report now?", parent=self.root):
                self.make_report(then=lambda r: SignoffDialog(self, sid, r.path))
            return
        SignoffDialog(self, sid, report)

    def open_reports(self):
        service.REPORTS_DIR.mkdir(parents=True, exist_ok=True)
        open_path(service.REPORTS_DIR)


class SignoffDialog:
    """Reviewer name, conclusion and notes; records the sign-off in a thread."""

    def __init__(self, app: App, session_id: str, report: Path):
        self.app, self.sid, self.report = app, session_id, report
        self.labels = {label: key for key, label in CONCLUSIONS.items()}
        w = self.win = tk.Toplevel(app.root)
        w.title("Sign off")
        w.transient(app.root)
        w.resizable(False, False)
        f = ttk.Frame(w, padding=14)
        f.pack(fill="both", expand=True)

        ttk.Label(f, text=f"Session: {session_id}", style="Key.TLabel").grid(row=0, column=0, columnspan=3, sticky="w")
        ttk.Label(f, text=f"The sign-off is bound to this report file: {report.name}\n"
                          "Read it first. It is refused if the session changed after the report was made.",
                  foreground=GREY, justify="left").grid(row=1, column=0, columnspan=2, sticky="w", pady=(2, 10))
        ttk.Button(f, text="Open report", command=lambda: open_path(report)).grid(row=1, column=2, sticky="e")

        ttk.Label(f, text="Reviewer name").grid(row=2, column=0, sticky="w")
        self.reviewer = ttk.Entry(f, width=40)
        self.reviewer.insert(0, app.last_reviewer)
        self.reviewer.grid(row=2, column=1, columnspan=2, sticky="we", pady=3)

        ttk.Label(f, text="Conclusion").grid(row=3, column=0, sticky="w")
        self.conclusion = ttk.Combobox(f, values=list(self.labels), state="readonly", width=37)
        self.conclusion.grid(row=3, column=1, columnspan=2, sticky="we", pady=3)

        ttk.Label(f, text="Notes").grid(row=4, column=0, sticky="nw", pady=3)
        self.notes = tk.Text(f, width=52, height=6, wrap="word", font=("Segoe UI", 9))
        self.notes.grid(row=4, column=1, columnspan=2, sticky="we", pady=3)

        bf = ttk.Frame(f)
        bf.grid(row=5, column=0, columnspan=3, sticky="e", pady=(10, 0))
        self.ok_btn = ttk.Button(bf, text="Sign off", command=self.submit)
        self.ok_btn.pack(side="left", padx=(0, 6))
        ttk.Button(bf, text="Cancel", command=w.destroy).pack(side="left")

        w.bind("<Escape>", lambda _e: w.destroy())
        w.grab_set()
        self.reviewer.focus_set()

    def submit(self):
        reviewer = self.reviewer.get().strip()
        label = self.conclusion.get()
        notes = self.notes.get("1.0", "end").strip()
        if not reviewer:
            messagebox.showwarning("Sign off", "Enter the reviewer's name.", parent=self.win)
            return
        if label not in self.labels:
            messagebox.showwarning("Sign off", "Choose a conclusion.", parent=self.win)
            return
        conclusion = self.labels[label]
        app = self.app
        app.last_reviewer = reviewer
        self.ok_btn.state(["disabled"])

        def done(r: service.SignoffResult):
            self.win.destroy()
            app.log(f"Sign-off recorded: seq {r.seq}, {r.conclusion_label} by {r.reviewer}, "
                    f"report sha256 {r.report_sha256[:16]}", "ok")
            if r.warning:
                app.log("  " + r.warning, "warn")
            again = messagebox.askyesno(
                TITLE, f"Sign-off recorded at seq {r.seq}.\n"
                       + (f"\n{r.warning}\n" if r.warning else "")
                       + "\nMake the report again so it shows the sign-off?", parent=app.root)
            if again:
                app.make_report(then=lambda _r: app.refresh())
            else:
                app.refresh()

        def failed(e: BaseException):
            e = str(e).replace(" (or pass --force)", "")   # the app has no force option
            if self.win.winfo_exists():
                self.ok_btn.state(["!disabled"])
            app.log(f"Sign-off not recorded: {e}", "bad")
            messagebox.showerror("Sign off", f"Sign-off not recorded:\n\n{e}",
                                 parent=self.win if self.win.winfo_exists() else app.root)

        app.run("Recording sign-off",
                lambda: service.sign_off(self.sid, reviewer, conclusion, notes, self.report), done, failed)


def main() -> None:
    try:   # sharp text on high-DPI screens
        import ctypes
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass
    try:
        root = tk.Tk()
        App(root)
        root.mainloop()
    except Exception as e:   # no console under pythonw: say what happened, then exit
        log_error("startup", e)
        try:
            messagebox.showerror(TITLE, f"The app could not start:\n\n{e}")
        except Exception:
            pass


if __name__ == "__main__":
    main()
