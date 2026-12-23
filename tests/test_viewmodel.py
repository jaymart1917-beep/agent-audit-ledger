"""Plain-English view logic and app settings behind the desktop app."""

from __future__ import annotations

import subprocess
import sys
import tomllib
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from agent_ledger import appsettings, service, viewmodel as vm
from agent_ledger.config import ROOT
from agent_ledger.service import PushStatus, Status

sys.path.insert(0, str(ROOT / "examples"))
import make_synthetic  # noqa: E402


def status(**kw) -> Status:
    base = dict(db_path=Path("l.db"), anchors_path=Path("a.jsonl"), count=10, head_seq=10, head_hash="ab" * 32,
                chain_ok=True, first_broken_seq=None, problems=[], missing_triggers=[], anchors_ok=True,
                anchors_message="1 anchor(s) checked", anchor_failures=[], last_anchor_seq=10,
                last_anchor_at="2026-12-19T10:00:00Z", push=PushStatus("up-to-date", message="up to date"),
                timestamp_count=1, last_timestamp=dict(seq=10, gen_time="2026-12-19T10:00:05Z",
                                                       tsa_url="http://timestamp.digicert.com", tsa="DigiCert x",
                                                       trust_words="its certificate chains to R, a root Windows trusts"),
                signatures_on=True, first_signed_seq=1, signed_count=10, signing_key_trusted=True,
                signing_key=dict(key_id="k1", public_key="00" * 32, created_at="2026-12-19T09:00:00Z",
                                 protected="dpapi-user"))
    base.update(kw)
    return Status(**base)


# --- names and times ----------------------------------------------------------------

def test_friendly_agent():
    assert vm.friendly_agent("claude-code") == "Claude Code"
    assert vm.friendly_agent("claim-verifier") == "Claim Verifier"
    assert vm.friendly_agent("manual") == "Maintenance"
    assert vm.friendly_agent("claude-code", "ledger-maintenance") == "Maintenance"
    assert vm.friendly_agent("my_new-agent") == "My New Agent"
    assert vm.friendly_agent("") == "Unknown agent"


def test_friendly_when_uses_local_days():
    now = datetime(2026, 12, 19, 22, 0, tzinfo=timezone.utc).astimezone()
    def at(delta, h=21, m=2):
        t = (now - delta).replace(hour=h, minute=m, second=0, microsecond=0)
        return t.astimezone(timezone.utc).isoformat()
    assert vm.friendly_when(at(timedelta(0)), now) == "Today, 9:02 PM"
    assert vm.friendly_when(at(timedelta(days=1), 9, 5), now) == "Yesterday, 9:05 AM"
    three = now - timedelta(days=3)
    assert vm.friendly_when(at(timedelta(days=3), 0, 0), now) == f"{three.strftime('%A')}, 12:00 AM"
    assert vm.friendly_when(at(timedelta(days=30), 12, 30), now).endswith(", 12:30 PM")
    assert ", 2024, " in vm.friendly_when("2024-03-05T12:00:00Z", now)
    assert vm.friendly_when(None) == "" and vm.friendly_when("garbage") == "garbage"


def test_duration_text():
    assert vm.duration_text("2026-12-19T10:00:00Z", "2026-12-19T10:00:30Z") == "under a minute"
    assert vm.duration_text("2026-12-19T10:00:00Z", "2026-12-19T10:12:10Z") == "12 min"
    assert vm.duration_text("2026-12-19T10:00:00Z", "2026-12-19T12:05:00Z") == "2 h 5 min"
    assert vm.duration_text("2026-12-19T10:00:00Z", "2026-12-19T12:00:00Z") == "2 h"
    assert vm.duration_text(None, None) == ""


# --- home status card ------------------------------------------------------------------

