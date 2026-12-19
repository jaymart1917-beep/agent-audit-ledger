"""The Claude Code hook: right entry, silent stdout, always exit 0."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from agent_ledger import hooks
from agent_ledger.store import Ledger
from agent_ledger.verify import verify_anchors, verify_chain

ROOT = Path(__file__).resolve().parent.parent
SID = "11111111-2222-3333-4444-555555555555"
COMMON = {"session_id": SID, "transcript_path": "C:\\Users\\dev\\.claude\\projects\\x\\t.jsonl",
          "cwd": "C:\\work\\demo", "permission_mode": "default"}

SAMPLES = {
    "SessionStart": {**COMMON, "hook_event_name": "SessionStart", "source": "startup", "model": "test-model"},
    "UserPromptSubmit": {**COMMON, "hook_event_name": "UserPromptSubmit", "prompt": "list the files"},
    "PreToolUse": {**COMMON, "hook_event_name": "PreToolUse", "tool_name": "Bash",
                   "tool_input": {"command": "dir", "description": "List files"}, "tool_use_id": "toolu_01"},
    "PostToolUse": {**COMMON, "hook_event_name": "PostToolUse", "tool_name": "Bash",
                    "tool_input": {"command": "dir"}, "tool_use_id": "toolu_01",
                    "tool_response": {"stdout": "a.txt\nb.txt", "stderr": "", "interrupted": False},
                    "duration_ms": 41},
    "PostToolUseFailure": {**COMMON, "hook_event_name": "PostToolUseFailure", "tool_name": "Bash",
                           "tool_input": {"command": "exit 1"}, "tool_use_id": "toolu_02",
                           "error": "Command failed with exit code 1", "is_interrupt": False},
    "Stop": {**COMMON, "hook_event_name": "Stop", "stop_hook_active": False,
             "last_assistant_message": "Done."},
    "SessionEnd": {**COMMON, "hook_event_name": "SessionEnd", "reason": "prompt_input_exit"},
}


def run_hook(tmp_path: Path, stdin: bytes):
    env = {**os.environ,
           "AGENT_LEDGER_DB": str(tmp_path / "ledger.db"),
           "AGENT_LEDGER_ERRORS": str(tmp_path / "errors.log"),
           "AGENT_LEDGER_ANCHORS": str(tmp_path / "anchors.jsonl")}
    # Run from an unrelated folder, as Claude Code would in another project.
    return subprocess.run([sys.executable, "-m", "agent_ledger.hooks"], input=stdin, env=env,
                          cwd=tmp_path, capture_output=True, timeout=30)


def entries(tmp_path):
    with Ledger(tmp_path / "ledger.db") as led:
        return list(led.entries())


@pytest.mark.parametrize("event", [e for e in SAMPLES if e != "SessionEnd"])
def test_hook_records_event(tmp_path, event):
    p = run_hook(tmp_path, json.dumps(SAMPLES[event]).encode())
    assert p.returncode == 0
    assert p.stdout == b""                       # nothing injected into Claude's context
    rows = entries(tmp_path)
    assert len(rows) == 1
    e = rows[0]
    assert (e.session_id, e.agent, e.event_type) == (SID, "claude-code", event)
    assert e.actor == ("user" if event == "UserPromptSubmit" else "claude" if event != "SessionStart" else "system")
    payload = json.loads(e.payload_json)
    assert payload["hook_event_name"] == event and payload["cwd"] == "C:\\work\\demo"
    assert not (tmp_path / "errors.log").exists()


def test_hook_full_session_chains(tmp_path):
    for event in SAMPLES:
        assert run_hook(tmp_path, json.dumps(SAMPLES[event]).encode()).returncode == 0
    rows = entries(tmp_path)
    assert [e.event_type for e in rows] == list(SAMPLES)
    with Ledger(tmp_path / "ledger.db") as led:
        assert verify_chain(led.conn).ok


@pytest.mark.parametrize("stdin", [b"{not json", b"", b"[1, 2, 3]", b"\xff\xfe\x00garbage"])
def test_malformed_input_exits_0_and_logs(tmp_path, stdin):
    p = run_hook(tmp_path, stdin)
    assert p.returncode == 0 and p.stdout == b""
    log = (tmp_path / "errors.log").read_text(encoding="utf-8").splitlines()
    assert len(log) == 1
    rec = json.loads(log[0])
    assert rec["stage"] == "hook" and rec["error"] and rec["input_bytes"] == len(stdin)
    assert entries(tmp_path) == []


def test_hook_redacts_and_truncates(tmp_path):
    secret = "sk-" + "ant-" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4"
    ev = {**SAMPLES["PostToolUse"], "tool_response": {"stdout": f"KEY={secret}\n" + "x" * 10000}}
    assert run_hook(tmp_path, json.dumps(ev).encode()).returncode == 0
    e = entries(tmp_path)[0]
    assert secret not in e.payload_json
    stdout = json.loads(e.payload_json)["tool_response"]["stdout"]
    assert stdout["truncated"] is True and stdout["length"] > 10000


def test_unwritable_db_still_exits_0(tmp_path):
    env = {**os.environ, "AGENT_LEDGER_DB": str(tmp_path / "dir_not_file"),
           "AGENT_LEDGER_ERRORS": str(tmp_path / "errors.log")}
    (tmp_path / "dir_not_file").mkdir()          # sqlite can't open a directory
    p = subprocess.run([sys.executable, "-m", "agent_ledger.hooks"], input=json.dumps(SAMPLES["Stop"]).encode(),
                       env=env, cwd=tmp_path, capture_output=True, timeout=30)
    assert p.returncode == 0 and p.stdout == b""
    assert "OperationalError" in (tmp_path / "errors.log").read_text(encoding="utf-8")


# --- SessionEnd auto-anchor ------------------------------------------------

def _git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True)


@pytest.fixture
def anchors_repo(tmp_path):
    repo = tmp_path / "ledger-anchors"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "user.email", "test@invalid")
    _git(repo, "config", "commit.gpgsign", "false")
    return repo


def test_session_end_anchors_and_commits(cfg, anchors_repo):
    cfg = cfg._replace(anchors_path=anchors_repo / "anchors.jsonl", anchor_on_session_end=True)
    for event in SAMPLES:
        hooks.handle(json.dumps(SAMPLES[event]).encode(), cfg)
    with Ledger(cfg.db_path, cfg) as led:
        head = led.head()
        assert verify_anchors(led.conn, cfg.anchors_path).ok
    a = json.loads(cfg.anchors_path.read_text(encoding="utf-8").splitlines()[-1])
    assert (a["seq"], a["entry_hash"]) == head            # the head includes the SessionEnd entry
    log = _git(anchors_repo, "log", "--format=%s").stdout.splitlines()
    assert log == [f"anchor seq {head[0]} {head[1][:16]}"]
    assert _git(anchors_repo, "status", "--porcelain").stdout == ""
    assert not cfg.errors_log.exists()


def test_session_end_without_flag_does_not_anchor(cfg, anchors_repo):
    cfg = cfg._replace(anchors_path=anchors_repo / "anchors.jsonl", anchor_on_session_end=False)
    hooks.handle(json.dumps(SAMPLES["SessionEnd"]).encode(), cfg)
    assert not cfg.anchors_path.exists()


def test_session_end_commit_failure_is_logged_not_raised(cfg, tmp_path):
    not_a_repo = tmp_path / "plain"
    cfg = cfg._replace(anchors_path=not_a_repo / "anchors.jsonl", anchor_on_session_end=True)
    hooks.handle(json.dumps(SAMPLES["SessionEnd"]).encode(), cfg)
    assert cfg.anchors_path.exists()                       # anchor written...
    assert "not inside a git repository" in cfg.errors_log.read_text(encoding="utf-8")  # ...commit logged


def test_refuses_to_commit_into_this_repo(cfg):
    from agent_ledger.anchor import commit_anchor
    with pytest.raises(RuntimeError, match="refusing"):
        commit_anchor(ROOT / "anchors" / "anchors.jsonl", {"seq": 1, "entry_hash": "0" * 64}, forbidden_repo=ROOT)
