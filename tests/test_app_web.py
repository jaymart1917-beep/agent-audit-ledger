"""The Python API behind the desktop app, called directly with no window."""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from agent_ledger import service
from agent_ledger.config import ROOT

sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "examples"))
import app_web  # noqa: E402
from agent_ledger.store import Ledger  # noqa: E402
import make_synthetic  # noqa: E402


@pytest.fixture
def api(tmp_path, monkeypatch):
    """An Api on a synthetic ledger in tmp_path. Nothing opens: open_path only records."""
    monkeypatch.setenv("AGENT_LEDGER_DB", str(tmp_path / "ledger.db"))
    monkeypatch.setenv("AGENT_LEDGER_ERRORS", str(tmp_path / "errors.log"))
    monkeypatch.setenv("AGENT_LEDGER_ANCHORS", str(tmp_path / "anchors" / "anchors.jsonl"))
    monkeypatch.setenv("AGENT_LEDGER_APP_SETTINGS", str(tmp_path / "app_settings.json"))
    monkeypatch.setattr(service, "REPORTS_DIR", tmp_path / "reports")
    opened: list[Path] = []
    monkeypatch.setattr(app_web, "open_path", lambda p: opened.append(Path(p)))
    make_synthetic.build(tmp_path / "ledger.db")
    a = app_web.Api()
    a.opened = opened
    return a


def ok(result):
    assert result["ok"], result
    return result["data"]


def test_boot_home_and_sessions(api):
    boot = ok(api.boot())
    assert boot["theme"] == "system" and boot["welcome_seen"] is False
    home = ok(api.home())
    assert home["state"]["level"] == "amber" and home["state"]["action"]["id"] == "backup"   # no anchor yet
    assert home["remote"]["checked"] is False and home["recording"]["title"]
    assert {r["label"] for r in home["recording"]["rows"]} >= {"Claude Code", "Claim Verifier", "Hooks set up in"}
    checked = ok(api.home(True))                     # no anchors repo: the check fails quietly
    assert checked["remote"]["checked"] is True and checked["remote"]["ok"] is False
    assert home["total"] == 3 and home["counts"] == {"review": 1, "exceptions": 2, "signed": 0, "needs": 3}
    assert home["advice"]["todos"][0]["id"] in ("no_anchor", "unanchored") and any(t["id"] == "review" for t in home["advice"]["todos"])
    names = {c["id"]: c["name"] for c in ok(api.sessions())}
    assert names["synthetic-claimcheck-0003"] == "Claim Verifier"
    detail = ok(api.session("synthetic-exceptions-0002"))
    assert detail["report"]["state"] == "missing" and detail["passed"] == 1


def test_report_and_sign_off_flow(api, tmp_path):
    made = ok(api.make_report("synthetic-clean-0001", False))
    assert made["name"] == "synthetic-clean-0001.md" and api.opened == []     # the app previews it now
    assert ok(api.session("synthetic-clean-0001"))["report"]["state"] == "current"
    signed = ok(api.sign_off("synthetic-clean-0001", "Pat", "approved", "Looks right"))
    assert signed["reviewer"] == "Pat" and signed["conclusion"] == "Approved"
    assert ok(api.boot())["last_reviewer"] == "Pat"
    assert ok(api.home())["counts"]["signed"] == 1
    rows = ok(api.reports())
    assert [r["title"] for r in rows] == ["Claude Code"] and rows[0]["made"].startswith("Today, ")
    assert ok(api.open_report(made["name"])) is True


def test_sign_off_without_report_is_friendly(api, tmp_path):
    r = api.sign_off("synthetic-clean-0001", "Pat", "approved", "")
    assert r["ok"] is False and "Make the report first" in r["error"]
    assert "Traceback" not in r["error"]
    logged = [json.loads(l) for l in (tmp_path / "errors.log").read_text(encoding="utf-8").splitlines()]
    assert logged[-1]["source"] == "app_web" and logged[-1]["where"] == "sign_off" and logged[-1]["traceback"]


def test_open_report_stays_in_reports_folder(api, tmp_path):
    (tmp_path / "secret.md").write_text("x", encoding="utf-8")
    r = api.open_report("../secret.md")
    assert r["ok"] is False and api.opened == []


