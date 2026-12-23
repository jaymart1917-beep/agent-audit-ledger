"""CLI: python -m agent_ledger <command>

Commands: init, verify, anchor, record, tail, sessions, audit, report, signoff, export.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .anchor import write_anchor
from .config import load_config
from .store import Ledger, ensure_schema, missing_triggers
from .verify import verify_anchors, verify_chain


def _ledger(args) -> Ledger:
    return Ledger(args.db) if args.db else Ledger()


def cmd_init(args) -> int:
    with _ledger(args) as led:
        restored = missing_triggers(led.conn)
        ensure_schema(led.conn)
        print(f"Ledger: {led.db_path}")
        print(f"Entries: {led.count()}")
        if restored and led.count():
            print(f"Restored missing trigger(s): {', '.join(restored)}")
    return 0


def cmd_verify(args) -> int:
    cfg = load_config()
    anchors_path = Path(args.anchors_file) if args.anchors_file else cfg.anchors_path
    with _ledger(args) as led:
        r = verify_chain(led.conn)
        a = verify_anchors(led.conn, anchors_path) if args.anchors else None
        if args.anchors:
            from .timestamp import verify_timestamps
            t = verify_timestamps(led.conn, anchors_path)
        else:
            t = None
        if args.anchors or args.signatures:
            from .signing import retired_keys, trusted_keys, verify_signatures
            sg = verify_signatures(led.conn, trusted_keys(anchors_path),      # always a full check
                                   retired=retired_keys(anchors_path))
            from .reviewers import registered_reviewers, verify_reviews
            rv = verify_reviews(led.conn, registered_reviewers(anchors_path), cfg.review_independent)
        else:
            sg = rv = None
    ok = r.ok and (a is None or a.ok) and (t is None or t.ok) and (sg is None or sg.ok) and (rv is None or rv.ok)
    if args.json:
        out = {"ok": ok, "chain_ok": r.ok, "count": r.count, "head_seq": r.head_seq,
               "head_hash": r.head_hash, "first_broken_seq": r.first_broken_seq,
               "problems": [p.__dict__ for p in r.problems], "gaps": r.gaps,
               "missing_triggers": r.missing_triggers}
        if a is not None:
            out["anchors"] = {"ok": a.ok, "checked": a.checked, "failures": a.failures,
                              "message": a.message}
        if t is not None:
            out["timestamps"] = {"ok": t.ok, "checked": t.count, "failures": t.failures,
                                 "message": t.message, "latest": t.latest}
        if rv is not None:
            out["reviews"] = {"ok": rv.ok, "signed": rv.signed, "unsigned": rv.unsigned,
                              "failures": list(rv.failures), "message": rv.message}
        if sg is not None:
            out["signatures"] = {"ok": sg.ok, "on": sg.enabled, "first_signed_seq": sg.first_signed,
                                 "signed": sg.signed, "keys": sg.keys, "failures": sg.failures,
                                 "message": sg.message}
        print(json.dumps(out, indent=2))
        return 0 if ok else 1

    print(f"Ledger:  {led.db_path}")
    print(f"Chain:   {'OK' if r.ok else 'BROKEN'}")
    print(f"Entries: {r.count}")
    print(f"Head:    seq {r.head_seq}  {r.head_hash}")
    if not r.ok:
        print(f"First broken seq: {r.first_broken_seq}")
        print("Problems:")
        for p in r.problems:
            print(f"  seq {p.seq}: {p.kind}: {p.detail}")
    print("Gaps:    " + (", ".join(f"{s}" if s == e else f"{s}-{e}" for s, e in r.gaps) or "none"))
    if r.missing_triggers:
        print(f"WARNING: append-only trigger(s) missing: {', '.join(r.missing_triggers)} "
              "(run `init` to restore; the chain check above does not depend on them)")
    if a is not None:
        print(f"Anchors: {'OK' if a.ok else 'FAILED'} - {a.message} ({anchors_path})")
        for f in a.failures:
            print(f"  {f}")
    if t is not None:
        print(f"Timestamps: {'OK' if t.ok else 'FAILED'} - {t.message}")
        for f in t.failures:
            print(f"  {f}")
    if sg is not None:
        print(f"Signatures: {'OK' if sg.ok else 'FAILED'} - {sg.message}")
        for f in sg.failures:
            print(f"  {f}")
    if rv is not None:
        print(f"Reviews: {'OK' if rv.ok else 'FAILED'} - {rv.message}")
        for f in rv.failures:
            print(f"  {f}")
    return 0 if ok else 1


def cmd_hooks(args) -> int:
    """Record every Claude Code project of this account, stop, or say what's recorded now."""
    from . import hooksetup
    from .service import ALL_PROJECTS, hooks_found
    if args.action != "status":
        try:
            r = (hooksetup.install if args.action == "install" else hooksetup.remove)()
        except (OSError, ValueError) as e:
            print(f"Couldn't change the settings: {e}")
            return 1
        print(f"{'Updated' if r['changed'] else 'Nothing to change in'} {r['path']}")
    found = hooks_found()
    print("Recording: " + ("every Claude Code project on this account" if ALL_PROJECTS in found
                           else "only this project" if found else "off"))
    if ALL_PROJECTS in found and "this project" in found:
        print("This project's own settings register the hook too, so its events are recorded twice.")
    if args.action != "status":
        print("Sessions that are already open may need a restart to notice.")
    return 0