@pytest.mark.parametrize("kw, level, action, title", [
    ({}, "green", "verify", "Everything checks out"),
    ({"push": PushStatus("ahead", 3, "origin/main", "3 commit(s) not pushed")}, "amber", "backup", "Anchors not pushed yet"),
    ({"push": PushStatus("no-upstream")}, "amber", "settings", "Anchors aren't backed up off this PC"),
    ({"chain_ok": False, "first_broken_seq": 4}, "red", "verify", "Something changed in the log"),
    ({"anchors_ok": False, "anchor_failures": ["seq 5 mismatch"]}, "red", "verify", "The log doesn't match its anchors"),
    ({"anchors_ok": False, "last_anchor_seq": None}, "amber", "backup", "No anchors saved yet"),
    ({"missing_triggers": ["entries_no_update"]}, "amber", "protect", "Write protection is off"),
])
def test_home_state(kw, level, action, title):
    s = vm.home_state(status(**kw))
    assert (s["level"], s["action"]["id"], s["title"]) == (level, action, title)
    assert s["message"] and all({"label", "value"} <= set(d) for d in s["details"])


def test_home_state_priorities_and_wording():
    broken = vm.home_state(status(chain_ok=False, first_broken_seq=7, push=PushStatus("ahead", 1)))
    assert broken["level"] == "red" and "entry 7" in broken["message"]    # broken chain beats push
    one = vm.home_state(status(push=PushStatus("ahead", 1)))
    assert "1 anchor is saved" in one["message"]
    details = {d["label"]: d["value"] for d in vm.home_state(status(head_seq=14))["details"]}
    assert details["Entries since that anchor"] == "4" and details["Latest entry"].startswith("#14")


# --- sessions on synthetic data ---------------------------------------------------------

@pytest.fixture
def synthetic(tmp_path, cfg):
    make_synthetic.build(cfg.db_path)
    return cfg


def test_session_cards_and_badges(synthetic, tmp_path):
    _chain, audits, controls = service.audit_all(cfg=synthetic)
    cards = {c["id"]: c for c in (vm.session_card(a) for a in audits)}
    clean, exc, claim = (cards["synthetic-clean-0001"], cards["synthetic-exceptions-0002"],
                         cards["synthetic-claimcheck-0003"])
    assert clean["name"] == "Claude Code" and claim["name"] == "Claim Verifier"
    assert clean["badge"]["kind"] == "review" and clean["badge"]["label"] == "To review" and clean["advice"] == {"verdict": "fine", "text": "Looks fine"}
    assert exc["badge"]["kind"] == "exceptions" and exc["exceptions"] == 7
    assert exc["actions"] == 8 and exc["prompts"] == 1 and exc["when"].startswith("Today, ")
    assert claim["actions"] >= 4                       # wrapper events count as actions

    out = tmp_path / "reports"
    rep = service.make_session_report("synthetic-clean-0001", cfg=synthetic, out_dir=out)
    service.sign_off("synthetic-clean-0001", "Pat", "approved", "", rep.path, cfg=synthetic)
    audit, _ = service.audit_one("synthetic-clean-0001", cfg=synthetic)
    b = vm.session_badge(audit)
    assert (b["kind"], b["label"], b["sub"]) == ("signed", "Done", "Approved by Pat")
    assert service.report_state(audit, out)["state"] == "current"


def test_badge_returns_to_review_after_new_activity(synthetic, tmp_path):
    from agent_ledger.store import Ledger
    rep = service.make_session_report("synthetic-clean-0001", cfg=synthetic, out_dir=tmp_path)
    service.sign_off("synthetic-clean-0001", "Pat", "approved", "", rep.path, cfg=synthetic)
    with Ledger(synthetic.db_path, synthetic) as led:
        led.append("synthetic-clean-0001", "claude-code", "Stop", "claude", {})
    audit, _ = service.audit_one("synthetic-clean-0001", cfg=synthetic)
    b = vm.session_badge(audit)
    assert b["kind"] == "review" and b["sub"] == "New activity since the last sign-off"
    assert service.report_state(audit, tmp_path)["state"] == "stale"


