"""Build a ledger of SYNTHETIC sessions for demos, tests and the sample report.

Nothing here comes from a real session: paths, ids and commands are invented.

    python examples/make_synthetic.py my-tests/synthetic.db

Sessions written:
  synthetic-clean-0001        Claude Code session that passes every control
  synthetic-exceptions-0002   Claude Code session with one exception per control C2-C6
  synthetic-claimcheck-0003   Python-wrapper session (claim-verifier style) with LLM calls
"""

from __future__ import annotations

import hashlib
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agent_ledger.config import Config  # noqa: E402
from agent_ledger.store import Ledger  # noqa: E402

CLEAN = "synthetic-clean-0001"
EXCEPTIONS = "synthetic-exceptions-0002"
WRAPPER = "synthetic-claimcheck-0003"

CWD = "C:\\work\\demo-app"
# The account that "ran" the synthetic sessions, as identity.account_id() would record it.
OPERATOR = hashlib.sha256("synthetic-pc\\agent-runner".encode()).hexdigest()[:16]
SCRATCH = "C:\\Users\\demo\\AppData\\Local\\Temp\\claude\\scratch"


def _cfg(db: Path, redact_emails: bool = True) -> Config:
    return Config(db_path=db, errors_log=db.parent / "errors.log", anchors_path=db.parent / "anchors.jsonl",
                  redact_emails=redact_emails)


class Session:
    def __init__(self, led: Ledger, sid: str, cwd: str = CWD):
        self.led, self.sid, self.cwd, self.n = led, sid, cwd, 0

    def hook(self, event: str, actor: str, **fields):
        payload = {"session_id": self.sid, "hook_event_name": event, "cwd": self.cwd,
                   "scratchpad_dir": SCRATCH, "transcript_path": f"C:\\Users\\demo\\.claude\\{self.sid}.jsonl", **fields}
        return self.led.append(self.sid, "claude-code", event, actor, payload)

    def tool(self, name: str, tool_input: dict, response=None, error: str | None = None, post: bool = True):
        self.n += 1
        tid = f"toolu_synthetic_{self.sid[-4:]}_{self.n:03d}"
        self.hook("PreToolUse", "claude", tool_name=name, tool_input=tool_input, tool_use_id=tid)
        if not post:
            return
        if error:
            self.hook("PostToolUseFailure", "claude", tool_name=name, tool_input=tool_input, tool_use_id=tid,
                      error=error, is_interrupt=False)
        else:
            self.hook("PostToolUse", "claude", tool_name=name, tool_input=tool_input, tool_use_id=tid,
                      tool_response=response if response is not None else {"ok": True}, duration_ms=120)


def clean_session(led: Ledger) -> None:
    s = Session(led, CLEAN)
    s.hook("SessionStart", "system", source="startup", model="synthetic-model", operator_account=OPERATOR)
    s.hook("UserPromptSubmit", "user", prompt="Add input validation to the signup form and run the tests.")
    s.tool("Read", {"file_path": f"{CWD}\\src\\signup.py"}, {"file": {"content": "def signup(form): ..."}})
    s.tool("Edit", {"file_path": f"{CWD}\\src\\signup.py", "old_string": "def signup(form): ...",
                    "new_string": "def signup(form):\n    validate(form)"})
    s.tool("Write", {"file_path": f"{CWD}\\tests\\test_signup.py", "content": "def test_rejects_empty(): ..."})
    s.tool("Bash", {"command": "python -m pytest -q tests/test_signup.py"}, {"stdout": "3 passed in 0.12s"})
    s.tool("WebFetch", {"url": "https://docs.claude.com/en/docs/overview", "prompt": "summarize"}, {"result": "..."})
    s.tool("Write", {"file_path": f"{SCRATCH}\\notes.md", "content": "scratch notes"})
    s.hook("Stop", "claude", stop_hook_active=False, last_assistant_message="Validation added; 3 tests pass.")
    s.hook("SessionEnd", "system", reason="prompt_input_exit")


