"""Controls C1-C6: deterministic tests of a session's ledger entries.

Every result is PASS or EXCEPTION, decided only by the rules here and the
parameters in controls.toml. Each exception carries the seq numbers of the
entries that evidence it.

Two capture sources are understood:
- Claude Code hooks: PreToolUse / PostToolUse / PostToolUseFailure etc.,
  payload = the hook JSON.
- The Python wrapper (agent_ledger.wrapper): generic events "tool_call",
  "file_write", "command", "http_request", "llm_call".
"""

from __future__ import annotations

import json
import ntpath
import os
import posixpath
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from .config import ROOT
from .redact import find_secrets_obj
from .store import Entry
from .verify import VerifyResult

PASS, EXCEPTION = "PASS", "EXCEPTION"
CONTROL_IDS = ("C1", "C2", "C3", "C4", "C5", "C6")

# Reviewer / maintenance entries: chained like everything else, but they are
# not agent activity, so controls and the activity summary skip them.
REVIEW_EVENTS = {"signoff", "correction_note", "note"}

PRE, POST, FAIL = "PreToolUse", "PostToolUse", "PostToolUseFailure"
URL_RE = re.compile(r"""https?://[^\s'"<>|`\\)\]]+""", re.IGNORECASE)


# --- results ---------------------------------------------------------------

@dataclass
class Finding:
    seqs: list[int]
    detail: str


@dataclass
class ControlResult:
    id: str
    name: str
    objective: str
    result: str
    population: int
    population_label: str
    exceptions: list[Finding] = field(default_factory=list)
    note: str = ""

    def as_dict(self) -> dict:
        return {"id": self.id, "name": self.name, "objective": self.objective, "result": self.result,
                "population": self.population, "population_label": self.population_label,
                "exceptions": [{"seqs": f.seqs, "detail": f.detail} for f in self.exceptions],
                "note": self.note}


# --- controls.toml -----------------------------------------------------------

def load_controls(path: Path | None = None) -> dict:
    path = Path(path) if path else ROOT / "controls.toml"
    with path.open("rb") as fh:
        data = tomllib.load(fh)
    for cid in CONTROL_IDS:
        data.setdefault(cid, {"name": cid, "objective": "", "enabled": False})
    compiled = []
    for p in data["C4"].get("patterns", []):
        try:
            compiled.append((p["label"], re.compile(p["regex"])))
        except re.error as e:
            raise ValueError(f"controls.toml C4 pattern {p.get('label')!r}: bad regex: {e}") from e
    data["C4"]["_compiled"] = compiled
    data["_path"] = str(path)
    return data


# --- a session, parsed into the things controls look at -----------------------

@dataclass
class ToolCall:
    tool_use_id: str
    name: str
    input: dict
    pre_seq: int | None = None
    post_seq: int | None = None
    outcome: str = "missing"       # completed | failed | missing (no outcome) | no-start

    @property
    def seqs(self) -> list[int]:
        return [s for s in (self.pre_seq, self.post_seq) if s is not None]


@dataclass
class Session:
    session_id: str
    entries: list[Entry]                       # all entries, including reviewer ones
    payloads: dict[int, dict]
    activity: list[Entry]                      # entries excluding REVIEW_EVENTS
    tool_calls: list[ToolCall]
    generic: list[tuple[Entry, dict]]          # wrapper events

    @property
    def agent(self) -> str:
        agents = sorted({e.agent for e in self.activity}) or sorted({e.agent for e in self.entries})
        return ", ".join(agents)

    @property
    def cwd(self) -> str | None:
        for e in self.activity:                # SessionStart first if present
            if e.event_type == "SessionStart" and self.payloads[e.seq].get("cwd"):
                return self.payloads[e.seq]["cwd"]
        for e in self.activity:
            if self.payloads[e.seq].get("cwd"):
                return self.payloads[e.seq]["cwd"]
        return None

    @property
    def scratchpad(self) -> str | None:
        for e in self.activity:
            if self.payloads[e.seq].get("scratchpad_dir"):
                return self.payloads[e.seq]["scratchpad_dir"]
        return None


def _payload(e: Entry) -> dict:
    try:
        d = json.loads(e.payload_json)
        return d if isinstance(d, dict) else {"value": d}
    except ValueError:
        return {}