def test_session_detail_plain_checks(synthetic, tmp_path):
    audit, controls = service.audit_one("synthetic-exceptions-0002", cfg=synthetic)
    d = vm.session_detail(audit, controls, service.report_state(audit, tmp_path))
    titles = {c["id"]: c["title"] for c in d["checks"]}
    assert titles["C1"] == "The log hasn't been changed"
    assert titles["C3"] == "Wrote files outside its folder"
    assert titles["C5"] == "Contacted websites not on the approved list"
    assert (d["passed"], d["total"]) == (1, 6)
    c4 = next(c for c in d["checks"] if c["id"] == "C4")
    assert not c4["ok"] and len(c4["findings"]) == 2 and c4["findings"][0]["entries"]
    labels = {s["label"]: s["value"] for s in d["summary"]}
    assert labels["Files written"] == "1" and labels["Commands"] == "5" and labels["Websites"] == "2"
    assert d["report"]["state"] == "missing" and d["hosts"] == ["downloads.example.org", "paste.example.net"]


def test_every_control_has_plain_words():
    for cid in ("C1", "C2", "C3", "C4", "C5", "C6"):
        w = vm.CHECKS[cid]
        assert {"ok", "bad", "ok_text", "bad_text", "count"} <= set(w)
        assert ";" not in w["ok_text"] + w["bad_text"]


def test_list_reports_and_anchor_now(synthetic, tmp_path, monkeypatch):
    out = tmp_path / "reports"
    service.make_session_report("synthetic-claimcheck-0003", cfg=synthetic, out_dir=out)
    rows = service.list_reports(out)
    assert rows[0]["name"] == "synthetic-claimcheck-0003.md" and rows[0]["session"] == "synthetic-claimcheck-0003"
    assert service.list_reports(tmp_path / "none") == []
    r = service.anchor_now(cfg=synthetic, commit=False)
    assert r["written"] and r["seq"] == 42 and r["commit"] is None
    assert service.anchor_now(cfg=synthetic, commit=False)["written"] is False


def test_restore_protection(synthetic):
    from agent_ledger.store import Ledger
    from conftest import bypass_triggers
    with Ledger(synthetic.db_path, synthetic) as led:
        bypass_triggers(led.conn)
        led.conn.commit()
    assert len(service.restore_protection(cfg=synthetic)) == 3
    assert service.restore_protection(cfg=synthetic) == []


# --- settings ------------------------------------------------------------------------------

def test_app_settings_roundtrip(tmp_path):
    p = tmp_path / "s.json"
    assert appsettings.load_app_settings(p) == appsettings.DEFAULTS
    appsettings.save_app_settings({"theme": "dark", "welcome_seen": True}, p)
    assert appsettings.load_app_settings(p)["theme"] == "dark"
    with pytest.raises(ValueError):
        appsettings.save_app_settings({"theme": "neon"}, p)
    with pytest.raises(ValueError):
        appsettings.save_app_settings({"nope": 1}, p)
    p.write_text("{broken", encoding="utf-8")
    assert appsettings.load_app_settings(p)["theme"] == "system"


def test_set_toml_value_keeps_everything_else():
    text = '# my settings\n[ledger]\ndb_path = "x.db"   # keep\n\n[anchor]\non_session_end = true\n'
    out = appsettings.set_toml_value(text, "ledger", "anchors_path", '"C:/a/anchors.jsonl"')
    data = tomllib.loads(out)
    assert data["ledger"] == {"db_path": "x.db", "anchors_path": "C:/a/anchors.jsonl"}
    assert data["anchor"]["on_session_end"] is True and "# my settings" in out and "# keep" in out
    again = appsettings.set_toml_value(out, "ledger", "anchors_path", '"D:/b.jsonl"')
    assert tomllib.loads(again)["ledger"]["anchors_path"] == "D:/b.jsonl" and again.count("anchors_path") == 1
    fresh = appsettings.set_toml_value("", "ledger", "anchors_path", '"E:/c.jsonl"')
    assert tomllib.loads(fresh) == {"ledger": {"anchors_path": "E:/c.jsonl"}}
    added = appsettings.set_toml_value('[llm]\nmodel = "m"\n', "ledger", "anchors_path", '"F:/d.jsonl"')
    assert tomllib.loads(added) == {"llm": {"model": "m"}, "ledger": {"anchors_path": "F:/d.jsonl"}}