def cmd_reviewer(args) -> int:
    """Reviewers: add this Windows account, or list who can sign off."""
    from .config import load_config
    from .reviewers import my_reviewer, registered_reviewers
    cfg = load_config()
    if args.action == "add":
        from .service import add_reviewer
        try:
            r = add_reviewer(args.name or "", cfg)
        except (RuntimeError, ValueError, OSError) as e:
            print(f"Couldn't add the reviewer: {e}")
            return 1
        if r["already"]:
            print(f"This Windows account is already reviewer {r['name']} (key {r['reviewer_id']}).")
        else:
            print(f"Added reviewer {r['name']} with key {r['reviewer_id']}: {r['key_file']}")
            print(f"Listed in: {r['reviewers_file']}. Commit and push it with the anchors (Back up now does it).")
        print("Your sign-offs from this account are now signed with this key.")
        return 0
    me = my_reviewer(cfg.reviewer_key_path, cfg.anchors_path)
    people = registered_reviewers(cfg.anchors_path)
    if not people:
        print("No reviewers yet. Add yourself: python -m agent_ledger reviewer add --name \"Your Name\"")
    for rid, r in people.items():
        print(f"{rid}  {r['name']}  added {r['added_at'][:10]}" + ("  (you)" if me and me["reviewer_id"] == rid else ""))
    print(f"Independent review: {'on' if cfg.review_independent else 'off'} ([review] independent in config.toml)")
    return 0


def cmd_keygen(args) -> int:
    """Create this PC's signing key and trust its public key in the anchors repo."""
    from .service import enable_signing, rotate_signing_key
    if args.rotate:
        try:
            r = rotate_signing_key()
        except (RuntimeError, ValueError, OSError) as e:
            print(f"Couldn't replace the signing key: {e}")
            return 1
        print(f"Replaced signing key {r['old_key_id']} with {r['key_id']}: {r['key_file']}")
        print(f"Key {r['old_key_id']} is retired after seq {r['last_seq']}: its signatures up to there stay valid, "
              "and anything it signs later is flagged.")
        print(f"Recorded in: {r['keys_file']}. Commit and push it with the anchors (Back up now does it).")
        return 0
    try:
        r = enable_signing()
    except (RuntimeError, ValueError, OSError) as e:
        print(f"Couldn't turn on signing: {e}")
        return 1
    print(("Created" if r["created"] else "Reusing") + f" signing key {r['key_id']}: {r['key_file']}")
    print(f"Public key trusted in: {r['keys_file']}")
    print("New entries are signed from now on. Commit and push signing-keys.jsonl with the anchors "
          "(Back up now in the app does it).")
    return 0


def cmd_timestamp(args) -> int:
    """Get an RFC 3161 timestamp for the newest anchor and keep it next to the anchors file."""
    from .anchor import last_anchor
    from .timestamp import last_timestamp, timestamp_anchor
    cfg = load_config()
    anchors_path = Path(args.anchors_file) if args.anchors_file else cfg.anchors_path
    last = last_anchor(anchors_path)
    if not last:
        print("No anchors yet. Run `anchor` first.")
        return 1
    done = last_timestamp(anchors_path)
    if done and done.get("seq") == last["seq"] and not args.again:
        print(f"Already timestamped: seq {done['seq']} at {done['gen_time']} by {done['tsa']}")
        return 0
    urls = args.url or list(cfg.timestamp_urls)
    try:
        rec = timestamp_anchor(anchors_path, last, urls, cfg.timestamp_timeout)
    except RuntimeError as e:
        print(f"Timestamp failed: {e}")
        return 1
    print(f"Timestamped: seq {rec['seq']}  {rec['entry_hash']}")
    print(f"Time:  {rec['gen_time']} (from {rec['tsa']}, {rec['tsa_url']})")
    print(f"Token: {anchors_path.resolve().parent / 'timestamps' / rec['file']}")
    print("Next: commit the timestamps folder with the anchors file, then push. Back up now in the app does all three.")
    return 0