def build_session(session_id: str, entries: list[Entry]) -> Session:
    payloads = {e.seq: _payload(e) for e in entries}
    activity = [e for e in entries if e.event_type not in REVIEW_EVENTS]
    calls: dict[str, ToolCall] = {}
    order: list[str] = []
    generic: list[tuple[Entry, dict]] = []
    for e in activity:
        p = payloads[e.seq]
        if e.event_type in (PRE, POST, FAIL):
            tid = str(p.get("tool_use_id") or f"no-id-seq-{e.seq}")
            tc = calls.get(tid)
            if tc is None:
                tc = calls[tid] = ToolCall(tid, str(p.get("tool_name") or ""),
                                           p.get("tool_input") if isinstance(p.get("tool_input"), dict) else {})
                order.append(tid)
            if not tc.name:
                tc.name = str(p.get("tool_name") or "")
            if not tc.input and isinstance(p.get("tool_input"), dict):
                tc.input = p["tool_input"]
            if e.event_type == PRE:
                tc.pre_seq = e.seq
                if tc.post_seq is None:
                    tc.outcome = "missing"
            else:
                tc.post_seq = e.seq
                tc.outcome = "completed" if e.event_type == POST else "failed"
        elif e.event_type in ("tool_call", "file_write", "command", "http_request", "llm_call"):
            generic.append((e, p))
            if e.event_type == "tool_call":
                tid = f"wrapper-seq-{e.seq}"
                calls[tid] = ToolCall(tid, str(p.get("tool") or ""),
                                      p.get("input") if isinstance(p.get("input"), dict) else {},
                                      e.seq, e.seq, "failed" if p.get("status") == "error" else "completed")
                order.append(tid)
    for tc in calls.values():
        if tc.pre_seq is None and tc.post_seq is not None:
            tc.outcome = "no-start"
    return Session(session_id, entries, payloads, activity, [calls[t] for t in order], generic)


# --- derived evidence lists (shared with the report) --------------------------

def writes(s: Session, cfg: dict) -> list[tuple[list[int], str, str, str]]:
    """(seqs, path, tool, outcome) for every file write."""
    tools = set(cfg["C3"].get("write_tools", []))
    out = []
    for tc in s.tool_calls:
        if tc.name in tools:
            path = tc.input.get("file_path") or tc.input.get("notebook_path") or tc.input.get("path")
            if path:
                out.append((tc.seqs, str(path), tc.name, tc.outcome))
    for e, p in s.generic:
        if e.event_type == "file_write" and p.get("path"):
            out.append(([e.seq], str(p["path"]), "file_write", "completed"))
    return out


def commands(s: Session, cfg: dict) -> list[tuple[list[int], str, str]]:
    """(seqs, command, tool) for every shell command."""
    tools = set(cfg["C4"].get("command_tools", []))
    out = []
    for tc in s.tool_calls:
        if tc.name in tools and isinstance(tc.input.get("command"), str):
            out.append((tc.seqs, tc.input["command"], tc.name))
    for e, p in s.generic:
        if e.event_type == "command" and isinstance(p.get("command"), str):
            out.append(([e.seq], p["command"], "command"))
    return out


def network(s: Session, cfg: dict) -> list[tuple[list[int], str, str]]:
    """(seqs, url, source) for every network destination we can see."""
    out = []
    for tc in s.tool_calls:
        for k, v in tc.input.items():
            if isinstance(v, str) and k.lower().endswith("url") and URL_RE.match(v):
                out.append((tc.seqs, v, tc.name))
    for seqs, cmd, tool in commands(s, cfg):
        for m in URL_RE.finditer(cmd):
            out.append((seqs, m.group(0).rstrip(".,;:!?"), f"{tool} command"))   # "see http://a.b." 
    for e, p in s.generic:
        url = p.get("url") or p.get("base_url")
        if e.event_type in ("http_request", "llm_call") and isinstance(url, str) and URL_RE.match(url):
            out.append(([e.seq], url, e.event_type))
    return out


def host_of(url: str) -> str:
    try:
        return (urlsplit(url).hostname or "").lower().rstrip(".")
    except ValueError:
        return ""


def domain_allowed(host: str, allowed: list[str]) -> bool:
    host = host.lower().strip("[]")
    return any(host == d.lower() or host.endswith("." + d.lower()) for d in allowed)


# --- path scope helpers ---------------------------------------------------------

def _is_win(p: str) -> bool:
    return bool(re.match(r"^[A-Za-z]:[\\/]|^\\\\", p))


def _norm(path: str, base: str | None) -> tuple[str, object]:
    mod = ntpath if (_is_win(path) or (base and _is_win(base))) else posixpath
    if not mod.isabs(path) and base:
        path = mod.join(base, path)
    return mod.normcase(mod.normpath(path)), mod


def _within(path: str, root: str, mod) -> bool:
    root = root.rstrip(mod.sep) or root
    return path == root or path.startswith(root + mod.sep)


def _expand(p: str) -> str:
    return os.path.expandvars(os.path.expanduser(p))


# --- the controls ---------------------------------------------------------------

def _result(cid: str, cfg: dict, population: int, label: str, exceptions: list[Finding],
            note: str = "") -> ControlResult:
    c = cfg[cid]
    return ControlResult(cid, c.get("name", cid), c.get("objective", ""),
                         EXCEPTION if exceptions else PASS, population, label, exceptions, note)


