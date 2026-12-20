"""Plain-English view of the ledger for the desktop app.

Pure functions that turn statuses, sessions and control results into short,
friendly text. No UI code here, so all of it is tested directly.
"""

from __future__ import annotations

from datetime import datetime, timezone

from .controls import EXCEPTION
from .service import Status

AGENT_NAMES = {
    "claude-code": "Claude Code",
    "claim-verifier": "Claim Verifier",
    "manual": "Maintenance",
    "agent-ledger": "Maintenance",
}

# Plain words for each control: title when it passes, title when it doesn't,
# what the pass means, why an exception matters, and how to count what was checked.
CHECKS = {
    "C1": dict(ok="The log hasn't been changed", bad="Something in the log was changed",
               ok_text="Every entry still matches the seal on the entry before it.",
               bad_text="An entry was edited, removed or reordered after it was written. "
                        "The log can't repair itself. Keep a copy and look at the entries listed below.",
               count=("{n} entry checked across the whole log", "{n} entries checked across the whole log")),
    "C2": dict(ok="Every action has a recorded result", bad="Some actions have no recorded result",
               ok_text="Each action that started also has a record of how it ended.",
               bad_text="An action started but its result was never written down. This happens if the "
                        "agent was stopped mid-action, or if a session is still running.",
               count=("{n} action checked", "{n} actions checked")),
    "C3": dict(ok="Stayed in its folder", bad="Wrote files outside its folder",
               ok_text="Every file it wrote is inside the project folder or an allowed place.",
               bad_text="The agent saved files outside the folder it was working in. Check that each "
                        "one was expected.",
               count=("{n} file written", "{n} files written")),
    "C4": dict(ok="No risky delete or force commands", bad="Ran commands that can delete data or history",
               ok_text="None of its commands match the list of destructive ones.",
               bad_text="These commands can delete files or rewrite history. Check that each one was "
                        "planned and pointed at the right place.",
               count=("{n} command run", "{n} commands run")),
    "C5": dict(ok="Only contacted approved websites", bad="Contacted websites not on the approved list",
               ok_text="Every web address it used is on the approved list.",
               bad_text="The agent reached sites that aren't on the approved list. If they are fine, add "
                        "them to allowed_domains in controls.toml.",
               count=("{n} web address", "{n} web addresses")),
    "C6": dict(ok="No passwords or keys in the log", bad="A password or key may be in the log",
               ok_text="Nothing that looks like a password, key or token was left in the log.",
               bad_text="Something shaped like a secret is still stored. The app never shows the value. "
                        "If it is real, change that password or key.",
               count=("{n} entry scanned", "{n} entries scanned")),
}

ACTION_EVENTS = ("file_write", "command", "http_request", "llm_call")   # tool_call is counted via tool_calls


# --- names and times -------------------------------------------------------------

def friendly_agent(agent: str, session_id: str = "") -> str:
    if "maintenance" in session_id.lower():
        return "Maintenance"
    first = (agent or "").split(",")[0].strip()
    if not first:
        return "Unknown agent"
    return AGENT_NAMES.get(first) or first.replace("-", " ").replace("_", " ").title()


def parse_ts(ts: str) -> datetime:
    dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def clock(dt: datetime) -> str:
    h = dt.hour % 12 or 12
    return f"{h}:{dt.minute:02d} {'AM' if dt.hour < 12 else 'PM'}"


def friendly_when(ts: str | None, now: datetime | None = None) -> str:
    """'Today, 9:02 PM', 'Yesterday, 4:15 PM', 'Tuesday, 3:00 PM', 'Dec 3, 2:10 PM' or
    'Dec 3, 2025, 2:10 PM', in the computer's local time."""
    if not ts:
        return ""
    try:
        local = parse_ts(ts).astimezone()
    except ValueError:
        return ts
    now = (now or datetime.now(timezone.utc)).astimezone(local.tzinfo)
    days = (now.date() - local.date()).days
    if days == 0:
        day = "Today"
    elif days == 1:
        day = "Yesterday"
    elif 1 < days < 7:
        day = local.strftime("%A")
    elif local.year == now.year:
        day = f"{local.strftime('%b')} {local.day}"
    else:
        day = f"{local.strftime('%b')} {local.day}, {local.year}"
    return f"{day}, {clock(local)}"


def duration_text(first: str | None, last: str | None) -> str:
    try:
        secs = (parse_ts(last) - parse_ts(first)).total_seconds()
    except (TypeError, ValueError, AttributeError):
        return ""
    if secs < 60:
        return "under a minute"
    mins = round(secs / 60)
    if mins < 60:
        return f"{mins} min"
    return f"{mins // 60} h {mins % 60} min" if mins % 60 else f"{mins // 60} h"


def duration_short(first: str | None, last: str | None) -> str:
    d = duration_text(first, last)
    return "<1 min" if d == "under a minute" else d