def cmd_anchor(args) -> int:
    cfg = load_config()
    anchors_path = Path(args.anchors_file) if args.anchors_file else cfg.anchors_path
    with _ledger(args) as led:
        r = verify_chain(led.conn)
        if not r.ok:
            print(f"Refusing to anchor: chain is broken at seq {r.first_broken_seq}. Run verify.")
            return 1
        try:
            anchor, written = write_anchor(led.conn, anchors_path)
        except ValueError as e:
            print(str(e))
            return 1
    state = "Anchored" if written else "Already anchored"
    print(f"{state}: seq {anchor['seq']}  {anchor['entry_hash']}")
    print(f"File: {anchors_path}")
    if written and args.commit:
        from .anchor import commit_anchor
        from .config import ROOT
        try:
            sha = commit_anchor(anchors_path, anchor, forbidden_repo=ROOT)
        except (RuntimeError, OSError, ValueError) as e:
            print(f"Commit failed: {e}")
            return 1
        print(f"Committed {sha} in {anchors_path.parent}. Push when convenient.")
    elif written:
        print("Next: commit and push this file so git becomes the outside witness.")
    return 0


def _read_payload(args):
    """--payload JSON text, or --payload-file path ("-" = stdin). utf-8-sig
    accepts the BOM that Windows PowerShell 5.1's Out-File adds."""
    if args.payload_file:
        if args.payload_file == "-":
            return json.loads(sys.stdin.buffer.read().decode("utf-8-sig"))
        return json.loads(Path(args.payload_file).read_text(encoding="utf-8-sig"))
    return json.loads(args.payload) if args.payload else {}


def cmd_record(args) -> int:
    try:
        payload = _read_payload(args)
    except (ValueError, OSError) as e:
        src = "--payload-file" if args.payload_file else "--payload"
        print(f"{src}: could not read JSON: {e}")
        return 2
    with _ledger(args) as led:
        e = led.append(args.session, args.agent, args.event, args.actor, payload)
    print(f"seq {e.seq}  {e.entry_hash}")
    return 0


def _short(s: str, n: int) -> str:
    s = s.replace("\n", " ")
    return s if len(s) <= n else s[: n - 3] + "..."


def cmd_tail(args) -> int:
    with _ledger(args) as led:
        rows = led.tail(args.n, args.session)
    if args.json:
        for e in rows:
            d = e.as_dict()
            d["payload"] = json.loads(d.pop("payload_json"))
            print(json.dumps(d, ensure_ascii=False))
        return 0
    for e in rows:
        print(f"{e.seq:>6}  {e.ts[:19]}  {_short(e.session_id, 12):<12}  {_short(e.agent, 14):<14}  "
              f"{_short(e.event_type, 18):<18}  {_short(e.actor, 8):<8}  {_short(e.payload_json, args.width)}")
    if not rows:
        print("(no entries)")
    return 0


# --- phase 4: sessions, audit, report, signoff, export ------------------------

def _anchors_path(args) -> Path:
    return Path(args.anchors_file) if getattr(args, "anchors_file", None) else load_config().anchors_path


def _scope(led, args) -> tuple[list[str], str, str]:
    """(session_ids, scope tag, title) from --session / --since (default: all sessions)."""
    from .audit import parse_since, resolve_session, sessions_since
    if getattr(args, "session", None):
        sid = resolve_session(led, args.session)
        return [sid], f"session:{sid}", f"Agent audit report: session {sid}"
    if getattr(args, "since", None):
        ts = parse_since(args.since)
        return sessions_since(led, ts), f"since:{ts}", f"Agent audit report: sessions since {args.since}"
    return [r[0] for r in led.sessions()], "all", "Agent audit report: all sessions"


def cmd_sessions(args) -> int:
    with _ledger(args) as led:
        rows = led.sessions()
    for sid, agent, n, first, last in rows:
        print(f"{sid:<38} {agent:<16} {n:>6}  {first[:19]} .. {last[:19]}")
    if not rows:
        print("(no sessions)")
    return 0