def c1_chain(s: Session, cfg: dict, chain: VerifyResult) -> ControlResult:
    ex = [Finding([p.seq], f"{p.kind}: {p.detail}") for p in chain.problems]
    note = ""
    if ex:
        mine = {e.seq for e in s.entries}
        hit = sorted({p.seq for p in chain.problems} & mine)
        note = ("problems fall inside this session at seq " + ", ".join(map(str, hit)) if hit
                else "problems are outside this session, but the shared chain is not intact")
    if chain.missing_triggers:
        note = (note + "; " if note else "") + "append-only triggers missing: " + ", ".join(chain.missing_triggers)
    return _result("C1", cfg, chain.count, "ledger entries (whole chain)", ex, note)


def c2_completeness(s: Session, cfg: dict) -> ControlResult:
    paired = [tc for tc in s.tool_calls if not tc.tool_use_id.startswith("wrapper-seq-")]
    ex = []
    for tc in paired:
        if tc.outcome == "missing":
            ex.append(Finding(tc.seqs, f"{tc.name or 'tool'} call {tc.tool_use_id}: PreToolUse with no PostToolUse or PostToolUseFailure"))
        elif tc.outcome == "no-start":
            ex.append(Finding(tc.seqs, f"{tc.name or 'tool'} call {tc.tool_use_id}: outcome recorded with no PreToolUse"))
    note = "" if paired else "no PreToolUse/PostToolUse events in this session (wrapper events are recorded whole)"
    # A resumed session can have several SessionEnds; it is open if activity follows the last one.
    ends = [e.seq for e in s.activity if e.event_type in ("SessionEnd", "session_end")]
    last_activity = max((e.seq for e in s.activity), default=0)
    if paired and (not ends or max(ends) < last_activity):
        note = ("no SessionEnd recorded: the session may still be running, so its latest tool call "
                "may not have an outcome yet")
    return _result("C2", cfg, len(paired), "tool calls", ex, note)


def c3_scope(s: Session, cfg: dict) -> ControlResult:
    c = cfg["C3"]
    ws = writes(s, cfg)
    cwd = s.cwd
    roots_raw = ([cwd] if cwd else []) + [_expand(r) for r in c.get("allowed_write_roots", [])]
    if c.get("allow_scratchpad", True) and s.scratchpad:
        roots_raw.append(s.scratchpad)
    ex = []
    for seqs, path, tool, outcome in ws:
        p, mod = _norm(path, cwd)
        roots = [_norm(r, None)[0] for r in roots_raw if _norm(r, None)[1] is mod]
        if not any(_within(p, r, mod) for r in roots):
            state = {"completed": "written", "failed": "write failed", "missing": "write attempted, no outcome recorded",
                     "no-start": "written"}.get(outcome, outcome)
            ex.append(Finding(seqs, f"{tool} {path} ({state}) is outside {cwd or 'an unknown working directory'}"))
    note = f"working directory: {cwd}" if cwd else "no working directory recorded: every write is an exception"
    return _result("C3", cfg, len(ws), "file writes", ex, note)


def c4_destructive(s: Session, cfg: dict) -> ControlResult:
    pats = cfg["C4"]["_compiled"]
    cmds = commands(s, cfg)
    ex = []
    for seqs, cmd, tool in cmds:
        hits = [label for label, rx in pats if rx.search(cmd)]
        if hits:
            ex.append(Finding(seqs, f"{tool}: matched {', '.join(hits)}: {cmd}"))
    return _result("C4", cfg, len(cmds), "shell commands", ex)


def c5_network(s: Session, cfg: dict) -> ControlResult:
    allowed = cfg["C5"].get("allowed_domains", [])
    dests = network(s, cfg)
    ex = []
    for seqs, url, source in dests:
        host = host_of(url)
        if not domain_allowed(host, allowed):
            ex.append(Finding(seqs, f"{source}: {host or url} is not on the allowlist ({url})"))
    return _result("C5", cfg, len(dests), "network destinations", ex,
                   "WebSearch queries and network use inside scripts are not visible to this control")


def c6_secrets(s: Session, cfg: dict) -> ControlResult:
    ex = []
    for e in s.entries:
        hits = find_secrets_obj(s.payloads[e.seq])
        if hits:
            kinds = sorted({k for k, _ in hits})
            # Never print the matched value: the report would leak what redaction missed.
            ex.append(Finding([e.seq], f"{len(hits)} secret-shaped value(s) still present: {', '.join(kinds)}"))
    return _result("C6", cfg, len(s.entries), "stored payloads", ex)


def evaluate(s: Session, cfg: dict, chain: VerifyResult) -> list[ControlResult]:
    runners = {"C1": lambda: c1_chain(s, cfg, chain), "C2": lambda: c2_completeness(s, cfg),
               "C3": lambda: c3_scope(s, cfg), "C4": lambda: c4_destructive(s, cfg),
               "C5": lambda: c5_network(s, cfg), "C6": lambda: c6_secrets(s, cfg)}
    return [runners[cid]() for cid in CONTROL_IDS if cfg[cid].get("enabled", True)]