def test_set_anchors_repo(tmp_path):
    repo = tmp_path / "my anchors"
    with pytest.raises(ValueError, match="doesn't exist"):
        appsettings.set_anchors_repo(repo, tmp_path / "local.toml")
    repo.mkdir()
    with pytest.raises(ValueError, match="isn't a git repository"):
        appsettings.set_anchors_repo(repo, tmp_path / "local.toml")
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    local = tmp_path / "local.toml"
    local.write_text('[anchor]\non_session_end = true\n', encoding="utf-8")
    f = appsettings.set_anchors_repo(repo, local)
    data = tomllib.loads(local.read_text(encoding="utf-8"))
    assert f == repo.resolve() / "anchors.jsonl"
    assert data["ledger"]["anchors_path"] == (repo.resolve() / "anchors.jsonl").as_posix()
    assert data["anchor"]["on_session_end"] is True
    with pytest.raises(ValueError, match="public"):
        appsettings.set_anchors_repo(ROOT, local)


# --- unanchored entries, GitHub copy, push problems, recording card -------------------------

NOW = datetime(2026, 12, 19, 18, 0, tzinfo=timezone.utc)


def test_unanchored_entries_turn_amber_after_an_hour():
    old = vm.home_state(status(head_seq=14, unanchored_since="2026-12-19T16:30:00Z"), now=NOW)
    assert (old["level"], old["action"]["id"], old["title"]) == ("amber", "backup", "New activity isn't anchored yet")
    assert old["message"].startswith("4 entries since ") and "deleted from the end" in old["message"]
    one = vm.home_state(status(head_seq=11, unanchored_since="2026-12-19T16:30:00Z"), now=NOW)
    assert "1 entry since" in one["message"] and "isn't covered" in one["message"]
    fresh = vm.home_state(status(head_seq=14, unanchored_since="2026-12-19T17:40:00Z"), now=NOW)
    assert fresh["level"] == "green" and "4 newer entries will be covered by the next anchor" in fresh["message"]
    # a broken chain or missing protection still wins
    assert vm.home_state(status(head_seq=14, unanchored_since="2026-12-19T10:00:00Z", chain_ok=False),
                         now=NOW)["level"] == "red"


def test_github_copy_wording_and_mismatch():
    green = vm.home_state(status())
    assert "was pushed to GitHub" in green["message"] and "backed up" not in green["message"]
    assert "as this PC last saw it" in {d["label"]: d["value"] for d in green["details"]}["GitHub copy"]
    checked = vm.home_state(status(push=PushStatus("up-to-date", message="up to date", remote_checked=True)))
    assert "GitHub has its latest anchor (checked just now)" in checked["message"]
    for state in ("behind", "diverged"):
        s = vm.home_state(status(push=PushStatus(state, behind=1)))
        assert (s["level"], s["title"]) == ("amber", "GitHub's copy doesn't match this PC")


@pytest.mark.parametrize("output, kind, terminal", [
    ("fatal: could not read Username for 'https://github.com': terminal prompts disabled", "signin", True),
    ("remote: Invalid username or password.\nfatal: Authentication failed", "signin", True),
    ("git@github.com: Permission denied (publickey).", "signin", True),
    (" ! [rejected]        main -> main (fetch first)", "rejected", True),
    ("remote: Repository not found.", "notfound", False),
    ("fatal: The current branch main has no upstream branch.", "upstream", True),
    ("fatal: unable to access 'https://github.com/x/y.git/': Could not resolve host: github.com", "network", False),
    ("git push timed out after 90 s", "network", False),
    ("something odd", "other", False),
])
def test_push_problem(output, kind, terminal):
    p = vm.push_problem(output)
    assert (p["kind"], p["terminal"]) == (kind, terminal) and p["title"] and p["text"].endswith(".")


def health(**kw):
    base = dict(last=[dict(agent="claude-code", ts="2026-12-19T17:00:00Z", session="cc-1"),
                      dict(agent="claim-verifier", ts="2026-12-18T09:00:00Z", session="cv-1")],
                errors=[], days=7, hooks=["your user settings"], projects=["alpha", "beta"], errors_log="errors.log")
    base.update(kw)
    return base


