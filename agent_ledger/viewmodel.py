"""Plain-English view of the ledger for the desktop app.

Pure functions that turn statuses, sessions and control results into short,
friendly text. No UI code here, so all of it is tested directly.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone

from .advisor import card_advice, session_advice
from .config import ROOT
from .controls import EXCEPTION
from .service import ALL_PROJECTS, Status, project_name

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
    return f"{day_label(local, now)}, {clock(local)}"


def day_label(local: datetime, now: datetime | None = None) -> str:
    """'Today', 'Yesterday', a weekday, 'Dec 3' or 'Dec 3, 2025' for a local datetime."""
    now = (now or datetime.now(timezone.utc)).astimezone(local.tzinfo)
    days = (now.date() - local.date()).days
    if days == 0:
        return "Today"
    if days == 1:
        return "Yesterday"
    if 1 < days < 7:
        return local.strftime("%A")
    if local.year == now.year:
        return f"{local.strftime('%b')} {local.day}"
    return f"{local.strftime('%b')} {local.day}, {local.year}"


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
UNPUSHED_REMIND_DAYS = 3        # anchors waiting this long to reach GitHub get a louder title
BACKUP = dict(id="backup", label="Back up now")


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
        s = dict(code="chain", level="red", title="Something changed in the log",
                 message="An entry was edited, removed or reordered after it was written." + where
                         + " Keep a copy of the log and look at Details.",
                 action=dict(id="verify", label="Check again"))
    elif st.last_anchor_seq is None:
        s = dict(code="no_anchor", level="amber", title="No anchors saved yet",
                 message="Anchors are fingerprints of the log kept in a separate git repo. They prove "
                         "the log wasn't rebuilt later. One is saved when a Claude Code session ends.",
                 action=BACKUP)
    elif not st.anchors_ok:
        s = dict(code="anchors", level="red", title="The log doesn't match its anchors",
                 message="A fingerprint saved earlier no longer matches the log, so it was changed or "
                         "rebuilt after that anchor was saved. See Details.",
                 action=dict(id="verify", label="Check again"))
    elif not st.signatures_ok:
        unsigned = any(f.endswith(": not signed") for f in st.signature_failures)
        retired = any("which was retired after" in f for f in st.signature_failures)
        s = dict(code="signatures", level="red", title="Some entries aren't signed by your key",
                 message=("Entries have carried this PC's signature since #" + str(st.first_signed_seq)
                          + ", but " + ("some newer ones have none. Something without the key wrote them, "
                                        "or the key couldn't be read at the time." if unsigned
                                        else "some newer ones are signed with a key you replaced, so something "
                                             "still has the old key." if retired
                                        else "some signatures don't check out, or come from a key your "
                                             "anchors repo doesn't list.")
                          + " See Details."),
                 action=dict(id="verify", label="Check again"))
    elif not st.reviews_ok:
        self_review = any("their own account ran" in f for f in st.review_failures)
        s = dict(code="reviews", level="red", title="A reviewer sign-off doesn't check out",
                 message=("A reviewer signed off a session their own Windows account ran, and independent "
                          "review is on." if self_review else
                          "A sign-off's reviewer signature is missing, doesn't match, or comes from a key "
                          "that isn't in reviewers.jsonl.") + " See Details.",
                 action=dict(id="verify", label="Check again"))
    elif not st.timestamps_ok:
        s = dict(code="timestamps", level="red", title="A trusted timestamp doesn't check out",
                 message="A timestamp kept with your anchors no longer matches the log, or its signature "
                         "doesn't check out. The log or the timestamp was changed after it was made. See Details.",
                 action=dict(id="verify", label="Check again"))
    elif st.missing_triggers:
        s = dict(code="protect", level="amber", title="Write protection is off",
                 message="The log still checks out, but the guard that stops entries being edited was "
                         "removed. Turn it back on.",
                 action=dict(id="protect", label="Turn protection on"))
    elif waiting is not None and waiting >= UNANCHORED_GRACE_MINUTES:
        n = plural(behind, "entry", "entries")
        verb, pron = ("isn't", "it") if behind == 1 else ("aren't", "they")
        s = dict(code="unanchored", level="amber", title="New activity isn't anchored yet",
                 message=f"{n} since {friendly_when(st.unanchored_since, now)} "
                         f"{verb} covered by an anchor. Until one is saved, "
                         f"{pron} could be deleted from the end of the log without a "
                         "trace. A Claude Code session saves one when it ends.",
                 action=BACKUP)
    elif st.push.state in ("behind", "diverged"):
        s = dict(code="push_diverged", level="amber", title="GitHub's copy doesn't match this PC",
                 message="The anchors on GitHub have changes this PC doesn't have. That happens if anchors "
                         "were pushed from another computer, or if the GitHub copy was rewritten. Compare "
                         "the two before you push.",
                 action=dict(id="verify", label="Check again"))
    elif st.push.state == "ahead":
        n, one = plural(st.push.ahead, "anchor"), st.push.ahead == 1
        days = int((minutes_since(st.push.oldest_unpushed, now) or 0) // 1440)
        if days >= UNPUSHED_REMIND_DAYS:
            s = dict(code="push_old", level="amber", title=f"Anchors haven't been backed up for {days} days",
                     message=f"Your log checks out, but {n} saved on this PC since "
                             f"{friendly_when(st.push.oldest_unpushed, now)} {'is' if one else 'are'} still not on "
                             "GitHub. Until then, the only copy is on this machine.",
                     action=BACKUP)
        else:
            s = dict(code="push_ahead", level="amber", title="Anchors not pushed yet",
                     message=f"Your log checks out. {n} {'is' if one else 'are'} saved on this PC but not "
                             f"copied to GitHub yet. Back up now so there's a copy off this machine.",
                     action=BACKUP)
    elif st.push.state in ("no-upstream", "not-a-repo", "error"):
        s = dict(code="no_remote", level="amber", title="Anchors aren't backed up off this PC",
                 message="Your log checks out, but the anchors folder has no GitHub copy set up, so "
                         "they only exist on this machine.",
                 action=dict(id="settings", label="Open Settings"))
    elif st.timestamps_enabled and st.timestamp_count == 0:
        s = dict(code="no_timestamp", level="amber", title="No trusted timestamp yet",
                 message="Your log checks out and is backed up. A trusted timestamp adds proof from an outside "
                         "authority of when the log looked like this, which a rewrite can't fake. Back up now "
                         "gets one.",
                 action=BACKUP)
    elif st.signing_enabled and st.signing_key is None and not st.signatures_on:
        s = dict(code="no_signing", level="amber", title="Entries aren't signed yet",
                 message="Your log checks out. Signing each entry with a key kept on this PC shows which "
                         "entries were written by this recorder, and flags any added some other way.",
                 action=dict(id="signing", label="Turn on signing"))
    elif st.signing_key is not None and not st.signing_key_trusted:
        s = dict(code="key_untrusted", level="amber", title="Your signing key isn't in the anchors repo",
                 message="Entries are signed with a key whose public half isn't listed with your anchors, "
                         "so its signatures can't be checked. Turn on signing again to add it.",
                 action=dict(id="signing", label="Add the key"))
    else:
        backed = ("GitHub has its latest anchor (checked just now)." if st.push.remote_checked
                  else "its latest anchor was pushed to GitHub.")
        extra = (f" {plural(behind, 'newer entry', 'newer entries')} will be covered by the next anchor."
                 if behind else "")
        ts = st.last_timestamp
        stamped = (f" {tsa_name(ts)} has timestamped it." if ts and ts.get("seq") == st.last_anchor_seq else "")
        s = dict(code="ok", level="green", title="Everything checks out",
                 message=f"Nothing in the log has changed since it was written, and {backed}{stamped}{extra}",
                 action=dict(id="verify", label="Check again"))
        if behind:
            s["secondary"] = BACKUP
    s["details"] = status_details(st, behind)
    return s


TSA_NAMES = {"timestamp.digicert.com": "DigiCert", "timestamp.sectigo.com": "Sectigo",
             "freetsa.org": "FreeTSA", "ts.ssl.com": "SSL.com"}


def tsa_name(rec: dict | None) -> str:
    if not rec:
        return ""
    from urllib.parse import urlparse
    h = urlparse(str(rec.get("tsa_url", ""))).hostname or ""
    return TSA_NAMES.get(h) or rec.get("tsa") or h or "A timestamp authority"


def timestamp_line(st: Status) -> str:
    if not st.timestamps_ok:
        return "FAILED: " + st.timestamps_message
    ts = st.last_timestamp
    if not ts:
        return ("none yet. Back up now gets one" if st.timestamps_enabled
                else "turned off in config ([timestamp] enabled = false)")
    line = (f"#{ts['seq']}, {friendly_when(ts.get('gen_time'))}, signed by {tsa_name(ts)}"
            + (f" ({ts['trust_words']})" if ts.get("trust_words") else ""))
    if st.last_anchor_seq is not None and ts["seq"] < st.last_anchor_seq:
        line += ". Newer anchors aren't timestamped yet"
    return line


def review_line(st: Status) -> str:
    if not st.reviews_ok:
        return "FAILED: " + st.reviews_message
    who = (f"{plural(st.reviewers, 'reviewer')} listed" if st.reviewers else "no reviewers listed yet") \
        + ("; independent review is on" if st.review_independent else "")
    if not (st.reviews_signed or st.reviews_unsigned):
        return f"none yet ({who})"
    bits = [f"{st.reviews_signed} signed with a reviewer key"] if st.reviews_signed else []
    if st.reviews_unsigned:
        bits.append(f"{st.reviews_unsigned} without one")
    return ", ".join(bits) + f" ({who})"


def signature_line(st: Status) -> str:
    if not st.signatures_ok:
        return "FAILED: " + st.signatures_message
    key = st.signing_key
    if not st.signatures_on:
        if key:
            return f"key {key['key_id']} is ready; the next entry will be the first signed"
        return "off. Turn on signing in Settings" if st.signing_enabled else "turned off in config ([signing])"
    who = f"key {key['key_id']}" if key else "a key this PC doesn't have"
    older = [k for k in st.signature_keys if not key or k != key["key_id"]]
    if key and older:
        who += f" (before that, {plural(len(older), 'replaced key')})"
    return (f"since #{st.first_signed_seq}, by {who}; {plural(st.signed_count, 'signature')} "
            f"{'checks' if st.signed_count == 1 else 'check'} out")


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
        ("Trusted timestamp", timestamp_line(st)),
        ("Signed entries", signature_line(st)),
        ("Reviewer sign-offs", review_line(st)),
        ("Ledger file", str(st.db_path)),
        ("Anchors file", str(st.anchors_path)),
    ]
    rows += [("Problem", p) for p in st.problems[:5]] + [("Anchor problem", f) for f in st.anchor_failures[:5]]
    rows += [("Timestamp problem", f) for f in st.timestamp_failures[:5]]
    rows += [("Signature problem", f) for f in st.signature_failures[:5]]
    rows += [("Review problem", f) for f in st.review_failures[:5]]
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
        return dict(kind="signed", tone=tone, label="Done",
                    sub=f"{so.get('conclusion_label', concl)} by {so.get('reviewer', 'reviewer')}")
    sub = "New activity since the last sign-off" if so else ""
    if audit.exception_count:
        return dict(kind="exceptions", tone="amber", label="To review",
                    sub=sub or plural(audit.exception_count, "exception"))
    return dict(kind="review", tone="blue", label="To review", sub=sub or "All checks passed")


def session_card(audit, now: datetime | None = None) -> dict:
    s = audit.session
    acts = s.activity or s.entries
    first, last = (acts[0].ts, acts[-1].ts) if acts else (None, None)
    prompts = sum(1 for e in s.activity if e.event_type == "UserPromptSubmit")
    return dict(id=s.session_id, name=friendly_agent(s.agent, s.session_id), agent=s.agent,
                project=project_name(s.cwd),
                when=friendly_when(first, now), started=first or "", last=last or "",
                duration=duration_text(first, last), actions=count_actions(s), prompts=prompts,
                exceptions=audit.exception_count, badge=session_badge(audit),
                advice=card_advice([check_item(r) for r in audit.results if r.result == EXCEPTION]))


def check_item(r, report_count: str | None = None) -> dict:
    words = CHECKS.get(r.id, {})
    ok = r.result != EXCEPTION
    return dict(id=r.id, ok=ok,
                title=words.get("ok" if ok else "bad", r.name),
                text=words.get("ok_text" if ok else "bad_text", r.objective),
                count=words.get("count", ("{n} checked", "{n} checked"))[r.population != 1].format(n=r.population),
                note=r.note,
                findings=[dict(text=f.detail, entries=list(f.seqs)) for f in r.exceptions])


def session_detail(audit, controls_cfg: dict, report: dict, now: datetime | None = None, reviews=None) -> dict:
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
    detail = dict(card, summary=summary, checks=checks,
                passed=sum(1 for c in checks if c["ok"]), total=len(checks),
                hosts=hosts, cwd=s.cwd or "", report=report,
                signoffs=[dict(reviewer=x.get("reviewer", ""), conclusion=x.get("conclusion_label", ""),
                               notes=x.get("notes", ""), when=friendly_when(x.get("_ts"), now),
                               entry=x.get("_seq"), review=(reviews.by_seq.get(x.get("_seq")) if reviews else None))
                          for x in reversed(signoffs(s))])
    detail["advice"] = session_advice(detail)
    return detail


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
    projects = h.get("projects") or []
    if projects:
        rows.append(dict(label="Projects recorded so far", value=", ".join(projects[:6])
                         + (f" and {len(projects) - 6} more" if len(projects) > 6 else "")))
    everywhere = ALL_PROJECTS in hooks

    if not hooks:
        level, title = "warn", ("Claude Code isn't being recorded" if not cc else "Recording may be off")
        message = ("The recorder isn't in your Claude Code settings, so new Claude Code sessions aren't "
                   "written down. If you set it up in another project, you can ignore this.")
    elif errors:
        level = "warn"
        title = f"Recording hit {plural(len(errors), 'problem')} in the last {days} days"
        message = (f"The latest was while {stage_words(errors[-1]['stage'])}, "
                   f"{friendly_when(errors[-1]['ts'], now)}. Recording carries on, but that event may be "
                   "missing from the log. The details are in errors.log.")
    elif not everywhere:
        level, title = "warn", "Only one project is being recorded"
        message = (f"Only Claude Code sessions in the {project_name(str(ROOT))} folder are written down. "
                   "Your other projects aren't.")
    elif cc is None:
        level, title = "info", "Nothing recorded from Claude Code yet"
        message = "Recording is on for all your projects. Entries appear here after your next Claude Code session."
    elif quiet is not None and quiet >= QUIET_DAYS:
        level, title = "info", "Nothing recorded lately"
        message = (f"Nothing from Claude Code since {friendly_when(cc['ts'], now)}. If you've used Claude "
                   "Code since then, recording may be off.")
    else:
        level, title = "ok", "Recording is on for all your projects"
        message = (f"Last entry {friendly_when(cc['ts'], now)}."
                   + (f" Recorded so far: {', '.join(projects[:4])}"
                      + (f" and {len(projects) - 4} more" if len(projects) > 4 else "") + "." if projects else ""))
    return dict(level=level, title=title, message=message, rows=rows, errors=len(errors), everywhere=everywhere,
                action=dict(id="errors", label="Open errors.log") if errors else None)


# --- the session timeline: what happened, in order ------------------------------------------

DETAIL_MAX = 2000
SESSION_SOURCES = {"startup": "New session", "resume": "Resumed", "clear": "After clearing the chat",
                   "compact": "After compacting the chat"}
TOOL_WORDS = {   # tool name -> (kind, title, input keys to show, in order)
    "Bash": ("command", "Ran a command", ("command",)),
    "PowerShell": ("command", "Ran a command", ("command",)),
    "Write": ("file", "Wrote a file", ("file_path",)),
    "Edit": ("file", "Edited a file", ("file_path",)),
    "MultiEdit": ("file", "Edited a file", ("file_path",)),
    "NotebookEdit": ("file", "Edited a notebook", ("notebook_path",)),
    "Read": ("read", "Read a file", ("file_path",)),
    "Glob": ("read", "Looked for files", ("pattern", "path")),
    "Grep": ("read", "Searched in files", ("pattern", "path")),
    "WebFetch": ("web", "Opened a web page", ("url",)),
    "WebSearch": ("web", "Searched the web", ("query",)),
    "Agent": ("agent", "Started a helper agent", ("description", "prompt")),
    "Task": ("agent", "Started a helper agent", ("description", "prompt")),
    "LS": ("read", "Listed a folder", ("path",)),
    "NotebookRead": ("read", "Read a notebook", ("notebook_path",)),
    "BashOutput": ("read", "Checked a background command", ("bash_id",)),
    "KillShell": ("command", "Stopped a background command", ("shell_id",)),
    "KillBash": ("command", "Stopped a background command", ("shell_id",)),
    "TaskStop": ("agent", "Stopped a background task", ("task_id",)),
    "SendMessage": ("agent", "Sent a message to another session", ("to",)),
    "ListAgents": ("agent", "Listed its other sessions", ()),
    "TodoWrite": ("other", "Updated its task list", ()),
    "ToolSearch": ("other", "Loaded more tools", ("query",)),
    "Skill": ("other", "Used a skill", ("skill",)),
    "SlashCommand": ("other", "Ran a slash command", ("command",)),
    "EnterPlanMode": ("other", "Switched to planning", ()),
    "ExitPlanMode": ("reply", "Shared a plan for your approval", ()),
    "AskUserQuestion": ("reply", "Asked you a question", ("questions.0.question",)),
    "SendUserFile": ("reply", "Sent you a file", ("files", "caption")),
    "Monitor": ("other", "Watched for a change", ("description",)),
    "ScheduleWakeup": ("other", "Scheduled its next check", ("reason",)),
}
# MCP tools are named mcp__<server>__<tool>. Some get their own words; the rest name the server.
MCP_TOOLS = {
    "ccd_turn__update_plan": ("other", "Updated its task list", ("intro",)),
    "ccd_turn__wrap_up": ("reply", "Summed up its work", ("recap",)),
    "terminal__run_in_terminal": ("command", "Ran a command in your terminal", ("command",)),
    "terminal__read_terminal": ("read", "Read your terminal", ()),
}
MCP_SERVERS = {"claude-in-chrome": "Claude in Chrome", "Claude_Browser": "the built-in browser",
               "computer-use": "computer use", "claude-artifacts": "Artifacts", "terminal": "the terminal",
               "visualize": "visuals"}
BROWSER_SERVERS = {"claude-in-chrome", "Claude_Browser"}
MCP_DETAIL_KEYS = ("url", "action", "query", "command", "file_path", "path", "title", "name", "description", "text", "prompt")
_CONNECTOR_ID = re.compile(r"^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$", re.IGNORECASE)


def mcp_server_name(server: str) -> str:
    """A readable name for an MCP server id: claude-in-chrome -> Claude in Chrome."""
    if server in MCP_SERVERS:
        return MCP_SERVERS[server]
    if server.startswith("ccd_"):
        return "the Claude app"
    if _CONNECTOR_ID.match(server):
        return "a connector"                       # connectors from claude.ai are named by an id
    name = server.removeprefix("plugin_").replace("_", " ").replace("-", " ").strip()
    return name or "a connector"


def _pick(inp, key: str):
    """inp["a"], or a dotted path such as questions.0.question."""
    v = inp
    for part in key.split("."):
        if isinstance(v, dict):
            v = v.get(part)
        elif isinstance(v, list) and part.isdigit() and int(part) < len(v):
            v = v[int(part)]
        else:
            return None
    return v


def _input_text(v) -> str:
    if isinstance(v, list) and all(isinstance(x, str) for x in v):
        return ", ".join(v)
    return text_of(v)


def text_of(v) -> str:
    """A stored value as display text. Long values were stored as {preview, sha256, length}."""
    if isinstance(v, dict) and "preview" in v:
        return f"{v.get('preview', '')}..."
    if isinstance(v, str):
        return v
    if v is None:
        return ""
    return json.dumps(v, ensure_ascii=False, sort_keys=True)


def clean(v, limit: int = DETAIL_MAX) -> str:
    """Redact again before showing (C6 exists because stored text can still hold a secret)."""
    from .redact import redact_text
    t = redact_text(text_of(v).strip())[0]
    return t if len(t) <= limit else t[:limit] + "..."


def tool_words(name: str, inp: dict) -> tuple[str, str, str]:
    inp = inp if isinstance(inp, dict) else {}
    if name.startswith("mcp__"):
        bits = name.split("__")
        server, tool = (bits[1], "__".join(bits[2:])) if len(bits) > 2 else ("", bits[-1])
        if f"{server}__{tool}" in MCP_TOOLS:
            return _words(*MCP_TOOLS[f"{server}__{tool}"], inp)
        action = tool.replace("_", " ").strip() or "a tool"
        detail = next((_input_text(inp[k]) for k in MCP_DETAIL_KEYS if inp.get(k)), "")
        kind = "web" if server in BROWSER_SERVERS or inp.get("url") else "other"
        return kind, f"Used {mcp_server_name(server)}: {action}", detail
    if name in TOOL_WORDS:
        return _words(*TOOL_WORDS[name], inp)
    url = next((text_of(v) for k, v in inp.items() if k.lower().endswith("url") and v), "")
    return ("web" if url else "other"), f"Used {name or 'a tool'}", url


def _words(kind: str, title: str, keys: tuple, inp: dict) -> tuple[str, str, str]:
    parts = [_input_text(v) for v in (_pick(inp, k) for k in keys) if v]
    return kind, title, "  ".join(parts if kind == "read" else parts[:1])


def session_timeline(audit, now: datetime | None = None) -> list[dict]:
    """Every event in the session, oldest first, in plain words. Tool calls are one item
    (start + result), and items an exception points at carry that check's title."""
    from .controls import FAIL, POST, PRE
    s = audit.session
    flagged: dict[int, list[str]] = {}
    for r in audit.results:
        if r.result == EXCEPTION:
            title = CHECKS.get(r.id, {}).get("bad", r.name)
            for f in r.exceptions:
                for q in f.seqs:
                    if title not in flagged.setdefault(q, []):
                        flagged[q].append(title)
    by_seq = {e.seq: e for e in s.entries}
    calls = {}
    for tc in s.tool_calls:
        for q in tc.seqs:
            calls[q] = tc

    items, done = [], set()
    for e in s.entries:
        if e.seq in done:
            continue
        p = s.payloads.get(e.seq, {})
        item = dict(seq=e.seq, seqs=[e.seq], ts=e.ts, kind="other", title="", detail="", mono=False,
                    outcome=None)
        tc = calls.get(e.seq)
        if tc is not None and (e.event_type in (PRE, POST, FAIL) or e.event_type == "tool_call"):
            done.update(tc.seqs)
            first = by_seq[min(tc.seqs)]
            kind, title, detail = tool_words(tc.name, tc.input)
            item.update(seq=first.seq, seqs=tc.seqs, ts=first.ts, kind=kind, title=title,
                        detail=clean(detail), mono=kind in ("command", "file", "read", "web"))
            post = s.payloads.get(tc.post_seq, {}) if tc.post_seq else {}
            ms = post.get("duration_ms") if isinstance(post.get("duration_ms"), (int, float)) else None
            took = (f"{ms / 1000:.1f} s" if ms >= 1000 else f"{int(ms)} ms") if ms is not None else ""
            if tc.outcome == "completed":
                item["outcome"] = dict(state="ok", text=took or "Done")
            elif tc.outcome == "failed":
                err = post.get("error") or post.get("message") or ("Stopped by you" if post.get("is_interrupt") else "")
                item["outcome"] = dict(state="failed", text="Failed", error=clean(err, 400))
            elif tc.outcome == "missing":
                item["outcome"] = dict(state="missing", text="No result recorded")
            else:
                item["outcome"] = dict(state="missing", text="Result without a start")
        elif e.event_type == "UserPromptSubmit":
            item.update(kind="prompt", title="You asked", detail=clean(p.get("prompt")))
        elif e.event_type == "SessionStart":
            src = str(p.get("source") or "")
            item.update(kind="session", title="Session started", detail=SESSION_SOURCES.get(src, src))
        elif e.event_type == "session_start":
            item.update(kind="session", title="Session started", detail="")
        elif e.event_type == "session_end":
            st = text_of(p.get("status"))
            item.update(kind="session", title="Session ended", detail="" if st in ("", "ok") else clean(st, 200))
            if p.get("error"):
                item["outcome"] = dict(state="failed", text="Ended with an error", error=clean(p.get("error"), 400))
        elif e.event_type == "SessionEnd":
            item.update(kind="session", title="Session ended", detail=clean(p.get("reason"), 200))
        elif e.event_type == "Stop":
            item.update(kind="reply", title="Finished replying", detail=clean(p.get("last_assistant_message"), 600))
        elif e.event_type == "llm_call":
            usage = p.get("usage") if isinstance(p.get("usage"), dict) else {}
            tok = usage.get("total_tokens") or ((usage.get("prompt_tokens") or 0) + (usage.get("completion_tokens") or 0))
            bits = [text_of(p.get("model"))] + ([f"{tok} tokens"] if tok else []) + \
                   ([f"{int(p['latency_ms'])} ms"] if isinstance(p.get("latency_ms"), (int, float)) else [])
            item.update(kind="model", title="Asked an AI model", detail=clean(" · ".join(b for b in bits if b)))
            if p.get("error") or p.get("status") == "error":
                item["outcome"] = dict(state="failed", text="Failed", error=clean(p.get("error"), 400))
        elif e.event_type == "command":
            item.update(kind="command", title="Ran a command", detail=clean(p.get("command")), mono=True)
        elif e.event_type == "file_write":
            item.update(kind="file", title="Wrote a file", detail=clean(p.get("path")), mono=True)
        elif e.event_type == "http_request":
            item.update(kind="web", title="Contacted a website",
                        detail=clean(f"{text_of(p.get('method'))} {text_of(p.get('url'))}".strip()), mono=True)
        elif e.event_type == "signoff":
            item.update(kind="review", title="Signed off",
                        detail=clean(f"{p.get('conclusion_label') or p.get('conclusion', '')} by {p.get('reviewer', '')}", 300))
        elif e.event_type in ("correction_note", "note"):
            item.update(kind="review", title="Note added", detail=clean(p.get("note") or p.get("text") or p, 600))
        else:
            item.update(title=e.event_type.replace("_", " ").capitalize(), detail="")
        item["flags"] = sorted({t for q in item["seqs"] for t in flagged.get(q, [])})
        try:
            local = parse_ts(item["ts"]).astimezone()
            item["time"], item["day"] = clock(local), day_label(local, now)
        except ValueError:
            item["time"], item["day"] = "", ""
        items.append(item)
    items.sort(key=lambda i: i["seq"])
    return items


