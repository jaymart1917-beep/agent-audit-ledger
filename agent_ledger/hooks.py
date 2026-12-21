"""Claude Code hook entrypoint: `python -m agent_ledger.hooks`.

Reads the hook's JSON from stdin and appends one ledger entry. Rules, because
this runs inside every Claude Code session:

- never print to stdout (for SessionStart and UserPromptSubmit, Claude Code
  injects plain stdout into Claude's context)
- never exit with anything but 0 (exit 2 would block the tool call or prompt)
- never raise: every failure goes to the errors log as one JSON line
- stdlib only, little work, so it finishes in well under the hook timeout

On SessionEnd, if [anchor].on_session_end is set, it also anchors the head and
commits the anchors file in its own repo (push stays manual).
"""

from __future__ import annotations

import io
import json
import os
import sys
import time

AGENT = "claude-code"

ACTORS = {
    "UserPromptSubmit": "user",
    "PreToolUse": "claude",
    "PostToolUse": "claude",
    "PostToolUseFailure": "claude",
    "Stop": "claude",
    "SubagentStop": "claude",
}


def actor_for(event: str) -> str:
    return ACTORS.get(event, "system")


def log_error(errors_log, stage: str, exc: BaseException | None, raw: bytes | None = None,
              extra: dict | None = None) -> None:
    """Append one JSON line to the errors log. Must not raise."""
    try:
        from .canonical import utc_now
        from .redact import redact_text
        rec = {"ts": utc_now(), "stage": stage}
        if exc is not None:
            rec["error"] = f"{type(exc).__name__}: {exc}"
            import traceback
            rec["traceback"] = traceback.format_exc(limit=5)
        if raw is not None:
            preview = raw[:500].decode("utf-8", "replace")
            rec["input_preview"] = redact_text(preview)[0]
            rec["input_bytes"] = len(raw)
        if extra:
            rec.update(extra)
        path = (os.fspath(errors_log) if errors_log else
                os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "errors.log"))
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        with open(path, "a", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except BaseException:
        pass


def auto_anchor(cfg, led) -> None:
    """Anchor + git commit after SessionEnd. Failures are logged, never raised."""
    from .anchor import commit_anchor, write_anchor
    from .config import ROOT
    from .verify import verify_chain

    r = verify_chain(led.conn)
    if not r.ok:
        log_error(cfg.errors_log, "auto_anchor", None,
                  extra={"error": f"chain broken at seq {r.first_broken_seq}; not anchoring"})
        return
    anchor, written = write_anchor(led.conn, cfg.anchors_path)
    if not (written and cfg.anchor_git_commit):
        return
    for attempt in range(3):          # another session may hold git's index.lock
        try:
            commit_anchor(cfg.anchors_path, anchor, forbidden_repo=ROOT)
            return
        except Exception as e:
            if attempt == 2 or "index.lock" not in str(e):
                log_error(cfg.errors_log, "auto_anchor_commit", e)
                return
            time.sleep(0.3)


def handle(raw: bytes, cfg) -> None:
    from .store import Ledger

    data = json.loads(raw.decode("utf-8-sig"))
    if not isinstance(data, dict):
        raise ValueError(f"hook input is {type(data).__name__}, expected a JSON object")
    event = str(data.get("hook_event_name") or "unknown")
    session_id = str(data.get("session_id") or "unknown")
    if event == "SessionStart":
        from .identity import account_id
        data = {**data, "operator_account": account_id()}   # added by the recorder: who ran it
    with Ledger(cfg.db_path, cfg) as led:
        led.append(session_id, AGENT, event, actor_for(event), data)
        if event == "SessionEnd" and cfg.anchor_on_session_end:
            try:
                auto_anchor(cfg, led)
            except Exception as e:
                log_error(cfg.errors_log, "auto_anchor", e)


def main() -> int:
    real_stdout = sys.stdout
    sys.stdout = io.StringIO()        # anything printed by accident goes nowhere
    cfg = None
    raw = None
    try:
        from .config import load_config
        cfg = load_config()
        raw = sys.stdin.buffer.read()
        handle(raw, cfg)
    except BaseException as e:        # includes KeyboardInterrupt / SystemExit
        log_error(cfg.errors_log if cfg else None, "hook", e, raw)
    finally:
        sys.stdout = real_stdout
    return 0


if __name__ == "__main__":
    try:
        main()
    finally:
        os._exit(0)
