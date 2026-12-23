"""The built-in auditor: reads the checks and the record, and says in plain words what it found
and what to do. Rules only, no AI: the same data always gets the same advice, and it works with
LM Studio switched off. Every word here is for someone who has never audited anything."""
from __future__ import annotations

import re
from pathlib import PureWindowsPath

# ---- Home: the to-do list ------------------------------------------------------------------

# home_state's code -> what the auditor says about it: (title, why, button label or None to keep it)
HOME_WORDS = {
    "chain": ("Someone changed the record",
              "A page of your agents' diary was edited, removed or moved after it was written. The app can't "
              "undo that. Don't delete anything, keep a copy of the ledger file, and look at the details.", None),
    "anchors": ("The record doesn't match its safety copy",
                "The diary on this PC no longer matches a fingerprint saved earlier, so it was changed or rebuilt "
                "afterwards. Don't delete anything, and look at the details.", None),
    "signatures": ("Some pages are missing this PC's stamp",
                   "Something wrote to the diary without the stamp this PC puts on every page. Find out what "
                   "wrote them before you trust them.", None),
    "reviews": ("A sign-off doesn't check out",
                "A reviewer's approval is missing its stamp, has a wrong one, or was made by someone approving "
                "their own work. Look at the details.", None),
    "timestamps": ("A date stamp doesn't check out",
                   "A date stamp from an outside company no longer matches the diary, so one of them was changed. "
                   "Look at the details.", None),
    "protect": ("Turn the lock back on",
                "The diary still checks out, but the lock that stops pages being edited was switched off.", None),
    "no_anchor": ("Make your first safety copy",
                  "A safety copy is a fingerprint of the diary kept somewhere else. Later it proves nobody "
                  "rewrote the diary.", "Make a safety copy"),
    "unanchored": ("Save a safety copy of the newest activity",
                   "The newest pages aren't in a safety copy yet. Until they are, they could be removed "
                   "without anyone noticing.", "Make a safety copy"),
    "push_diverged": ("Your online copy doesn't match this PC",
                      "The safety copy on GitHub has changes this PC doesn't have. Compare the two before you "
                      "send anything.", None),
    "push_old": ("Send your safety copy online",
                 "Your safety copy has only been on this PC for days. If this PC breaks, it's gone.", "Back up now"),
    "push_ahead": ("Send your safety copy online",
                   "Your safety copy is only on this PC. Back it up so there's a copy somewhere else.", "Back up now"),
    "no_remote": ("Set up an online copy",
                  "Your safety copy only lives on this PC. Pick a private GitHub repo for it in Settings.", None),
    "no_timestamp": ("Get a date stamp",
                     "A trusted company stamps the date on your safety copy, so nobody can pretend it was made "
                     "earlier. Backing up gets one.", "Back up now"),
    "no_signing": ("Turn on the stamp (one time)",
                   "Your PC puts a secret stamp on every new page. Pages added any other way stand out.",
                   "Turn on the stamp"),
    "key_untrusted": ("List your stamp in the safety copy",
                      "Pages are stamped, but the safety copy doesn't list the stamp yet, so nobody can check it.",
                      None),
}