# --- Back up now: what happened, in one toast ----------------------------------------------

def backup_summary(r) -> dict:
    """kind (success/info/error), title, text, and whether Settings is the next step."""
    out = _backup_summary(r)
    if getattr(r, "timestamp", None):
        out["text"] += f" {tsa_name(r.timestamp)} timestamped it."
    elif getattr(r, "timestamp_error", ""):
        out["text"] += " No timestamp authority answered, so it has no trusted timestamp yet. The next Back up now tries again."
    return out


def _backup_summary(r) -> dict:
    saved = (f"An anchor for entry #{r.anchor_seq} was saved on this PC" if r.anchored
             else "The anchors were committed on this PC" if r.committed else "")
    if r.reason == "push-failed":
        return dict(kind="error", title="Saved, but not copied to GitHub" if saved else "Couldn't copy to GitHub",
                    text=(saved + ". " if saved else "") + "The push didn't go through.", settings=False)
    if r.reason == "" and r.pushed:
        text = (f"Saved an anchor at entry #{r.anchor_seq} and copied it to GitHub." if r.anchored
                else f"Copied {plural(r.pushed_count, 'waiting anchor')} to GitHub.")
        return dict(kind="success", title="Backed up", text=text, settings=False)
    if r.reason == "nothing-to-push":
        return dict(kind="success", title="Already backed up",
                    text="The latest entry is anchored, and that anchor is on GitHub.", settings=False)
    if r.reason in ("behind", "diverged"):
        return dict(kind="info", title="Saved, but not pushed" if saved else "Not pushed",
                    text=(saved + ". " if saved else "") + "GitHub has anchors this PC doesn't, so a push "
                         "would fail. Compare the two first.", settings=False)
    return dict(kind="info", title="Anchor saved on this PC" if r.anchored else "Nothing new to anchor",
                text="It isn't copied to GitHub because the anchors folder isn't linked to GitHub yet. "
                     "Set that up in Settings.", settings=True)