def cmd_audit(args) -> int:
    from .audit import any_exception, audit_sessions
    from .controls import load_controls
    cfg = load_controls(args.controls)
    with _ledger(args) as led:
        try:
            ids, _scope_tag, _title = _scope(led, args)
        except (LookupError, ValueError) as e:
            print(e)
            return 2
        chain, audits = audit_sessions(led, ids, cfg)
    if args.json:
        print(json.dumps({"chain_ok": chain.ok, "head_seq": chain.head_seq, "head_hash": chain.head_hash,
                          "sessions": [{"session_id": a.session.session_id, "agent": a.session.agent,
                                        "entries": len(a.session.entries),
                                        "controls": [r.as_dict() for r in a.results]} for a in audits]},
                         indent=2, ensure_ascii=False))
    else:
        for a in audits:
            ents = a.session.entries
            print(f"Session {a.session.session_id}  agent {a.session.agent}  entries {len(ents)}  "
                  f"{ents[0].ts[:19]} .. {ents[-1].ts[:19]}")
            for r in a.results:
                ex = (f"{len(r.exceptions)} exception(s): seq "
                      + ", ".join(str(s) for s in sorted({s for f in r.exceptions for s in f.seqs}))[:120]
                      if r.exceptions else "")
                print(f"  {r.id} {r.name:<22} {r.result:<9}  {r.population:>5} {r.population_label:<28} {ex}")
            print()
        if not audits:
            print("(no sessions in scope)")
    return 1 if (args.strict and any_exception(audits)) else 0


def cmd_report(args) -> int:
    from .config import ROOT
    from .controls import load_controls
    from .report import safe_name
    from .service import write_report
    cfg = load_config()
    controls = load_controls(args.controls)
    anchors_path = _anchors_path(args)
    with _ledger(args) as led:
        if not (args.session or args.since):
            print("report needs --session <id> or --since <date>")
            return 2
        try:
            ids, scope, title = _scope(led, args)
        except (LookupError, ValueError) as e:
            print(e)
            return 2
        if not ids:
            print("no sessions in scope")
            return 1
        out_dir = Path(args.out) if args.out else ROOT / "reports"
        stem = safe_name(ids[0]) if args.session else "since-" + safe_name(args.since)
        r = write_report(led, ids, scope, title, out_dir / f"{stem}.md", controls, anchors_path, cfg,
                         narrative=args.narrative)
    print(f"Report: {r.path}")
    print(f"Sessions: {r.sessions}  Chain: {'OK' if r.chain_ok else 'BROKEN'}  "
          f"Anchors: {'OK' if r.anchors_ok else 'not OK'}  Exceptions: {r.exceptions}")
    return 0


def cmd_signoff(args) -> int:
    from .service import sign_off
    try:
        r = sign_off(args.session, args.reviewer, args.conclusion, args.notes or "",
                     Path(args.report) if args.report else None, db=args.db, force=args.force,
                     controls_path=args.controls)
    except LookupError as e:
        print(e)
        return 2
    except (ValueError, FileNotFoundError) as e:
        print(f"Sign-off not recorded: {e}")
        return 1
    print(f"Sign-off recorded: seq {r.seq}  {r.entry_hash}")
    print(f"  {r.conclusion_label} by {r.reviewer}; report {r.report_path.name} "
          f"sha256 {r.report_sha256[:16]}")
    if r.warning:
        print(f"  {r.warning}")
    print("Regenerate the report to show the recorded sign-off.")
    return 0


