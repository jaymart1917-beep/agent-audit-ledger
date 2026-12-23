"""Recording every project: the ledger hook in the user's Claude Code settings."""
from __future__ import annotations

import json
import os
import subprocess

import pytest

from agent_ledger import hooksetup
from agent_ledger.store import Ledger

OTHER = {"matcher": "Bash", "hooks": [{"type": "command", "command": "my-linter"}]}


def test_install_keeps_everything_else(tmp_path):
    p = tmp_path / "settings.json"
    before = {"model": "x", "hooks": {"PreToolUse": [OTHER], "Notification": [OTHER]}}
    p.write_text(json.dumps(before), encoding="utf-8")
    assert hooksetup.install(p)["changed"] is True
    d = json.loads(p.read_text(encoding="utf-8"))
    assert d["model"] == "x" and d["hooks"]["Notification"] == [OTHER] and d["hooks"]["PreToolUse"][0] == OTHER
    assert hooksetup.registered(p) == list(hooksetup.EVENTS)
    assert json.loads((tmp_path / "settings.json.before-ledger").read_text(encoding="utf-8")) == before
    assert hooksetup.install(p)["changed"] is False                    # again: nothing doubled
    assert hooksetup.remove(p)["changed"] is True
    assert json.loads(p.read_text(encoding="utf-8")) == before


def test_only_session_end_makes_claude_code_wait():
    for e in hooksetup.EVENTS:
        h = hooksetup.hook_for(e)["hooks"][0]
        assert h.get("async", False) is (e != "SessionEnd")
        assert os.path.isabs(h["command"]) and os.path.isabs(h["args"][1])


def test_a_broken_or_switched_off_file_is_left_alone(tmp_path):
    p = tmp_path / "settings.json"
    for text, why in (("{not json", "isn't valid JSON"), ("[]", "doesn't look like"),
                      ('{"disableAllHooks": true}', "disableAllHooks")):
        p.write_text(text, encoding="utf-8")
        with pytest.raises(ValueError, match=why):
            hooksetup.install(p)
        assert p.read_text(encoding="utf-8") == text
    hooksetup.install(tmp_path / "new" / "settings.json")
    d = json.loads((tmp_path / "new" / "settings.json").read_text(encoding="utf-8"))
    p.write_text(json.dumps({**d, "disableAllHooks": True}), encoding="utf-8")
    assert hooksetup.registered(p) == []                                # listed, but none of them would run


def test_the_installed_command_records_from_another_folder(cfg, tmp_path):
    """Run exactly what the settings file says, from a folder that isn't this project."""
    other = tmp_path / "some-other-project"
    other.mkdir()
    (other / "json.py").write_text("raise SystemExit('picked up from the project folder')", encoding="utf-8")
    h = hooksetup.hook_for("SessionStart")["hooks"][0]
    event = {"session_id": "o1", "hook_event_name": "SessionStart", "cwd": str(other)}
    env = {**os.environ, "AGENT_LEDGER_DB": str(cfg.db_path), "AGENT_LEDGER_ERRORS": str(cfg.errors_log),
           "AGENT_LEDGER_ANCHORS": str(cfg.anchors_path)}
    r = subprocess.run([h["command"], *h["args"]], input=json.dumps(event).encode(), cwd=other, env=env,
                       capture_output=True, timeout=30)
    assert (r.returncode, r.stdout) == (0, b"") and not cfg.errors_log.exists()
    from agent_ledger.service import recorded_projects
    with Ledger(cfg.db_path, cfg) as led:
        assert recorded_projects(led.conn) == ["some-other-project"]