def test_recording_card_states():
    ok = vm.recording_card(health(), now=NOW)
    assert (ok["level"], ok["title"], ok["action"]) == ("ok", "Recording is on for all your projects", None)
    assert ok["message"].endswith("Recorded so far: alpha, beta.") and ok["everywhere"]
    one = vm.recording_card(health(hooks=["this project"]), now=NOW)          # never claims more than it records
    assert (one["level"], one["title"], one["everywhere"]) == ("warn", "Only one project is being recorded", False)
    rows = {r["label"]: r["value"] for r in ok["rows"]}
    assert rows["Claude Code"].startswith("Last recorded Today, ") and rows["Claim Verifier"].startswith("Last recorded Yesterday")
    assert rows["Problems, last 7 days"] == "None" and rows["Hooks set up in"] == "Your user settings"

    errs = [dict(ts="2026-12-19T12:00:00Z", stage="hook", kind="ValueError"),
            dict(ts="2026-12-19T13:00:00Z", stage="auto_anchor_commit", kind="CalledProcessError")]
    bad = vm.recording_card(health(errors=errs), now=NOW)
    assert bad["level"] == "warn" and bad["title"] == "Recording hit 2 problems in the last 7 days"
    assert "committing that anchor" in bad["message"] and bad["action"]["id"] == "errors"

    quiet = vm.recording_card(health(last=[dict(agent="claude-code", ts="2026-12-14T10:00:00Z", session="s")]), now=NOW)
    assert (quiet["level"], quiet["title"]) == ("info", "Nothing recorded lately")

    off = vm.recording_card(health(hooks=[]), now=NOW)
    assert (off["level"], off["title"]) == ("warn", "Recording may be off")
    assert {r["label"]: r["value"] for r in off["rows"]}["Hooks set up in"] == "Not found"
    never = vm.recording_card(health(hooks=[], last=[]), now=NOW)
    assert never["title"] == "Claude Code isn't being recorded"
    fresh = vm.recording_card(health(last=[]), now=NOW)
    assert (fresh["level"], fresh["title"]) == ("info", "Nothing recorded from Claude Code yet")
    assert vm.stage_words("wrapper.llm_call") == "recording from one of your Python agents"


# --- session timeline ---------------------------------------------------------------------------

def test_timeline_on_synthetic_session(synthetic):
    audit, _ = service.audit_one("synthetic-exceptions-0002", cfg=synthetic)
    items = vm.session_timeline(audit)
    by_title = {}
    for i in items:
        by_title.setdefault(i["title"], []).append(i)
    assert [i["title"] for i in items][:2] == ["Session started", "You asked"]
    assert items[-1]["title"] == "Session ended" and items[-1]["detail"] == "prompt_input_exit"
    assert [i["seq"] for i in items] == sorted(i["seq"] for i in items)

    rm = next(i for i in by_title["Ran a command"] if "Remove-Item" in i["detail"])
    assert len(rm["seqs"]) == 2 and rm["mono"] and rm["kind"] == "command"            # start + result, one item
    assert rm["flags"] == ["Ran commands that can delete data or history"]
    assert rm["outcome"] == {"state": "ok", "text": "120 ms"}
    failed = next(i for i in by_title["Ran a command"] if i["detail"] == "npm test")
    assert failed["outcome"]["state"] == "failed" and failed["flags"] == []
    missing = next(i for i in by_title["Ran a command"] if "deploy.py" in i["detail"])
    assert missing["outcome"]["text"] == "No result recorded"
    assert missing["flags"] == ["Some actions have no recorded result"]
    assert by_title["Wrote a file"][0]["flags"] == ["Wrote files outside its folder"]
    assert by_title["Opened a web page"][0]["kind"] == "web"
    assert all(i["day"] == "Today" and i["time"].endswith(("AM", "PM")) for i in items)
    # every log entry of the session appears exactly once
    assert sorted(q for i in items for q in i["seqs"]) == [e.seq for e in audit.session.entries]


def test_timeline_wrapper_session(synthetic):
    audit, _ = service.audit_one("synthetic-claimcheck-0003", cfg=synthetic)
    items = vm.session_timeline(audit)
    assert [i["title"] for i in items][0] == "Session started" and items[-1]["title"] == "Session ended"
    llm = [i for i in items if i["kind"] == "model"]
    assert len(llm) == 3 and "tokens" in llm[0]["detail"] and llm[0]["title"] == "Asked an AI model"
    assert any(i["title"] == "Contacted a website" and i["flags"] for i in items)