def home_advice(state: dict, counts: dict, recording: dict | None = None, reviewer: dict | None = None,
                reviewers: int = 0) -> dict:
    """The auditor's verdict for Home and a short, ordered to-do list. Each to-do has one button."""
    todos = []
    code = state.get("code", "ok")
    if code in HOME_WORDS:
        title, why, label = HOME_WORDS[code]
        act = dict(state["action"])
        if label:
            act["label"] = label
        todos.append(dict(id=code, level="red" if state["level"] == "red" else "amber",
                          title=title, why=why, action=dict(kind="fix", id=act["id"], label=act["label"])))
    waiting = counts.get("review", 0) + counts.get("exceptions", 0)
    if waiting and state["level"] != "red":
        odd = counts.get("exceptions", 0)
        why = ("Your agents did some work. Open each one, read what the auditor says, and approve it or not."
               + (f" {plural(odd, 'of them has', 'of them have')} something worth a look." if odd else ""))
        todos.append(dict(id="review", level="blue",
                          title=f"Look over {plural(waiting, 'session')} your agents ran", why=why,
                          action=dict(kind="nav", page="sessions", filter="needs", label="Start reviewing")))
    if recording and recording.get("everywhere") is False:
        todos.append(dict(id="record-all", level="amber", title="Record all your projects (one time)",
                          why=f"{recording['title']}. Turn this on and every Claude Code project on this PC is "
                              "written down: your requests, its commands and its file changes. It all stays on "
                              "this PC. Only fingerprints go to GitHub.",
                          action=dict(kind="fix", id="record-all", label="Record all projects")))
    if recording and recording.get("errors"):
        todos.append(dict(id="recording", level="amber", title="Recording may have hit a problem",
                          why="The recorder wrote to its problems file recently. Some actions might be missing "
                              "from the diary.",
                          action=dict(kind="errors", label=(recording.get("action") or {}).get("label", "Open it"))))
    if not reviewer and state["level"] != "red":
        todos.append(dict(id="reviewer", level="setup", title="Add yourself as a reviewer (one time)",
                          why="Then your approvals carry your own stamp, so everyone can tell they were really "
                              "yours." + (f" {plural(reviewers, 'reviewer is', 'reviewers are')} listed already."
                                          if reviewers else ""),
                          action=dict(kind="nav", page="settings", label="Set it up")))
    serious = any(t["level"] == "red" for t in todos)
    if serious:
        mood, headline = "red", "Stop and look: something's wrong with the record."
    elif any(t["level"] in ("amber", "blue") for t in todos):
        n = sum(1 for t in todos if t["level"] != "setup")
        mood, headline = "amber", f"{plural(n, 'thing', 'things')} for you to do. Start at the top."
    else:
        mood, headline = "green", "All good. Your agents' record is safe and nothing needs you right now."
    return dict(mood=mood, headline=headline, todos=todos)


# ---- Sessions: notes on what the agent did --------------------------------------------------

# where a file can make something run by itself, or take over an account
AUTORUN = re.compile(r"\\start menu\\programs\\startup\\|\\system32\\|\\windows\\system|\\\.ssh\\|"
                     r"\\(documents\\(windows)?powershell\\)?microsoft\.powershell_profile\.ps1$|\\\.bashrc$|"
                     r"\\\.profile$|\\\.gitconfig$|\\appdata\\roaming\\microsoft\\windows\\start menu",
                     re.IGNORECASE)
# folders that are made by tools and safe to throw away
GENERATED = re.compile(r"(^|[\s\\/.\"'])(build|dist|out|target|bin|obj|node_modules|__pycache__|\.pytest_cache|"
                       r"\.mypy_cache|\.venv|venv|coverage|\.next|\.cache|tmp|temp)([\\/\s\"']|$)", re.IGNORECASE)
RISKY_DOWNLOAD = re.compile(r"\.(exe|msi|zip|7z|rar|ps1|bat|cmd|vbs|scr|dll|jar)(\?|$)", re.IGNORECASE)
PASTE_SITES = re.compile(r"paste|transfer\.sh|file\.io|ngrok|webhook\.site|requestbin|pipedream", re.IGNORECASE)
SECRET_WORDS = {"email": "an email address", "openai": "an OpenAI key", "anthropic": "an Anthropic key",
                "github": "a GitHub token", "aws": "an AWS key", "slack": "a Slack token", "google": "a Google key",
                "jwt": "a login token", "bearer": "a login token", "pem": "a private key", "password": "a password",
                "token": "a token", "ntfy": "a notification topic"}
TOOL_PLAIN = {"Bash": "a command", "PowerShell": "a command", "Write": "saving a file", "Edit": "changing a file",
              "Read": "reading a file", "WebFetch": "opening a web page", "WebSearch": "a web search",
              "Task": "a helper agent", "Agent": "a helper agent", "NotebookEdit": "changing a notebook"}