def cmd_export(args) -> int:
    from .config import ROOT
    from .export import export_entries
    from .report import safe_name
    with _ledger(args) as led:
        try:
            ids, _scope_tag, _ = _scope(led, args)
        except (LookupError, ValueError) as e:
            print(e)
            return 2
        if not (args.session or args.since):
            print("export needs --session <id> or --since <date>")
            return 2
        entries = [e for sid in ids for e in led.entries(sid)]
    entries.sort(key=lambda e: e.seq)
    stem = safe_name(ids[0]) if args.session else "since-" + safe_name(args.since)
    csv_path, jsonl_path = export_entries(entries, Path(args.out) if args.out else ROOT / "exports", stem)
    print(f"Exported {len(entries)} entries:\n  {csv_path}\n  {jsonl_path}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="agent_ledger", description="Tamper-evident audit ledger for AI agents.")
    p.add_argument("--db", help="ledger database (default: config / AGENT_LEDGER_DB)")
    sub = p.add_subparsers(dest="command", required=True)

    s = sub.add_parser("init", help="create the ledger (or restore missing triggers)")
    s.set_defaults(func=cmd_init)

    s = sub.add_parser("verify", help="walk the hash chain; exit 1 on any problem")
    s.add_argument("--anchors", action="store_true",
                   help="also check anchors, trusted timestamps and signatures")
    s.add_argument("--signatures", action="store_true", help="also check entry and reviewer signatures")
    s.add_argument("--anchors-file", help="anchors file (default: config)")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_verify)

    s = sub.add_parser("anchor", help="append the current head to the anchors file")
    s.add_argument("--anchors-file", help="anchors file (default: config)")
    s.add_argument("--commit", action="store_true",
                   help="git commit the anchors file in its repo (never this repo; never pushes)")
    s.set_defaults(func=cmd_anchor)

    s = sub.add_parser("hooks", help="record every Claude Code project on this account (install), or stop (remove)")
    s.add_argument("action", choices=["install", "remove", "status"])
    s.set_defaults(func=cmd_hooks)

    s = sub.add_parser("reviewer", help="add this Windows account as a reviewer, or list reviewers")
    s.add_argument("action", choices=["add", "list"])
    s.add_argument("--name", help="your name, for `add`")
    s.set_defaults(func=cmd_reviewer)

    s = sub.add_parser("keygen", help="create this PC's Ed25519 signing key; new entries are signed")
    s.add_argument("--rotate", action="store_true",
                   help="replace the key: the old one is retired after the newest entry")
    s.set_defaults(func=cmd_keygen)

    s = sub.add_parser("timestamp", help="get an RFC 3161 trusted timestamp for the newest anchor")
    s.add_argument("--anchors-file", help="anchors file (default: config)")
    s.add_argument("--url", action="append", help="timestamp authority URL (repeatable; default: config)")
    s.add_argument("--again", action="store_true", help="timestamp it even if it already has one")
    s.set_defaults(func=cmd_timestamp)

    s = sub.add_parser(
        "record", help="append one entry by hand (e.g. a reviewer note)",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="PowerShell 7 examples:\n"
               "  python -m agent_ledger record --session t1 --payload '{\"hello\":\"world\"}'\n"
               "  python -m agent_ledger record --session t1 --payload-file note.json\n"
               "  @{hello='world'} | ConvertTo-Json | python -m agent_ledger record --session t1 --payload-file -")
    s.add_argument("--session", required=True)
    s.add_argument("--agent", default="manual")
    s.add_argument("--event", default="note")
    s.add_argument("--actor", default="human")
    src = s.add_mutually_exclusive_group()
    src.add_argument("--payload", help="JSON object as text")
    src.add_argument("--payload-file", help="file containing a JSON object, or - for stdin")
    s.set_defaults(func=cmd_record)

    s = sub.add_parser("tail", help="show the last entries")
    s.add_argument("-n", type=int, default=20)
    s.add_argument("--session")
    s.add_argument("--width", type=int, default=80, help="payload preview width")
    s.add_argument("--json", action="store_true", help="one JSON object per line")
    s.set_defaults(func=cmd_tail)

    s = sub.add_parser("sessions", help="list sessions in the ledger")
    s.set_defaults(func=cmd_sessions)

    def scope_args(sp, session_required=False):
        g = sp.add_mutually_exclusive_group(required=session_required)
        g.add_argument("--session", help="session id (or a unique prefix)")
        if not session_required:
            g.add_argument("--since", help="every session with activity on/after this UTC date (YYYY-MM-DD) or ISO time")
        sp.add_argument("--controls", help="controls file (default: controls.toml)")

    s = sub.add_parser("audit", help="test sessions against controls.toml (default: all sessions)")
    scope_args(s)
    s.add_argument("--json", action="store_true")
    s.add_argument("--strict", action="store_true", help="exit 1 if any control has an exception")
    s.set_defaults(func=cmd_audit)

    s = sub.add_parser("report", help="write a Markdown audit report to reports/")
    scope_args(s)
    s.add_argument("--anchors-file", help="anchors file (default: config)")
    s.add_argument("--narrative", action="store_true",
                   help="add a labeled AI-generated summary from the local LLM (never used for results)")
    s.add_argument("--out", help="output folder (default: reports/)")
    s.set_defaults(func=cmd_report)

    s = sub.add_parser("signoff", help="record a reviewer's sign-off as a ledger entry")
    scope_args(s, session_required=True)
    s.add_argument("--reviewer", default="",
                   help="your name (not needed with a reviewer key: the key's name is used)")
    s.add_argument("--conclusion", required=True, choices=["approved", "approved-with-exceptions", "rejected"])
    s.add_argument("--notes", default="")
    s.add_argument("--report", help="report file the reviewer read (default: reports/<session>.md)")
    s.add_argument("--force", action="store_true", help="sign even if the report is older than the session's activity")
    s.set_defaults(func=cmd_signoff)

    s = sub.add_parser("export", help="write a session's entries as CSV and JSONL to exports/")
    scope_args(s)
    s.add_argument("--out", help="output folder (default: exports/)")
    s.set_defaults(func=cmd_export)
    return p


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except (AttributeError, ValueError):
            pass
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
