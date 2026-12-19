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
                last_anchor_at="2026-12-19T10:00:00Z", push=PushStatus("up-to-date", message="up to date"))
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
    ({"push": PushStatus("ahead", 3, "origin/main", "3 commit(s) not pushed")}, "amber", "push", "Anchors not pushed yet"),
    ({"push": PushStatus("no-upstream")}, "amber", "settings", "Anchors aren't backed up off this PC"),
    ({"chain_ok": False, "first_broken_seq": 4}, "red", "verify", "Something changed in the log"),
    ({"anchors_ok": False, "anchor_failures": ["seq 5 mismatch"]}, "red", "verify", "The log doesn't match its anchors"),
    ({"anchors_ok": False, "last_anchor_seq": None}, "amber", "anchor", "No anchors saved yet"),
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
    assert clean["badge"]["kind"] == "review" and clean["badge"]["label"] == "Needs review"
    assert exc["badge"]["kind"] == "exceptions" and exc["exceptions"] == 7
    assert exc["actions"] == 8 and exc["prompts"] == 1 and exc["when"].startswith("Today, ")
    assert claim["actions"] >= 4                       # wrapper events count as actions

    out = tmp_path / "reports"
    rep = service.make_session_report("synthetic-clean-0001", cfg=synthetic, out_dir=out)
    service.sign_off("synthetic-clean-0001", "Pat", "approved", "", rep.path, cfg=synthetic)
    audit, _ = service.audit_one("synthetic-clean-0001", cfg=synthetic)
    b = vm.session_badge(audit)
    assert (b["kind"], b["label"], b["sub"]) == ("signed", "Signed off", "Approved by Pat")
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