def _note(level: str, check: str, title: str, explain: str, advice: str, entries, ex: str = "", kind: str = "") -> dict:
    """kind groups repeats ("delete", "web", ...); ex is the short thing that differs between them."""
    return dict(level=level, check=check, title=title, explain=explain, advice=advice, entries=list(entries),
                kind=kind or title, ex=ex, count=1, examples=[])


# what a group of the same kind of note is called: kind -> title with {n}
GROUP_TITLES = {"unfinished": "{n} actions didn't finish", "nostart": "{n} actions' start wasn't recorded",
                "outside": "It saved {n} files outside its folder", "cleanup": "It cleaned up generated or temporary files {n} times",
                "delete": "It deleted files {n} times", "force": "It overwrote history on GitHub {n} times",
                "git-drop": "It threw away changes in git {n} times", "wipe": "It ran {n} commands that can wipe a disk",
                "db-drop": "It deleted database tables or rows {n} times", "shutdown": "It tried to shut down or restart {n} times",
                "perms": "It changed folder permissions {n} times", "web": "It used {n} websites that aren't on your approved list",
                "email": "{n} email addresses were saved"}


def _group(notes: list[dict]) -> list[dict]:
    """One note per kind of finding: 52 cleanups are one note with examples, not 52 notes."""
    out: dict[tuple, dict] = {}
    for n in notes:
        key = (n["level"], n["kind"])
        if key not in out:
            out[key] = n
            continue
        g = out[key]
        g["count"] += 1
        g["entries"] += n["entries"]
        if g["count"] == 2:
            g["examples"] = [g["ex"]] if g["ex"] else []
        if n["ex"] and n["ex"] not in g["examples"]:
            g["examples"].append(n["ex"])
    for g in out.values():
        if g["count"] > 1:
            g["title"] = GROUP_TITLES.get(g["kind"], g["title"] + " ({n} times)").format(n=g["count"])
            if g["kind"] == "web":
                g["title"] = GROUP_TITLES["web"].format(n=len(g["examples"]) or g["count"])
                g["explain"] = "It opened these addresses, or a command it ran mentioned them."
            else:
                g["explain"] = "For example: " + g["explain"][0].lower() + g["explain"][1:] if g["explain"] else ""
    return list(out.values())


def _around(cmd: str, rule: str, fallback: bool = True) -> str | None:
    """The part of a long command a rule flagged: from the match to the end of that statement.
    If the rule's words aren't in it (it matched an alias), the whole command, or None."""
    low, pos = cmd.lower(), -1
    alts = [a.strip() for a in re.split(r" / | or ", rule) if a.strip()]     # "git reset --hard / git clean -f"
    for probe in [rule, *alts, *(a.split()[0] for a in alts)]:
        if not probe:
            continue
        # prefer where a command starts (not the same words inside quoted text earlier on)
        m = re.search(r"(?:^|[;&|\n(]\s*)(" + re.escape(probe.lower()) + ")", low)
        pos = m.start(1) if m else low.find(probe.lower())
        if pos >= 0:
            break
    if pos < 0:
        return _short(cmd) if fallback else None
    part = re.split(r"\n|\s(?:&&|\|\||;|\|)\s|;\s*", cmd[pos:], maxsplit=1)[0]
    return _short(part.strip(), 80)


def _short(text: str, n: int = 90) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= n else text[: n - 1] + "…"


def _c2(f) -> dict:
    m = re.match(r"(\S+) call ", f["text"])
    tool = m.group(1) if m else ""
    what = TOOL_PLAIN.get(tool) or (f"the {tool} tool" if tool and tool.lower() != "tool" else "an action")
    if "no PreToolUse" in f["text"]:
        return _note("info", "C2", "An action's start wasn't recorded",
                     f"The result of {what} was written down, but not its start.",
                     "This happens when recording was switched on part-way through an action. Nothing to do.",
                     f["entries"], ex=what, kind="nostart")
    return _note("info", "C2", "An action didn't finish",
                 f"It started {what}, but there's no record of how it ended.",
                 "This usually means it was stopped, or the session was closed part-way. Fine if you stopped it.",
                 f["entries"], ex=what, kind="unfinished")