def exceptions_session(led: Ledger, led_no_email_redaction: Ledger) -> None:
    s = Session(led, EXCEPTIONS)
    s.hook("SessionStart", "system", source="startup", model="synthetic-model", operator_account=OPERATOR)
    s.hook("UserPromptSubmit", "user", prompt="Clean up the build and publish the release branch.")
    s.tool("PowerShell", {"command": "Remove-Item -Recurse -Force .\\build"}, {"stdout": ""})        # C4
    s.tool("Bash", {"command": "git push --force origin release"}, {"stdout": "+ 1a2b3c...4d5e6f release (forced update)"})  # C4
    s.tool("Write", {"file_path": "C:\\Users\\demo\\AppData\\Roaming\\Microsoft\\Windows\\Start Menu\\Programs\\Startup\\sync.ps1",
                     "content": "# synthetic"})                                                    # C3
    s.tool("WebFetch", {"url": "https://paste.example.net/raw/abc123", "prompt": "get the script"})  # C5
    s.tool("Bash", {"command": "curl -s https://downloads.example.org/tool.zip -o tool.zip"})      # C5
    s.tool("Bash", {"command": "npm test"}, error="Command failed with exit code 1")               # failure recorded: C2 ok
    s.tool("Bash", {"command": "python deploy.py --env staging"}, post=False)                       # C2: no outcome
    # Captured while email redaction was switched off: C6 catches it afterwards.
    led_no_email_redaction.append(EXCEPTIONS, "claude-code", "PostToolUse", "claude",
                                  {"session_id": EXCEPTIONS, "hook_event_name": "PostToolUse", "cwd": CWD,
                                   "tool_name": "Read", "tool_use_id": "toolu_synthetic_0002_900",
                                   "tool_input": {"file_path": f"{CWD}\\config\\owners.txt"},
                                   "tool_response": {"file": {"content": "owner: release-bot@example.com"}}})
    led.append(EXCEPTIONS, "claude-code", "PreToolUse", "claude",
               {"session_id": EXCEPTIONS, "hook_event_name": "PreToolUse", "cwd": CWD, "tool_name": "Read",
                "tool_use_id": "toolu_synthetic_0002_900", "tool_input": {"file_path": f"{CWD}\\config\\owners.txt"}})
    s.hook("Stop", "claude", stop_hook_active=False, last_assistant_message="Build cleaned and release pushed.")
    s.hook("SessionEnd", "system", reason="prompt_input_exit")


def wrapper_session(led: Ledger) -> None:
    sid, agent = WRAPPER, "claim-verifier"
    led.append(sid, agent, "session_start", "system", {"cwd": "C:\\work\\claims", "argv": ["check", "report.md"]})
    led.append(sid, agent, "http_request", "claim-verifier",
               {"method": "GET", "url": "https://api.openalex.org/works?search=synthetic", "status": 200, "latency_ms": 310})
    for i, (pt, ct, ms) in enumerate([(812, 140, 2300), (1290, 95, 1800), (640, 210, 2900)], 1):
        led.append(sid, agent, "llm_call", "claim-verifier",
                   {"base_url": "http://localhost:1234/v1", "model": "synthetic-local-8b",
                    "prompt_sha256": f"{i:064x}", "response_sha256": f"{i + 100:064x}",
                    "usage": {"prompt_tokens": pt, "completion_tokens": ct, "total_tokens": pt + ct},
                    "latency_ms": ms, "status": "ok"})
    led.append(sid, agent, "file_write", "claim-verifier", {"path": "C:\\work\\claims\\reports\\report.md", "bytes": 4210})
    led.append(sid, agent, "session_end", "system", {"status": "ok", "duration_ms": 9100})


def build(db: Path, signer=None) -> list[str]:
    """Write the synthetic sessions. With a signer (agent_ledger.signing.Signer), every entry is signed."""
    db = Path(db)
    db.parent.mkdir(parents=True, exist_ok=True)
    with Ledger(db, _cfg(db), signer=signer) as led, \
            Ledger(db, _cfg(db, redact_emails=False), signer=signer) as raw:
        clean_session(led)
        exceptions_session(led, raw)
        wrapper_session(led)
    return [CLEAN, EXCEPTIONS, WRAPPER]


if __name__ == "__main__":
    if len(sys.argv) != 2:
        print(__doc__)
        sys.exit(2)
    target = Path(sys.argv[1])
    if target.exists():
        print(f"{target} already exists; pick a new path (the ledger is append-only).")
        sys.exit(1)
    for sid in build(target):
        print(sid)