def plural(n: int, word: str, many: str | None = None) -> str:
    return f"{n} {word if n == 1 else (many or word + 's')}"


# --- home status card ---------------------------------------------------------------

UNANCHORED_GRACE_MINUTES = 60   # a running session is anchored at SessionEnd; past this, say so


def minutes_since(ts: str | None, now: datetime | None = None) -> float | None:
    if not ts:
        return None
    try:
        return ((now or datetime.now(timezone.utc)) - parse_ts(ts)).total_seconds() / 60
    except (ValueError, TypeError):
        return None


def home_state(st: Status, now: datetime | None = None) -> dict:
    """The one status card: level (green/amber/red), title, a sentence, and the one fix."""
    behind = max(0, st.head_seq - (st.last_anchor_seq or 0)) if st.last_anchor_seq is not None else st.head_seq
    waiting = minutes_since(st.unanchored_since, now) if behind else None
    if not st.chain_ok:
        where = f" The first problem is at entry {st.first_broken_seq}." if st.first_broken_seq else ""
        s = dict(level="red", title="Something changed in the log",
                 message="An entry was edited, removed or reordered after it was written." + where
                         + " Keep a copy of the log and look at Details.",
                 action=dict(id="verify", label="Check again"))
    elif st.last_anchor_seq is None:
        s = dict(level="amber", title="No anchors saved yet",
                 message="Anchors are fingerprints of the log kept in a separate git repo. They prove "
                         "the log wasn't rebuilt later. One is saved when a Claude Code session ends.",
                 action=dict(id="anchor", label="Save an anchor now"))
    elif not st.anchors_ok:
        s = dict(level="red", title="The log doesn't match its anchors",
                 message="A fingerprint saved earlier no longer matches the log, so it was changed or "
                         "rebuilt after that anchor was saved. See Details.",
                 action=dict(id="verify", label="Check again"))
    elif st.missing_triggers:
        s = dict(level="amber", title="Write protection is off",
                 message="The log still checks out, but the guard that stops entries being edited was "
                         "removed. Turn it back on.",
                 action=dict(id="protect", label="Turn protection on"))
    elif waiting is not None and waiting >= UNANCHORED_GRACE_MINUTES:
        n = plural(behind, "entry", "entries")
        verb, pron = ("isn't", "it") if behind == 1 else ("aren't", "they")
        s = dict(level="amber", title="New activity isn't anchored yet",
                 message=f"{n} since {friendly_when(st.unanchored_since, now)} "
                         f"{verb} covered by an anchor. Until one is saved, "
                         f"{pron} could be deleted from the end of the log without a "
                         "trace. A Claude Code session saves one when it ends.",
                 action=dict(id="anchor", label="Anchor now"))
    elif st.push.state in ("behind", "diverged"):
        s = dict(level="amber", title="GitHub's copy doesn't match this PC",
                 message="The anchors on GitHub have changes this PC doesn't have. That happens if anchors "
                         "were pushed from another computer, or if the GitHub copy was rewritten. Compare "
                         "the two before you push.",
                 action=dict(id="verify", label="Check again"))
    elif st.push.state == "ahead":
        s = dict(level="amber", title="Anchors not pushed yet",
                 message=f"Your log checks out. {plural(st.push.ahead, 'anchor')} "
                         f"{'is' if st.push.ahead == 1 else 'are'} saved on this PC but not copied to "
                         f"GitHub yet. Push {'it' if st.push.ahead == 1 else 'them'} so there's a copy off this machine.",
                 action=dict(id="push", label="Push anchors"))
    elif st.push.state in ("no-upstream", "not-a-repo", "error"):
        s = dict(level="amber", title="Anchors aren't backed up off this PC",
                 message="Your log checks out, but the anchors folder has no GitHub copy set up, so "
                         "they only exist on this machine.",
                 action=dict(id="settings", label="Open Settings"))
    else:
        backed = ("GitHub has its latest anchor (checked just now)." if st.push.remote_checked
                  else "its latest anchor was pushed to GitHub.")
        extra = (f" {plural(behind, 'newer entry', 'newer entries')} will be covered by the next anchor."
                 if behind else "")
        s = dict(level="green", title="Everything checks out",
                 message=f"Nothing in the log has changed since it was written, and {backed}{extra}",
                 action=dict(id="verify", label="Check again"))
    s["details"] = status_details(st, behind)
    return s