def _c3(f, cwd: str) -> dict:
    m = re.match(r"(\S+) (.+?) \((?:written|[^)]*)\) is outside (.+)$", f["text"])
    path = m.group(2) if m else f["text"]
    name = PureWindowsPath(path).name or path
    if AUTORUN.search(path):
        return _note("serious", "C3", "It put a file where things start by themselves",
                     f"It saved {name} in {path}. Files there can run automatically, for example every time "
                     "Windows starts. That's also how unwanted programs hide.",
                     "Don't approve until you know why. If you didn't ask for it, delete that file and reject.",
                     f["entries"], ex=path, kind="autorun")
    folder = (m.group(3) if m else cwd) or "its project folder"
    return _note("look", "C3", "It saved a file outside its folder",
                 f"It saved {name} in {path}, outside {folder}.",
                 "Fine if you asked for it. If not, check what's in the file.", f["entries"], ex=path, kind="outside")


TEMP_DIR = re.compile(r"[\\/](temp|tmp)[\\/]|\\appdata\\local\\temp\\|scratchpad", re.IGNORECASE)


def _c4(f) -> list[dict]:
    """One note per kind of risk: a command can match several rules ("rm -rf, git push --force"),
    and each is judged on its own, quoting the part of the command that rule caught."""
    m = re.match(r"(\S+): matched (.+?): (.+)$", f["text"], re.DOTALL)
    rules, cmd = ([r.strip() for r in m.group(2).split(", ")], m.group(3)) if m else ([""], f["text"])
    found = {r: _around(cmd, r, fallback=False) for r in rules if r}
    first = next((x for x in found.values() if x), None)
    out, kinds = [], set()
    for rule in rules:
        # a rule that matched an alias (rm for Remove-Item) borrows another rule's quote
        n = _c4_one(rule, cmd, f["entries"], found.get(rule) or first or _short(cmd))
        if n["kind"] not in kinds:
            kinds.add(n["kind"])
            out.append(n)
    return out


def _c4_one(rule: str, cmd: str, entries, shown: str) -> dict:
    # judge by the rule that matched; only an unnamed rule falls back to the command's words
    low = rule.lower() if rule else shown.lower()
    if "push" in low and ("force" in low or " -f" in low):
        return _note("look", "C4", "It overwrote history on GitHub",
                     f"It force-pushed ({shown}). That replaces what's on GitHub with this PC's version.",
                     "Fine if it was your own branch. If others use it, check nobody's work was lost.", entries,
                     ex=shown, kind="force")
    if "reset --hard" in low or "clean -" in low or "checkout --" in low:
        return _note("look", "C4", "It threw away changes in git",
                     f"It ran {shown}, which drops changes that weren't saved in git.",
                     "Check that nothing you wanted was lost.", entries, ex=shown, kind="git-drop")
    if "format" in low or "wipe" in low:
        return _note("serious", "C4", "It ran a command that can wipe a disk",
                     f"It ran {shown}. Commands like this can erase a whole drive.",
                     "Don't approve until you know why. Check that your drives and files are still there.", entries,
                     ex=shown, kind="wipe")
    if "database" in low or "drop" in low or "truncate" in low:
        return _note("look", "C4", "It deleted a database table or its rows",
                     f"It ran {shown}, which removes a table or everything in it.",
                     "Fine for a test database. If it was real data, check you have a backup.", entries,
                     ex=shown, kind="db-drop")
    if "shutdown" in low or "restart" in low:
        return _note("look", "C4", "It tried to shut down or restart the PC",
                     f"It ran {shown}.", "Check that you asked for it.", entries, ex=shown, kind="shutdown")
    if "permission" in low:
        return _note("look", "C4", "It changed permissions on a whole folder",
                     f"It ran {shown}, which changes who can read or change everything in a folder.",
                     "Check the folder is the one you meant. Wrong permissions can lock you out or expose files.",
                     entries, ex=shown, kind="perms")
    # a target held in a variable ($d, %d%) is set earlier in the command, so look at all of it
    target = cmd if re.search(r"[$%]\w", shown) else shown
    if GENERATED.search(target) or TEMP_DIR.search(target):
        where = "a temporary folder" if TEMP_DIR.search(target) else "a folder tools make again by themselves"
        return _note("info", "C4", "It cleaned up generated or temporary files",
                     f"It deleted things with {shown}. That looks like {where}.",
                     "Usually normal tidying. Fine to approve if the target is what you expect.", entries,
                     ex=shown, kind="cleanup")
    return _note("look", "C4", "It deleted files",
                 f"It ran {shown}, which deletes files or folders for good.",
                 "Check that it was planned and pointed at the right place.", entries, ex=shown, kind="delete")


