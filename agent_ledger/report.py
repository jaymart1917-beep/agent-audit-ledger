"""Markdown audit report for one session (or every session since a date)."""

from __future__ import annotations

import json
import re
from collections import Counter
from pathlib import Path

from . import __version__
from .anchor import last_anchor
from .audit import CONCLUSIONS, SessionAudit, signoffs
from .canonical import sha256_hex, utc_now
from .controls import EXCEPTION, commands, host_of, network, writes
from .verify import AnchorCheck, VerifyResult

MAX_ROWS = 200


# --- markdown helpers -----------------------------------------------------------

def code(s: str, limit: int = 160) -> str:
    """One-line inline code span that is safe inside a table cell."""
    s = str(s).replace("\r\n", "\n").replace("\r", "\n").replace("\n", " \\n ")
    if len(s) > limit:
        s = s[: limit - 3] + "..."
    s = s.replace("|", "\\|")
    run = max((len(m) for m in re.findall(r"`+", s)), default=0)
    fence = "`" * (run + 1)
    pad = " " if s.startswith("`") or s.endswith("`") or not s else ""
    return f"{fence}{pad}{s}{pad}{fence}"


def text(s: str) -> str:
    return str(s).replace("|", "\\|").replace("\n", " ")


def seqs(xs: list[int]) -> str:
    return ", ".join(str(x) for x in xs) if xs else "-"


def _table(head: list[str], rows: list[list[str]]) -> list[str]:
    out = ["| " + " | ".join(head) + " |", "|" + "|".join("---" for _ in head) + "|"]
    out += ["| " + " | ".join(r) + " |" for r in rows]
    return out


# --- sections --------------------------------------------------------------------

def _period(a: SessionAudit) -> tuple[str, str]:
    """First and last agent activity (reviewer entries such as sign-offs excluded)."""
    ents = a.session.activity or a.session.entries
    return (ents[0].ts, ents[-1].ts) if ents else ("-", "-")


def _anchor_status(anchor_check: AnchorCheck | None, anchors_path: Path, last_seq: int) -> str:
    if anchor_check is None:
        return "not checked"
    last = last_anchor(anchors_path)
    if not anchor_check.ok:
        return f"FAILED: {anchor_check.message}" + (
            "; " + "; ".join(anchor_check.failures[:3]) if anchor_check.failures else "")
    cover = (f"latest anchor at seq {last['seq']} covers this activity (last seq {last_seq})"
             if last and int(last["seq"]) >= last_seq
             else f"activity after seq {last['seq'] if last else 0} is not anchored yet (last seq {last_seq})")
    return f"OK: {anchor_check.checked} anchor(s) verified; {cover}"


def _timestamp_status(t, last_seq: int) -> str:
    """RFC 3161 timestamps kept with the anchors (see timestamp.py)."""
    if not t.ok:
        return f"FAILED: {t.message}" + ("; " + "; ".join(t.failures[:3]) if t.failures else "")
    if not t.latest:
        return "none yet"
    cover = ("covers this activity" if int(t.latest["seq"]) >= last_seq
             else f"activity after seq {t.latest['seq']} is not timestamped yet")
    return (f"OK: latest at seq {t.latest['seq']} ({cover}), {t.latest['gen_time']} from "
            f"{t.latest_check.tsa}; {t.latest_check.trust_words}")


def _signature_status(s) -> str:
    """Ed25519 signatures on entries (see signing.py)."""
    if not s.enabled:
        return "entries aren't signed"
    if not s.ok:
        return f"FAILED: {s.message}; " + "; ".join(s.failures[:3])
    return f"OK: {s.message}"