def test_unknown_session_and_settings(api, tmp_path):
    r = api.session("no-such-session")
    assert r == {"ok": False, "error": "Couldn't find that session. Refresh the list and try again."}
    assert ok(api.save_theme("dark")) == "dark"
    bad = api.save_theme("purple")
    assert bad["ok"] is False and "Traceback" not in bad["error"]
    assert ok(api.welcome_done(True)) is True and ok(api.boot())["welcome_seen"] is True
    s = ok(api.settings())
    assert s["theme"] == "dark" and s["env_override"] is True
    assert Path(s["anchors_repo"]) == tmp_path / "anchors"


def test_anchor_fix_turns_home_green_or_backup_warning(api, tmp_path):
    repo = tmp_path / "anchors"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.invalid"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)
    ok(api.anchor())
    state = ok(api.home())["state"]
    assert state["level"] == "amber" and state["action"]["id"] == "settings"   # anchored, but no remote


@pytest.mark.parametrize("exc, words", [
    (sqlite3.OperationalError("database is locked"), "another program is writing"),
    (subprocess.TimeoutExpired("git", 90), "took too long"),
    (ValueError("report is stale: session has new activity"), "Make the report again"),
    (FileNotFoundError("no report for session x"), "Make the report first"),
    (LookupError("session x"), "Couldn't find that session"),
    (RuntimeError("fatal: not a git repository"), "isn't a git repository"),
    (ValueError("reviewer name is required"), "Reviewer name is required."),
    (KeyError("boom"), "details were saved to errors.log"),
    (ValueError("line one\nline two"), "details were saved to errors.log"),
])
def test_friendly_error(exc, words):
    msg = app_web.friendly_error(exc)
    assert words in msg and "\n" not in msg and "Traceback" not in msg


def test_push_failure_is_explained(api, monkeypatch):
    out = "$ git -C x push\nfatal: could not read Username for 'https://github.com': terminal prompts disabled"
    monkeypatch.setattr(app_web.service, "push_anchors",
                        lambda: service.PushResult(False, out, service.PushStatus("ahead", 1)))
    r = ok(api.push())
    assert r["pushed"] is False and r["problem"]["kind"] == "signin" and r["problem"]["terminal"] is True
    monkeypatch.setattr(app_web.service, "push_anchors",
                        lambda: service.PushResult(True, "ok", service.PushStatus("up-to-date")))
    assert ok(api.push())["problem"] is None


def test_open_errors_log_and_recording_errors(api, tmp_path):
    r = api.open_errors_log()
    assert r["ok"] is False and "nothing has gone wrong" in r["error"]
    (tmp_path / "errors.log").write_text(
        json.dumps({"ts": app_web.datetime.now(app_web.timezone.utc).isoformat(), "stage": "hook",
                    "error": "ValueError: x"}) + "\n", encoding="utf-8")
    assert ok(api.open_errors_log()) is True and api.opened[-1].name == "errors.log"
    rec = ok(api.home())["recording"]
    assert rec["level"] == "warn" and rec["errors"] == 1 and rec["action"]["id"] == "errors"


def test_anchors_terminal_needs_the_folder(api):
    r = api.open_anchors_terminal()
    assert r["ok"] is False and "Settings" in r["error"]


def test_session_has_timeline_and_changes(api, tmp_path, monkeypatch):
    d = ok(api.session("synthetic-exceptions-0002"))
    assert d["timeline"][0]["title"] == "Session started" and d["last_seq"] >= d["timeline"][-1]["seq"]
    c = ok(api.changes("synthetic-exceptions-0002"))
    assert c["session_last"] == d["last_seq"] and c["stamp"].count(":") == 3
    monkeypatch.setattr(app_web.service, "change_stamp", lambda *a: 1 / 0)
    assert ok(api.changes()) == {"stamp": "unavailable", "session_last": 0}
    assert not (tmp_path / "errors.log").exists()          # polling failures never spam errors.log


def test_backup_api(api, monkeypatch):
    r = api.backup()                   # synthetic api: anchors folder isn't a git repo
    d = ok(r)
    assert d["anchored"] is True and d["reason"] == "not-a-repo" and d["problem"] is None
    assert d["summary"]["settings"] is True
    failed = service.BackupResult(False, 5, True, True, False, "fatal: Authentication failed",
                                  service.PushStatus("ahead", 1), "push-failed")
    monkeypatch.setattr(app_web.service, "back_up_now", lambda: failed)
    d = ok(api.backup())
    assert d["problem"]["kind"] == "signin" and d["summary"]["kind"] == "error"