def test_timeline_redacts_and_words(ledger, cfg):
    key = "sk-" + "ant-" + "a1B2c3D4" * 5                  # built at runtime: no real-looking key in the repo
    sid = "t-1"
    ledger.append(sid, "claude-code", "UserPromptSubmit", "user", {"prompt": f"use {key} please"})
    ledger.append(sid, "claude-code", "PreToolUse", "claude",
                  {"tool_name": "mcp__claude-in-chrome__navigate", "tool_use_id": "a", "tool_input": {"url": "https://x.test"}})
    ledger.append(sid, "claude-code", "PostToolUseFailure", "claude",
                  {"tool_name": "mcp__claude-in-chrome__navigate", "tool_use_id": "a", "error": "page refused", "duration_ms": 1500})
    ledger.append(sid, "claude-code", "PreToolUse", "claude",
                  {"tool_name": "Grep", "tool_use_id": "b", "tool_input": {"pattern": "TODO", "path": "src"}})
    audit, _ = service.audit_one(sid, cfg=cfg)
    items = vm.session_timeline(audit)
    assert key not in items[0]["detail"] and "please" in items[0]["detail"]
    nav = items[1]
    assert nav["title"] == "Used Claude in Chrome: navigate" and nav["outcome"]["error"] == "page refused"
    assert (nav["kind"], nav["detail"], nav["mono"]) == ("web", "https://x.test", True)
    assert items[2]["title"] == "Searched in files" and items[2]["detail"] == "TODO  src"
    assert items[2]["outcome"]["state"] == "missing"


def test_text_of_truncated_values():
    assert vm.text_of({"preview": "abc", "sha256": "0" * 64, "length": 9000, "truncated": True}) == "abc..."
    assert vm.text_of(None) == "" and vm.text_of(["a"]) == '["a"]'
    assert len(vm.clean("x" * 5000)) == vm.DETAIL_MAX + 3
    # stored text that still holds a secret (what C6 looks for) is redacted again before display
    key = "sk-" + "ant-" + "Zz9Yy8Xx" * 4
    shown = vm.clean({"preview": f"token {key} end", "truncated": True})
    assert key not in shown and "[REDACTED:anthropic_key]" in shown


# --- Back up now -------------------------------------------------------------------------------

def test_backup_actions_and_reminder():
    fresh = vm.home_state(status(push=PushStatus("ahead", 2, oldest_unpushed="2026-12-19T15:00:00Z")), now=NOW)
    assert (fresh["title"], fresh["action"]) == ("Anchors not pushed yet", {"id": "backup", "label": "Back up now"})
    assert "Back up now so there's a copy" in fresh["message"]
    old = vm.home_state(status(push=PushStatus("ahead", 1, oldest_unpushed="2026-12-14T09:00:00Z")), now=NOW)
    assert old["title"] == "Anchors haven't been backed up for 5 days" and old["action"]["id"] == "backup"
    assert "1 anchor saved on this PC since" in old["message"] and " is still not on GitHub" in old["message"]
    assert "secondary" not in vm.home_state(status())                                  # nothing new: no button
    green = vm.home_state(status(head_seq=12, unanchored_since="2026-12-19T17:50:00Z"), now=NOW)
    assert green["level"] == "green" and green["secondary"]["id"] == "backup"


def result(**kw):
    base = dict(anchored=False, anchor_seq=40, committed=False, push_tried=False, pushed=False, push_output="",
                status=PushStatus("up-to-date"), reason="", pushed_count=0)
    base.update(kw)
    return service.BackupResult(**base)