def status_details(st: Status, behind: int) -> list[dict]:
    rows = [
        ("Entries in the log", f"{st.count}"),
        ("Latest entry", f"#{st.head_seq}  {st.head_hash[:16]}" if st.head_seq else "none yet"),
        ("Chain check", "OK" if st.chain_ok else f"BROKEN at entry {st.first_broken_seq}"),
        ("Anchor check", ("OK: " if st.anchors_ok else "FAILED: ") + st.anchors_message),
        ("Latest anchor", f"#{st.last_anchor_seq}, {friendly_when(st.last_anchor_at)}"
         if st.last_anchor_seq is not None else "none"),
        ("Entries since that anchor", str(behind) + (f" (oldest {friendly_when(st.unanchored_since)})"
                                                      if behind and st.unanchored_since else "")),
        ("GitHub copy", (st.push.message or st.push.state)
         + (" (checked with GitHub just now)" if st.push.remote_checked
            else " (as this PC last saw it; Check again asks GitHub)")),
        ("Ledger file", str(st.db_path)),
        ("Anchors file", str(st.anchors_path)),
    ]
    rows += [("Problem", p) for p in st.problems[:5]] + [("Anchor problem", f) for f in st.anchor_failures[:5]]
    if st.missing_triggers:
        rows.append(("Write protection missing", ", ".join(st.missing_triggers)))
    return [dict(label=k, value=v) for k, v in rows]


# --- sessions -------------------------------------------------------------------------

def count_actions(session) -> int:
    return len(session.tool_calls) + sum(1 for e, _ in session.generic if e.event_type in ACTION_EVENTS)


def latest_signoff(session) -> dict | None:
    from .audit import signoffs
    s = signoffs(session)
    return s[-1] if s else None


def session_badge(audit) -> dict:
    """Signed off (and nothing new since), Has exceptions, or Needs review."""
    so = latest_signoff(audit.session)
    current = so is not None and int(so.get("report_covers_last_seq", -1)) == audit.last_activity_seq
    if current:
        concl = so.get("conclusion", "")
        tone = {"approved": "green", "approved-with-exceptions": "green", "rejected": "red"}.get(concl, "green")
        return dict(kind="signed", tone=tone, label="Signed off",
                    sub=f"{so.get('conclusion_label', concl)} by {so.get('reviewer', 'reviewer')}")
    sub = "New activity since the last sign-off" if so else ""
    if audit.exception_count:
        return dict(kind="exceptions", tone="amber", label="Has exceptions",
                    sub=sub or plural(audit.exception_count, "exception"))
    return dict(kind="review", tone="blue", label="Needs review", sub=sub or "All checks passed")


def session_card(audit, now: datetime | None = None) -> dict:
    s = audit.session
    acts = s.activity or s.entries
    first, last = (acts[0].ts, acts[-1].ts) if acts else (None, None)
    prompts = sum(1 for e in s.activity if e.event_type == "UserPromptSubmit")
    return dict(id=s.session_id, name=friendly_agent(s.agent, s.session_id), agent=s.agent,
                when=friendly_when(first, now), started=first or "", last=last or "",
                duration=duration_text(first, last), actions=count_actions(s), prompts=prompts,
                exceptions=audit.exception_count, badge=session_badge(audit))


def check_item(r, report_count: str | None = None) -> dict:
    words = CHECKS.get(r.id, {})
    ok = r.result != EXCEPTION
    return dict(id=r.id, ok=ok,
                title=words.get("ok" if ok else "bad", r.name),
                text=words.get("ok_text" if ok else "bad_text", r.objective),
                count=words.get("count", ("{n} checked", "{n} checked"))[r.population != 1].format(n=r.population),
                note=r.note,
                findings=[dict(text=f.detail, entries=list(f.seqs)) for f in r.exceptions])


def session_detail(audit, controls_cfg: dict, report: dict, now: datetime | None = None) -> dict:
    from .audit import signoffs
    from .controls import commands, host_of, network, writes
    s = audit.session
    card = session_card(audit, now)
    hosts = sorted({host_of(u) for _, u, _ in network(s, controls_cfg) if host_of(u)})
    llm = sum(1 for e, _ in s.generic if e.event_type == "llm_call")
    summary = [dict(label="Actions", value=str(card["actions"]))]
    if card["prompts"]:
        summary.append(dict(label="Your requests", value=str(card["prompts"])))
    summary += [dict(label="Files written", value=str(len(writes(s, controls_cfg)))),
                dict(label="Commands", value=str(len(commands(s, controls_cfg)))),
                dict(label="Websites", value=str(len(hosts)))]
    if llm:
        summary.append(dict(label="AI model calls", value=str(llm)))
    summary.append(dict(label="Duration", value=duration_short(card["started"], card["last"]) or "-"))
    checks = [check_item(r) for r in audit.results]
    return dict(card, summary=summary, checks=checks,
                passed=sum(1 for c in checks if c["ok"]), total=len(checks),
                hosts=hosts, cwd=s.cwd or "", report=report,
                signoffs=[dict(reviewer=x.get("reviewer", ""), conclusion=x.get("conclusion_label", ""),
                               notes=x.get("notes", ""), when=friendly_when(x.get("_ts"), now),
                               entry=x.get("_seq")) for x in reversed(signoffs(s))])