# --- report preview ------------------------------------------------------------------------------

def test_report_preview(api, tmp_path):
    name = ok(api.make_report("synthetic-exceptions-0002", False))["name"]
    d = ok(api.report_preview(name))
    assert (d["title"], d["session"], d["state"], d["signed"], d["too_big"]) == \
        ("Claude Code", "synthetic-exceptions-0002", "current", False, False)
    assert d["made"].startswith("Today, ")
    assert [s["title"] for s in d["sections"]][:3] == ["Activity summary", "Controls matrix", "Exceptions detail"]
    assert '<strong class="md-exc">EXCEPTION</strong>' in d["html"] and "agent-ledger-report" not in d["html"]
    assert "<script" not in d["html"]

    with Ledger(tmp_path / "ledger.db") as led:          # new activity: the report no longer covers it
        led.append("synthetic-exceptions-0002", "claude-code", "Stop", "claude", {})
    assert ok(api.report_preview(name))["state"] == "stale"


def test_report_preview_escapes_ledger_text(api, tmp_path):
    (tmp_path / "reports").mkdir()
    evil = "# Hi <img src=x onerror=alert(1)>\n\n| a |\n|---|\n| `<script>x</script>` **<b>bold</b>** |\n"
    (tmp_path / "reports" / "evil.md").write_text(evil, encoding="utf-8")
    d = ok(api.report_preview("evil.md"))
    assert d["state"] == "none" and d["title"] == "Report"
    assert "<img" not in d["html"] and "<script>" not in d["html"] and "<b>" not in d["html"]
    assert "&lt;img src=x onerror=alert(1)&gt;" in d["html"]


def test_report_preview_only_reads_reports(api, tmp_path):
    (tmp_path / "secret.md").write_text("x", encoding="utf-8")
    (tmp_path / "reports").mkdir()
    (tmp_path / "reports" / "notes.txt").write_text("x", encoding="utf-8")
    for name in ("../secret.md", "notes.txt", "missing.md", str(tmp_path / "secret.md")):
        r = api.report_preview(name)
        assert r["ok"] is False, name
    assert api.save_report_pdf("../secret.md")["ok"] is False


def test_save_report_pdf_needs_the_window(api):
    name = ok(api.make_report("synthetic-clean-0001", False))["name"]
    r = api.save_report_pdf(name)                        # no window in tests
    assert r["ok"] is False and api.opened == []


def test_enable_signing_api(api, tmp_path):
    before = ok(api.settings())["signing"]
    assert before["on"] is False and before["can"] is True
    r = ok(api.enable_signing())
    assert r["created"] is True and len(r["key_id"]) == 16
    after = ok(api.settings())["signing"]
    assert after["on"] is True and after["can"] is False and after["key_id"] == r["key_id"]
    assert ok(api.home())["state"]["details"]


def test_rotate_signing_key_api(api):
    ok(api.enable_signing())
    assert ok(api.settings())["signing"]["rotate"] is True
    r = ok(api.rotate_signing_key())
    assert r["key_id"] != r["old_key_id"]
    s = ok(api.settings())["signing"]
    assert s["key_id"] == r["key_id"] and s["rotate"] is True and "replaced 1 earlier key" in s["text"]


def test_reviewers_api(api):
    b = ok(api.boot())
    assert b["reviewer"] is None and b["reviewers"] == [] and b["review_independent"] is False
    r = ok(api.add_reviewer("Dana Reviewer"))
    assert r["name"] == "Dana Reviewer" and r["reviewer"]["name"] == "Dana Reviewer"
    assert [(x["name"], x["you"]) for x in r["reviewers"]] == [("Dana Reviewer", True)]
    s = ok(api.settings())
    assert s["reviewer"]["id"] == r["reviewer_id"] and len(s["reviewers"]) == 1
    assert ok(api.add_reviewer("Other"))["already"] is True
    bad = api.add_reviewer("   ")
    assert bad["ok"] is False and "name is required" in bad["error"]