def _activity(audits: list[SessionAudit], cfg: dict) -> list[str]:
    lines = ["## Activity summary", ""]
    by_type = Counter(e.event_type for a in audits for e in a.session.activity)
    lines += _table(["Event type", "Count"], [[text(k), str(v)] for k, v in sorted(by_type.items())]) or []
    lines.append("")

    # Prompts / turns / model (Claude Code)
    cc = [(a, e) for a in audits for e in a.session.activity if e.agent == "claude-code"]
    prompts = sum(1 for _, e in cc if e.event_type == "UserPromptSubmit")
    models = sorted({str(a.session.payloads[e.seq].get("model")) for a, e in cc
                     if a.session.payloads[e.seq].get("model")})
    tool_counts = Counter(tc.name for a in audits for tc in a.session.tool_calls)
    if tool_counts:
        lines += ["**Tool calls by tool**", ""]
        lines += _table(["Tool", "Calls"], [[code(k or "(unnamed)"), str(v)] for k, v in tool_counts.most_common()])
        lines.append("")

    # Files
    ws = [(a, w) for a in audits for w in writes(a.session, cfg)]
    lines += [f"**Files written or edited** ({len(ws)})", ""]
    if ws:
        multi = len(audits) > 1
        head = (["Session"] if multi else []) + ["Seq", "Tool", "Path", "Outcome"]
        rows = [([code(a.session.session_id[:8])] if multi else []) + [seqs(w[0]), code(w[2]), code(w[1]), w[3]]
                for a, w in ws[:MAX_ROWS]]
        lines += _table(head, rows)
        if len(ws) > MAX_ROWS:
            lines.append(f"\n_{len(ws) - MAX_ROWS} more not shown; see `export`._")
    else:
        lines.append("None.")
    reads = sorted({str(tc.input.get("file_path")) for a in audits for tc in a.session.tool_calls
                    if tc.name == "Read" and tc.input.get("file_path")})
    lines += ["", f"**Files read:** {len(reads)} distinct" + (": " + ", ".join(code(r, 80) for r in reads[:20]) if reads else ""),
              ""]

    # Commands
    cmds = [(a, c) for a in audits for c in commands(a.session, cfg)]
    lines += [f"**Commands run** ({len(cmds)})", ""]
    if cmds:
        multi = len(audits) > 1
        head = (["Session"] if multi else []) + ["Seq", "Tool", "Command"]
        rows = [([code(a.session.session_id[:8])] if multi else []) + [seqs(c[0]), code(c[2]), code(c[1])]
                for a, c in cmds[:MAX_ROWS]]
        lines += _table(head, rows)
        if len(cmds) > MAX_ROWS:
            lines.append(f"\n_{len(cmds) - MAX_ROWS} more not shown; see `export`._")
    else:
        lines.append("None.")
    lines.append("")

    # Network
    hosts = Counter(host_of(u) or u for a in audits for _, u, _ in network(a.session, cfg))
    lines += [f"**Network destinations** ({sum(hosts.values())} requests, {len(hosts)} hosts)", ""]
    lines += _table(["Host", "Requests"], [[code(h), str(n)] for h, n in hosts.most_common()]) if hosts else ["None seen."]
    lines.append("")

    # LLM calls
    llm = [(a, e) for a in audits for e in a.session.activity if e.event_type == "llm_call"]
    lines += [f"**LLM calls** ({len(llm)})", ""]
    if llm:
        agg: dict[str, list[int]] = {}
        for a, e in llm:
            p = a.session.payloads[e.seq]
            u = p.get("usage") or {}
            row = agg.setdefault(str(p.get("model") or "?"), [0, 0, 0, 0, 0])
            row[0] += 1
            row[1] += int(u.get("prompt_tokens") or 0)
            row[2] += int(u.get("completion_tokens") or 0)
            row[3] += int(p.get("latency_ms") or 0)
            row[4] += 1 if p.get("status") == "error" else 0
        lines += _table(["Model", "Calls", "Prompt tokens", "Completion tokens", "Total latency (s)", "Errors"],
                        [[code(m), str(r[0]), str(r[1]), str(r[2]), f"{r[3] / 1000:.1f}", str(r[4])]
                         for m, r in sorted(agg.items())])
    else:
        lines.append("None recorded by the wrapper.")
    if cc:
        lines += ["", f"Claude Code: {prompts} user prompt(s); model(s): {', '.join(code(m) for m in models) or 'not reported'}. "
                      "Claude Code hooks do not report token usage."]
    lines.append("")
    return lines


def _controls(audits: list[SessionAudit]) -> list[str]:
    multi = len(audits) > 1
    lines = ["## Controls matrix", ""]
    ids = [r.id for r in audits[0].results] if audits else []
    rows = []
    for cid in ids:
        rs = [(a, next(r for r in a.results if r.id == cid)) for a in audits]
        r0 = rs[0][1]
        result = EXCEPTION if any(r.result == EXCEPTION for _, r in rs) else "PASS"
        pop = r0.population if cid == "C1" else sum(r.population for _, r in rs)
        if multi:
            ex = "; ".join(f"{a.session.session_id[:8]}: {seqs(sorted({s for f in r.exceptions for s in f.seqs}))}"
                           for a, r in rs if r.exceptions) or "-"
        else:
            ex = seqs(sorted({s for f in r0.exceptions for s in f.seqs}))
        nex = sum(len(r.exceptions) for _, r in rs)
        rows.append([f"**{cid}** {text(r0.name)}", text(r0.objective), f"{pop} {r0.population_label}",
                     f"**{result}**" + (f" ({nex})" if nex else ""), ex])
    lines += _table(["Control", "Objective", "Population tested", "Result", "Exception seqs"], rows)
    lines.append("")
    return lines