# --- a failed push, in plain words -----------------------------------------------------

PUSH_PROBLEMS = [
    ("signin", ("terminal prompts disabled", "could not read username", "authentication failed",
                "invalid username or password", "permission denied (publickey)", "403",
                "logon failed", "credential"),
     "GitHub needs you to sign in again",
     "The app can't show GitHub's sign-in window. Open a terminal in the anchors folder and run "
     "git push once. After you've signed in there, the app can push again."),
    ("rejected", ("rejected", "non-fast-forward", "fetch first"),
     "GitHub has anchors this PC doesn't",
     "Anchors were pushed from somewhere else, or the GitHub copy was changed. Look at the anchors "
     "folder before you push again."),
    ("notfound", ("repository not found", "does not appear to be a git repository"),
     "Couldn't find the GitHub repo",
     "Check the anchors folder's remote address, and that you're signed in to the account that owns it."),
    ("upstream", ("has no upstream branch", "no upstream"),
     "This folder isn't linked to GitHub yet",
     "Open a terminal in the anchors folder and run git push -u origin main once."),
    ("network", ("could not resolve host", "unable to access", "failed to connect", "timed out",
                 "connection was reset", "network is unreachable"),
     "Couldn't reach GitHub",
     "Check your internet connection and try again."),
]


def push_problem(output: str) -> dict:
    """Turn git's push output into a title, a sentence and (when it helps) a terminal button."""
    low = (output or "").lower()
    for kind, needles, title, text in PUSH_PROBLEMS:
        if any(n in low for n in needles):
            return dict(kind=kind, title=title, text=text, terminal=kind in ("signin", "upstream", "rejected"))
    return dict(kind="other", title="The push didn't go through", text="Git reported a problem. "
                "The git output has the details.", terminal=False)


# --- recording health ---------------------------------------------------------------------

QUIET_DAYS = 3
STAGE_WORDS = {
    "hook": "recording an event",
    "auto_anchor": "saving the anchor when a session ended",
    "auto_anchor_commit": "committing that anchor",
}


def stage_words(stage: str) -> str:
    if stage.startswith("wrapper"):
        return "recording from one of your Python agents"
    return STAGE_WORDS.get(stage, "recording")


def recording_card(h: dict, now: datetime | None = None) -> dict:
    """The Home "Recording" card: is the hook actually writing to the log?"""
    now = now or datetime.now(timezone.utc)
    last = {r["agent"]: r for r in h["last"]}
    cc = last.get("claude-code")
    errors, days, hooks = h["errors"], h["days"], h["hooks"]
    quiet = (minutes_since(cc["ts"], now) or 0) / 1440 if cc else None

    rows = [dict(label=friendly_agent(r["agent"], r.get("session") or ""),
                 value=f"Last recorded {friendly_when(r['ts'], now)}") for r in h["last"][:4]]
    if errors:
        latest = errors[-1]
        rows.append(dict(label=f"Problems, last {days} days",
                         value=f"{len(errors)} (latest {friendly_when(latest['ts'], now)}, "
                               f"while {stage_words(latest['stage'])})"))
    else:
        rows.append(dict(label=f"Problems, last {days} days", value="None"))
    rows.append(dict(label="Hooks set up in", value=", ".join(hooks).capitalize() if hooks else "Not found"))

    if not hooks:
        level, title = "warn", ("Claude Code isn't being recorded" if not cc else "Recording may be off")
        message = ("The ledger hooks aren't in this project's or your user Claude Code settings, so new "
                   "Claude Code sessions aren't recorded. If you set them up in another project, you can "
                   "ignore this.")
    elif errors:
        level = "warn"
        title = f"Recording hit {plural(len(errors), 'problem')} in the last {days} days"
        message = (f"The latest was while {stage_words(errors[-1]['stage'])}, "
                   f"{friendly_when(errors[-1]['ts'], now)}. Recording carries on, but that event may be "
                   "missing from the log. The details are in errors.log.")
    elif cc is None:
        level, title = "info", "Nothing recorded from Claude Code yet"
        message = "The hooks are set up. Entries appear here after a Claude Code session in that project."
    elif quiet is not None and quiet >= QUIET_DAYS:
        level, title = "info", "Nothing recorded lately"
        message = (f"Nothing from Claude Code since {friendly_when(cc['ts'], now)}. If you've used Claude "
                   "Code in a project with the hooks set up since then, recording may be off.")
    else:
        level, title = "ok", "Recording is on"
        message = f"Claude Code activity is being written to the log. Last entry {friendly_when(cc['ts'], now)}."
    return dict(level=level, title=title, message=message, rows=rows, errors=len(errors),
                action=dict(id="errors", label="Open errors.log") if errors else None)