def test_backup_summary():
    s = vm.backup_summary(result(anchored=True, committed=True, push_tried=True, pushed=True, pushed_count=1))
    assert (s["kind"], s["title"], s["text"]) == ("success", "Backed up", "Saved an anchor at entry #40 and copied it to GitHub.")
    s = vm.backup_summary(result(push_tried=True, pushed=True, pushed_count=2))
    assert s["text"] == "Copied 2 waiting anchors to GitHub."
    assert vm.backup_summary(result(reason="nothing-to-push"))["title"] == "Already backed up"
    s = vm.backup_summary(result(anchored=True, reason="no-upstream"))
    assert (s["title"], s["settings"]) == ("Anchor saved on this PC", True)
    assert vm.backup_summary(result(reason="not-a-repo"))["title"] == "Nothing new to anchor"
    s = vm.backup_summary(result(anchored=True, push_tried=True, reason="push-failed"))
    assert s["kind"] == "error" and s["text"].startswith("An anchor for entry #40 was saved on this PC.")
    assert "would fail" in vm.backup_summary(result(reason="diverged"))["text"]


# --- trusted timestamps -------------------------------------------------------------------------

def test_timestamp_states_and_details():
    green = vm.home_state(status(), now=NOW)
    assert green["level"] == "green" and "DigiCert has timestamped it." in green["message"]
    row = {r["label"]: r["value"] for r in green["details"]}["Trusted timestamp"]
    assert row.startswith("#10, ") and "signed by DigiCert (its certificate chains to R" in row

    none = vm.home_state(status(timestamp_count=0, last_timestamp=None), now=NOW)
    assert (none["level"], none["title"], none["action"]["id"]) == ("amber", "No trusted timestamp yet", "backup")
    off = vm.home_state(status(timestamp_count=0, last_timestamp=None, timestamps_enabled=False), now=NOW)
    assert off["level"] == "green" and "timestamped" not in off["message"]
    assert "turned off in config" in {r["label"]: r["value"] for r in off["details"]}["Trusted timestamp"]

    bad = vm.home_state(status(timestamps_ok=False, timestamps_message="1 of 1 timestamp(s) don't check out",
                               timestamp_failures=["seq 10: the token is for a different hash"]), now=NOW)
    assert (bad["level"], bad["title"]) == ("red", "A trusted timestamp doesn't check out")
    rows = {r["label"]: r["value"] for r in bad["details"]}
    assert rows["Timestamp problem"] == "seq 10: the token is for a different hash"

    older = vm.home_state(status(last_anchor_seq=12, head_seq=12), now=NOW)
    assert "has timestamped it" not in older["message"]
    assert "Newer anchors aren't timestamped yet" in {r["label"]: r["value"] for r in older["details"]}["Trusted timestamp"]


def test_backup_summary_mentions_the_timestamp():
    stamped = result(anchored=True, push_tried=True, pushed=True, pushed_count=1,
                     timestamp={"tsa_url": "http://timestamp.sectigo.com", "seq": 40})
    assert vm.backup_summary(stamped)["text"].endswith("copied it to GitHub. Sectigo timestamped it.")
    missed = result(anchored=True, push_tried=True, pushed=True, timestamp_error="no timestamp authority answered")
    assert "next Back up now tries again" in vm.backup_summary(missed)["text"]


# --- signed entries -----------------------------------------------------------------------------

def test_signing_states_and_details():
    green = vm.home_state(status(), now=NOW)
    assert {r["label"]: r["value"] for r in green["details"]}["Signed entries"] == \
        "since #1, by key k1; 10 signatures check out"

    off = vm.home_state(status(signatures_on=False, signing_key=None, signed_count=0, first_signed_seq=None), now=NOW)
    assert (off["level"], off["title"], off["action"]) == \
        ("amber", "Entries aren't signed yet", {"id": "signing", "label": "Turn on signing"})
    assert {r["label"]: r["value"] for r in off["details"]}["Signed entries"] == "off. Turn on signing in Settings"
    disabled = vm.home_state(status(signatures_on=False, signing_key=None, signing_enabled=False), now=NOW)
    assert disabled["level"] == "green"

    ready = vm.home_state(status(signatures_on=False, signed_count=0, first_signed_seq=None), now=NOW)
    assert ready["level"] == "green"
    assert "the next entry will be the first signed" in {r["label"]: r["value"] for r in ready["details"]}["Signed entries"]

    untrusted = vm.home_state(status(signing_key_trusted=False), now=NOW)
    assert (untrusted["title"], untrusted["action"]["id"]) == ("Your signing key isn't in the anchors repo", "signing")

    unsigned = vm.home_state(status(signatures_ok=False, signatures_message="1 problem(s) from seq 1 on",
                                    signature_failures=["seq 9: not signed"]), now=NOW)
    assert (unsigned["level"], unsigned["title"]) == ("red", "Some entries aren't signed by your key")
    assert "Something without the key wrote them" in unsigned["message"]
    forged = vm.home_state(status(signatures_ok=False, signature_failures=["seq 9: the signature doesn't match the entry"]),
                           now=NOW)
    assert "don't check out" in forged["message"]
    assert {r["label"]: r["value"] for r in forged["details"]}["Signature problem"].startswith("seq 9")