def _exceptions(audits: list[SessionAudit]) -> list[str]:
    multi = len(audits) > 1
    lines = ["## Exceptions detail", ""]
    any_ex = False
    ids = [r.id for r in audits[0].results] if audits else []
    for cid in ids:
        rs = [(a, next(r for r in a.results if r.id == cid)) for a in audits]
        found = [(a, f) for a, r in rs for f in r.exceptions]
        notes = sorted({r.note for _, r in rs if r.note})
        if not found:
            continue
        any_ex = True
        lines += [f"### {cid} {rs[0][1].name}", ""]
        for n in notes:
            lines.append(f"_{text(n)}_  ")
        if notes:
            lines.append("")
        for a, f in found[:MAX_ROWS]:
            where = f"session {code(a.session.session_id[:8])}, " if multi else ""
            lines.append(f"- {where}seq {seqs(f.seqs)}: {code(f.detail, 400)}")
        if len(found) > MAX_ROWS:
            lines.append(f"- _{len(found) - MAX_ROWS} more not shown; run `audit --json`._")
        lines.append("")
    if not any_ex:
        lines += ["No exceptions.", ""]
    return lines


INDEPENDENCE = {"yes": "Yes: the reviewer's Windows account didn't run this session",
                "no": "No: the reviewer's own Windows account ran this session",
                "unknown": "Unknown: the session or the reviewer has no account recorded"}


def _review_rows(so: dict, review_check) -> list[list[str]]:
    if review_check is None:
        return []
    r = review_check.by_seq.get(so["_seq"])
    if r is None:
        return []
    mark = {"signed": "OK: ", "failed": "FAILED: ", "unsigned": ""}[r["state"]]
    rows = [["Reviewer key", text(mark + r["text"])]]
    if r.get("independent"):
        rows.append(["Independent review", text(INDEPENDENCE[r["independent"]])])
    return rows


def _review_status(r) -> str:
    return ("OK: " if r.ok else "FAILED: ") + r.message + ("" if r.ok else "; " + "; ".join(r.failures[:3]))


def _signoff(audits: list[SessionAudit], review_check=None) -> list[str]:
    lines = ["## Reviewer sign-off", ""]
    for a in audits:
        sid = a.session.session_id
        recorded = signoffs(a.session)
        if len(audits) > 1:
            lines += [f"**Session {code(sid)}**", ""]
        if recorded:
            for so in recorded:
                lines += _table(["Field", "Value"], [
                    ["Reviewer", text(so.get("reviewer", ""))],
                    ["Date (UTC)", text(so.get("signed_at", so["_ts"]))],
                    ["Conclusion", f"**{text(so.get('conclusion_label', so.get('conclusion', '')))}**"],
                    ["Notes", text(so.get("notes", "")) or "-"],
                    ["Signed report", f"{code(so.get('report_file', ''))} sha256 {code(so.get('report_sha256', '')[:16])}"],
                    ["Ledger entry", f"seq {so['_seq']}, entry hash {code(so['_entry_hash'][:16])}"],
                    *_review_rows(so, review_check),
                ])
                lines.append("")
        else:
            lines += [
                "- Reviewer: ______________________",
                "- Date: ______________________",
                "- Conclusion: [ ] Approved   [ ] Approved with exceptions   [ ] Rejected",
                "- Notes:",
                "",
                "Record the sign-off in the ledger, so it is chained like everything else:",
                "",
                "```powershell",
                f"python -m agent_ledger signoff --session {sid} "
                f"--conclusion {'approved-with-exceptions' if a.exception_count else 'approved'} --notes \"...\"",
                "```",
                f"Conclusions: {', '.join(CONCLUSIONS)}. A reviewer key (`reviewer add`) signs the sign-off "
                "with your name; without one, add `--reviewer \"Your Name\"`.",
                "",
            ]
    return lines


# --- the report -------------------------------------------------------------------