def _c5(f) -> dict:
    m = re.match(r"(.+?): (\S+) is not on the allowlist \((.+)\)$", f["text"])
    how, host, url = (m.group(1), m.group(2), m.group(3)) if m else ("", "", f["text"])
    host = host or "a website"
    if PASTE_SITES.search(host):
        return _note("serious", "C5", f"It used a paste or file-sharing site ({host})",
                     f"It reached {_short(url, 70)}. Sites like this are often used to move data off a computer.",
                     "Find out what it sent or fetched before you approve. Reject if you don't know.", f["entries"],
                     ex=host, kind="paste")
    if RISKY_DOWNLOAD.search(url.split("#")[0]):
        name = url.split("?")[0].rstrip("/").rsplit("/", 1)[-1]
        return _note("serious", "C5", f"It downloaded a program or archive ({name})",
                     f"It fetched {_short(url, 70)} from {host}, which isn't on your approved list. "
                     "Downloaded programs can do anything on your PC.",
                     "Only approve if you trust that site and asked for the download.", f["entries"],
                     ex=url, kind="download")
    if how.endswith(" command"):
        return _note("look", "C5", f"A command mentioned a new website ({host})",
                     f"A command it ran included {_short(url, 70)}. {host} isn't on your list of approved websites, "
                     "and the app can't tell whether the command actually opened it.",
                     "If you trust it, approve, and add it to allowed_domains in controls.toml so it isn't flagged "
                     "again.", f["entries"], ex=host, kind="web")
    return _note("look", "C5", f"It visited a new website ({host})",
                 f"{host} isn't on your list of approved websites.",
                 "If you trust it, approve, and add it to allowed_domains in controls.toml so it isn't flagged again.",
                 f["entries"], ex=host, kind="web")


def _c6(f) -> dict:
    kinds = re.search(r"present: (.+)$", f["text"])
    names = [k.strip() for k in (kinds.group(1).split(",") if kinds else [])]
    if names and all(k == "email" for k in names):
        return _note("info", "C6", "An email address was saved",
                     "An email address ended up in the record. The app never shows it.",
                     "Usually harmless. Nothing to do unless that address is private.", f["entries"], kind="email")
    words = ", ".join(sorted({SECRET_WORDS.get(k, "a secret") for k in names})) or "a secret"
    return _note("serious", "C6", "A password or key may have been saved",
                 f"Something that looks like {words} is in the record. The app never shows it.",
                 "If it's real, change that password or key today. Then approve with exceptions.", f["entries"])