@pytest.mark.parametrize("name,inp,want", [
    ("mcp__ccd_turn__update_plan", {"intro": "Fixing names", "items": []}, ("other", "Updated its task list", "Fixing names")),
    ("mcp__ccd_turn__wrap_up", {"recap": "Done."}, ("reply", "Summed up its work", "Done.")),
    ("mcp__terminal__run_in_terminal", {"command": "git status"}, ("command", "Ran a command in your terminal", "git status")),
    ("mcp__Claude_Browser__computer", {"action": "screenshot"}, ("web", "Used the built-in browser: computer", "screenshot")),
    ("mcp__1a59c906-04da-521d-bda7-7f71b9f9e01c__batch", {}, ("other", "Used a connector: batch", "")),
    ("mcp__plugin_claude-platform_docs__search_docs", {"query": "caching"},
     ("other", "Used claude platform docs: search docs", "caching")),
    ("mcp__ccd_session__start_session", {"title": "Fix CI"}, ("other", "Used the Claude app: start session", "Fix CI")),
    ("mcp__odd", {}, ("other", "Used a connector: odd", "")),
    ("SendUserFile", {"files": ["a.png", "b.png"]}, ("reply", "Sent you a file", "a.png, b.png")),
    ("AskUserQuestion", {"questions": [{"question": "Which first?"}]}, ("reply", "Asked you a question", "Which first?")),
    ("AskUserQuestion", {"questions": []}, ("reply", "Asked you a question", "")),
    ("ToolSearch", {"query": "select:Read"}, ("other", "Loaded more tools", "select:Read")),
    ("Skill", {"skill": "code-review"}, ("other", "Used a skill", "code-review")),
    ("TaskStop", {"task_id": "b1"}, ("agent", "Stopped a background task", "b1")),
    ("Grep", "not a dict", ("read", "Searched in files", "")),
    ("SomethingNew", {"endpoint_url": "https://x.test"}, ("web", "Used SomethingNew", "https://x.test")),
])
def test_tool_words(name, inp, want):
    assert vm.tool_words(name, inp) == want


def test_signing_after_a_key_was_replaced():
    st = status(signature_keys=["k1", "old1"], retired_keys={"old1": 4})
    assert {r["label"]: r["value"] for r in vm.home_state(st, now=NOW)["details"]}["Signed entries"] == \
        "since #1, by key k1 (before that, 1 replaced key); 10 signatures check out"
    bad = vm.home_state(status(signatures_ok=False,
                               signature_failures=["seq 9: signed by key old1, which was retired after seq 4"]), now=NOW)
    assert bad["level"] == "red" and "signed with a key you replaced" in bad["message"]


def test_review_line():
    assert vm.review_line(status()) == "none yet (no reviewers listed yet)"
    assert vm.review_line(status(reviews_signed=2, reviews_unsigned=1, reviewers=2, review_independent=True)) == \
        "2 signed with a reviewer key, 1 without one (2 reviewers listed; independent review is on)"
    bad = vm.home_state(status(reviews_ok=False, reviews_message="1 problem(s) with reviewer sign-offs",
                               review_failures=["seq 9: the sign-off has a reviewer signature that doesn't match the entry"]),
                        now=NOW)
    assert bad["level"] == "red" and "reviewers.jsonl" in bad["message"]
    rows = {r["label"]: r["value"] for r in bad["details"]}
    assert rows["Reviewer sign-offs"].startswith("FAILED") and rows["Review problem"].startswith("seq 9")