def build_report(audits: list[SessionAudit], chain: VerifyResult, anchor_check: AnchorCheck | None,
                 anchors_path: Path, controls_cfg: dict, scope: str, title: str,
                 narrative: str | None = None, narrative_model: str = "", timestamp_check=None,
                 signature_check=None, review_check=None) -> str:
    last_seq = max((a.last_activity_seq for a in audits), default=0)
    entry_count = sum(len(a.session.entries) for a in audits)
    activity_count = sum(len(a.session.activity) for a in audits)
    firsts = [_period(a)[0] for a in audits if a.session.entries]
    lasts = [_period(a)[1] for a in audits if a.session.entries]
    # (period = agent activity only; a later sign-off does not stretch it)
    controls_sha = sha256_hex(Path(controls_cfg["_path"]).read_bytes())
    chain_status = (f"OK ({chain.count} entries verified)" if chain.ok
                    else f"BROKEN at seq {chain.first_broken_seq} ({len(chain.problems)} problem(s))")
    marker = (f"<!-- agent-ledger-report v1 scope={scope} covers_last_seq={last_seq} "
              f"head_seq={chain.head_seq} head_hash={chain.head_hash} -->")

    lines = [marker, f"# {title}", ""]
    header = [
        ["Agent", text(", ".join(sorted({a.session.agent for a in audits})) or "-")],
        ["Session" if len(audits) == 1 else "Sessions",
         code(audits[0].session.session_id) if len(audits) == 1 else f"{len(audits)} (listed below)"],
        ["Period covered (UTC)", f"{min(firsts) if firsts else '-'} to {max(lasts) if lasts else '-'}"],
        ["Entries", f"{entry_count}: {activity_count} agent activity (up to seq {last_seq}), "
                    f"{entry_count - activity_count} reviewer/maintenance"],
        ["Ledger head at report time", f"seq {chain.head_seq}, {code(chain.head_hash)}"],
        ["Chain status (C1)", chain_status],
        ["Anchor status", text(_anchor_status(anchor_check, anchors_path, last_seq))],
        *([["Trusted timestamp (RFC 3161)", text(_timestamp_status(timestamp_check, last_seq))]]
          if timestamp_check is not None else []),
        *([["Reviewer sign-offs", text(_review_status(review_check))]]
          if review_check is not None and (review_check.signed or review_check.failures) else []),
        *([["Signed entries (Ed25519)", text(_signature_status(signature_check))]]
          if signature_check is not None else []),
        ["Controls file", f"{code(Path(controls_cfg['_path']).name)} sha256 {code(controls_sha[:16])}"],
        ["Generated", f"{utc_now()} by agent-audit-ledger {__version__}"],
    ]
    lines += _table(["Field", "Value"], header)
    lines.append("")

    if len(audits) > 1:
        lines += ["## Sessions", ""]
        lines += _table(["Session", "Agent", "Period (UTC)", "Entries", "Exceptions"],
                        [[code(a.session.session_id), text(a.session.agent), f"{_period(a)[0][:19]} to {_period(a)[1][:19]}",
                          str(len(a.session.entries)), str(a.exception_count)] for a in audits])
        lines.append("")

    lines += _activity(audits, controls_cfg)
    lines += _controls(audits)
    lines += _exceptions(audits)

    if narrative is not None:
        lines += ["## AI-generated narrative", "",
                  f"> **AI-generated by a local model ({text(narrative_model or 'unknown')}). Not reviewed, and not used "
                  "to decide any control result: PASS/EXCEPTION above come only from the rules in controls.toml.**",
                  ">"]
        lines += [f"> {text(line)}" for line in narrative.strip().splitlines() if line.strip()]
        lines.append("")

    lines += _signoff(audits, review_check)
    lines += ["## How to check this report", "",
              f"Every seq number above is a ledger entry. To re-verify the evidence:",
              "",
              "```powershell",
              "python -m agent_ledger verify --anchors",
              (f"python -m agent_ledger tail --session {audits[0].session.session_id} -n 1000 --json"
               if len(audits) == 1 else "python -m agent_ledger audit --since <date> --json"),
              "```", ""]
    return "\n".join(lines)


# --- narrative (optional, local LLM) -------------------------------------------------

def narrative_facts(audits: list[SessionAudit], chain: VerifyResult, cfg: dict) -> dict:
    """Only aggregate facts go to the model: no payloads, no commands' output."""
    return {
        "sessions": len(audits),
        "agents": sorted({a.session.agent for a in audits}),
        "entries": sum(len(a.session.entries) for a in audits),
        "event_counts": dict(Counter(e.event_type for a in audits for e in a.session.activity)),
        "files_written": len([w for a in audits for w in writes(a.session, cfg)]),
        "commands_run": len([c for a in audits for c in commands(a.session, cfg)]),
        "network_hosts": sorted({host_of(u) for a in audits for _, u, _ in network(a.session, cfg)}),
        "chain_ok": chain.ok,
        "controls": [{"id": r.id, "name": r.name, "result": r.result, "exceptions": [f.detail[:200] for f in r.exceptions][:10]}
                     for a in audits for r in a.results],
    }


def generate_narrative(facts: dict, ledger_cfg) -> tuple[str, str]:
    from .llm import chat, strip_reasoning
    system = ("You summarize audit results for a human reviewer. Write ONE plain-English paragraph of at most "
              "120 words. Use only the facts given. Do not invent details, do not change or second-guess any "
              "control result, and do not recommend approval or rejection.")
    user = "Audit facts (JSON):\n" + json.dumps(facts, indent=1)
    if ledger_cfg.llm_prompt_suffix:
        user += "\n\n" + ledger_cfg.llm_prompt_suffix
    r = chat(ledger_cfg.llm_base_url, [{"role": "system", "content": system}, {"role": "user", "content": user}],
             model=ledger_cfg.llm_model, timeout=ledger_cfg.llm_timeout, max_tokens=600)
    return strip_reasoning(r["content"]), r["model"]


def safe_name(s: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", s)[:80]