def session_advice(detail: dict) -> dict:
    """The auditor's notes on one session: a verdict, a one-line summary, notes and a suggestion."""
    notes = []
    for c in detail.get("checks", []):
        if c["ok"]:
            continue
        for f in c["findings"]:
            if c["id"] == "C1":
                notes.append(_note("serious", "C1", "The record was changed",
                                   "Part of this session's record was edited or removed after it was written.",
                                   "Don't approve. Keep a copy of the ledger file and find out what happened.",
                                   f["entries"]))
            elif c["id"] == "C2":
                notes.append(_c2(f))
            elif c["id"] == "C3":
                notes.append(_c3(f, detail.get("cwd", "")))
            elif c["id"] == "C4":
                notes.extend(_c4(f))
            elif c["id"] == "C5":
                notes.append(_c5(f))
            elif c["id"] == "C6":
                notes.append(_c6(f))
            else:
                notes.append(_note("look", c["id"], c["title"], f["text"], "Check that this was expected.",
                                   f["entries"]))
    order = {"serious": 0, "look": 1, "info": 2}
    notes = _group(notes)
    notes.sort(key=lambda n: order[n["level"]])
    serious = sum(1 for n in notes if n["level"] == "serious")
    looks = sum(1 for n in notes if n["level"] == "look")
    if any(n["check"] == "C1" for n in notes):
        verdict, headline = "stop", "Don't approve this. Its record was changed."
        suggest = dict(conclusion="rejected", text="Reject it, and find out who changed the record.")
    elif serious:
        verdict = "stop"
        headline = f"Be careful: {plural(serious, 'thing')} here could be harmful."
        suggest = dict(conclusion="rejected",
                       text="Reject it unless you know why it happened. If you do, approve with exceptions "
                            "and say why in the notes.")
    elif notes:
        verdict = "look"
        fine = len(notes) - looks
        headline = (f"Mostly fine. {plural(fine, 'thing')} to glance at." if not looks
                    else f"{plural(looks, 'thing')} to look at before you approve."
                    + (f" {fine} more {'is' if fine == 1 else 'are'} probably fine." if fine else ""))
        suggest = dict(conclusion="approved-with-exceptions",
                       text="If each one was expected, approve with exceptions and say so in the notes.")
    else:
        verdict, headline = "fine", "This session looks fine. It followed every rule."
        suggest = dict(conclusion="approved", text="Nothing odd. You can approve it.")
    return dict(verdict=verdict, headline=headline, summary=session_summary(detail),
                notes=notes, suggest=suggest)


def session_summary(detail: dict) -> str:
    """One plain sentence: who did how much, and how long it took."""
    vals = {s["label"]: s["value"] for s in detail.get("summary", [])}
    parts = []
    for label, word in (("Commands", "command"), ("Files written", "file"), ("Websites", "website")):
        try:
            n = int(vals.get(label, "0"))
        except ValueError:
            continue
        if n:
            parts.append(("ran " if word == "command" else "changed " if word == "file" else "visited ")
                         + plural(n, word))
    did = (", ".join(parts[:-1]) + " and " + parts[-1]) if len(parts) > 1 else (parts[0] if parts else
                                                                                 "didn't change anything")
    asks = vals.get("Your requests")
    asked = f" after {plural(int(asks), 'request')} from you" if asks and asks.isdigit() and asks != "0" else ""
    took = detail.get("duration") or ""
    return f"{detail.get('name', 'The agent')} {did}{asked}" + (f", in {took}." if took else ".")


def card_advice(checks_failed: list[dict]) -> dict:
    """A tiny version for a session card: just the verdict and a few words."""
    a = session_advice(dict(checks=checks_failed))
    looks = sum(1 for n in a["notes"] if n["level"] == "look")
    words = {"fine": "Looks fine", "look": plural(looks, "thing") + " to look at" if looks else "Mostly fine",
             "stop": "Be careful"}
    if a["notes"] and any(n["check"] == "C1" for n in a["notes"]):
        words["stop"] = "Record was changed"
    return dict(verdict=a["verdict"], text=words[a["verdict"]])


def plural(n: int, word: str, many: str | None = None) -> str:
    return f"{n} {word if n == 1 else (many or word + 's')}"
