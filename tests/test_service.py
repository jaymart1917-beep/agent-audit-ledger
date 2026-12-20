"""Non-GUI logic behind the desktop app (agent_ledger/service.py)."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from agent_ledger import service
from agent_ledger.anchor import commit_anchor, write_anchor
from agent_ledger.config import ROOT
from agent_ledger.store import Ledger

from conftest import bypass_triggers, fill

GIT_ENV = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid",
           "GIT_TERMINAL_PROMPT": "0"}


def git(*args, cwd=None):
    return subprocess.run(["git", *args], cwd=cwd, env=GIT_ENV, capture_output=True, text=True, check=True)


@pytest.fixture
def anchors_repo(tmp_path, cfg):
    """A private anchors repo with a local bare 'origin', like ledger-anchors."""
    repo, bare = cfg.anchors_path.parent, tmp_path / "remote.git"
    repo.mkdir(parents=True)
    git("init", "-q", "-b", "main", str(repo))
    git("init", "-q", "--bare", str(bare))
    (repo / "README.md").write_text("anchors\n", encoding="utf-8")
    git("add", "README.md", cwd=repo)
    git("commit", "-q", "-m", "start", cwd=repo)
    git("remote", "add", "origin", str(bare), cwd=repo)
    git("push", "-q", "-u", "origin", "main", cwd=repo)
    return repo


def _commit_head_anchor(led, cfg, monkeypatch):
    for k, v in GIT_ENV.items():
        monkeypatch.setenv(k, v)
    anchor, _ = write_anchor(led.conn, cfg.anchors_path)
    commit_anchor(cfg.anchors_path, anchor)


def test_status_clean_chain_with_anchor(ledger, cfg):
    fill(ledger, 4)
    write_anchor(ledger.conn, cfg.anchors_path)
    st = service.get_status(cfg=cfg)
    assert (st.count, st.head_seq, st.chain_ok, st.anchors_ok) == (4, 4, True, True)
    assert st.last_anchor_seq == 4 and st.last_anchor_at
    assert st.head_hash == ledger.head()[1] and st.ok
    assert st.push.state == "not-a-repo"          # anchors folder is not a git repo here


def test_status_without_anchors_is_not_ok(ledger, cfg):
    fill(ledger, 2)
    st = service.get_status(cfg=cfg)
    assert st.chain_ok and not st.anchors_ok and not st.ok and st.last_anchor_seq is None


def test_status_reports_broken_chain(ledger, cfg):
    fill(ledger, 5)
    bypass_triggers(ledger.conn)
    ledger.conn.execute("UPDATE entries SET payload_json = '{\"i\":99}' WHERE seq = 3")
    ledger.conn.commit()
    st = service.get_status(cfg=cfg)
    assert not st.chain_ok and st.first_broken_seq == 3 and st.problems
    assert set(st.missing_triggers) == {"entries_no_update", "entries_no_delete", "entries_chain_insert"}


def test_push_status_and_push(ledger, cfg, anchors_repo, monkeypatch):
    assert service.push_status(anchors_repo).state == "up-to-date"
    fill(ledger, 3)
    _commit_head_anchor(ledger, cfg, monkeypatch)
    ps = service.push_status(anchors_repo)
    assert (ps.state, ps.ahead, ps.upstream) == ("ahead", 1, "origin/main")
    assert service.get_status(cfg=cfg).push.ahead == 1

    r = service.push_anchors(cfg.anchors_path)
    assert r.ok, r.output
    assert "git -C" in r.output and "push" in r.output
    assert r.status.state == "up-to-date"


def test_push_status_without_upstream(tmp_path):
    repo = tmp_path / "solo"
    git("init", "-q", "-b", "main", str(repo))
    assert service.push_status(repo).state == "no-upstream"
    assert service.push_status(tmp_path / "missing").state == "not-a-repo"


def test_push_failure_is_reported_not_raised(ledger, cfg, anchors_repo, monkeypatch, tmp_path):
    fill(ledger, 2)
    _commit_head_anchor(ledger, cfg, monkeypatch)
    git("remote", "set-url", "origin", str(tmp_path / "gone.git"), cwd=anchors_repo)
    r = service.push_anchors(cfg.anchors_path)
    assert not r.ok and r.output


def test_push_refuses_this_projects_repo():
    with pytest.raises(RuntimeError, match="refusing"):
        service.push_anchors(ROOT / "anchors" / "anchors.jsonl")


def test_push_refuses_non_repo(cfg):
    cfg.anchors_path.parent.mkdir(parents=True)
    with pytest.raises(RuntimeError, match="not a git repository"):
        service.push_anchors(cfg.anchors_path)


def test_sessions_report_and_signoff(ledger, cfg, tmp_path):
    fill(ledger, 3, session="alpha-111")
    fill(ledger, 2, session="beta-222")
    rows = service.list_sessions(cfg=cfg)
    assert [(r.session_id, r.entries, r.signoff) for r in rows] == [("alpha-111", 3, ""), ("beta-222", 2, "")]

    out = tmp_path / "reports"
    rep = service.make_session_report("alpha", cfg=cfg, out_dir=out)      # unique prefix works
    assert rep.path == out / "alpha-111.md" and rep.path.is_file()
    assert rep.sessions == 1 and rep.chain_ok
    assert "Agent audit report: session alpha-111" in rep.path.read_text(encoding="utf-8")

    so = service.sign_off("alpha-111", "Test Reviewer", "approved", "looks fine", rep.path, cfg=cfg)
    assert so.seq == 6 and so.conclusion_label == "Approved" and so.reviewer == "Test Reviewer"
    assert [r.signoff for r in service.list_sessions(cfg=cfg)] == ["Approved", ""]


def test_signoff_refusals(ledger, cfg, tmp_path):
    fill(ledger, 2, session="gamma")
    with pytest.raises(ValueError, match="reviewer"):
        service.sign_off("gamma", "  ", "approved", cfg=cfg)
    with pytest.raises(FileNotFoundError):
        service.sign_off("gamma", "R", "approved", report_path=tmp_path / "nope.md", cfg=cfg)
    rep = service.make_session_report("gamma", cfg=cfg, out_dir=tmp_path)
    fill(ledger, 1, session="gamma")                                     # new activity after the report
    with pytest.raises(ValueError):
        service.sign_off("gamma", "R", "approved", report_path=rep.path, cfg=cfg)
    with pytest.raises(LookupError):
        service.make_session_report("no-such-session", cfg=cfg, out_dir=tmp_path)


def test_report_path_for_is_safe():
    p = service.report_path_for("a/b:c", Path("x"))
    assert p.parent == Path("x") and "/" not in p.name and ":" not in p.name


# --- GitHub check, unanchored entries, recording health --------------------------------

def _push_from_other_clone(tmp_path, bare, name="other.txt"):
    other = tmp_path / "other-clone"
    if not other.exists():
        git("clone", "-q", "-b", "main", str(bare), str(other))
    (other / name).write_text("x\n", encoding="utf-8")
    git("add", name, cwd=other)
    git("commit", "-q", "-m", name, cwd=other)
    git("push", "-q", "origin", "HEAD:main", cwd=other)


def test_fetch_shows_behind_and_diverged(tmp_path, cfg, ledger, anchors_repo, monkeypatch):
    bare = tmp_path / "remote.git"
    _push_from_other_clone(tmp_path, bare)
    assert service.push_status(anchors_repo).state == "up-to-date"      # local refs don't know yet
    assert service.fetch_anchors(cfg.anchors_path) == (True, "fetched")
    ps = service.push_status(anchors_repo)
    assert (ps.state, ps.behind, ps.ahead) == ("behind", 1, 0)

    fill(ledger, 2)
    _commit_head_anchor(ledger, cfg, monkeypatch)
    ps = service.push_status(anchors_repo)
    assert (ps.state, ps.ahead, ps.behind) == ("diverged", 1, 1)
    r = service.push_anchors(cfg.anchors_path)
    assert not r.ok and "rejected" in r.output.lower()


def test_fetch_without_upstream_or_remote(tmp_path, cfg):
    repo = cfg.anchors_path.parent
    git("init", "-q", "-b", "main", str(repo))
    assert service.fetch_anchors(cfg.anchors_path) == (False, "no upstream branch set")
    git("remote", "add", "origin", str(tmp_path / "gone.git"), cwd=repo)
    git("config", "branch.main.remote", "origin", cwd=repo)
    git("config", "branch.main.merge", "refs/heads/main", cwd=repo)
    ok, msg = service.fetch_anchors(cfg.anchors_path)
    assert not ok and msg


def test_status_unanchored_since(ledger, cfg):
    fill(ledger, 3)
    assert service.get_status(cfg=cfg).unanchored_since == ledger.conn.execute(
        "SELECT ts FROM entries WHERE seq = 1").fetchone()[0]
    write_anchor(ledger.conn, cfg.anchors_path)
    assert service.get_status(cfg=cfg).unanchored_since is None
    fill(ledger, 2)
    st = service.get_status(cfg=cfg)
    assert st.unanchored_since == ledger.conn.execute("SELECT ts FROM entries WHERE seq = 4").fetchone()[0]


def test_recent_errors_skips_app_and_old(tmp_path):
    import json
    from datetime import datetime, timezone
    log = tmp_path / "errors.log"
    lines = [
        {"ts": "2026-12-01T10:00:00Z", "stage": "hook", "error": "ValueError: old"},
        {"ts": "2026-12-19T10:00:00Z", "stage": "hook", "error": "JSONDecodeError: bad input C:/secret/path"},
        {"ts": "2026-12-19T11:00:00Z", "source": "app_web", "where": "home", "error": "LookupError: x"},
        {"ts": "2026-12-19T12:00:00Z", "stage": "auto_anchor", "reason": "chain broken"},
    ]
    log.write_text("\n".join(json.dumps(l) for l in lines) + "\nnot json\n", encoding="utf-8")
    got = service.recent_errors(log, datetime(2026, 12, 12, tzinfo=timezone.utc))
    assert got == [{"ts": "2026-12-19T10:00:00Z", "stage": "hook", "kind": "JSONDecodeError"},
                   {"ts": "2026-12-19T12:00:00Z", "stage": "auto_anchor", "kind": "problem"}]
    assert service.recent_errors(tmp_path / "missing.log", datetime(2026, 1, 1, tzinfo=timezone.utc)) == []


def test_hooks_found(tmp_path):
    proj, user = tmp_path / "p.json", tmp_path / "u.json"
    proj.write_text('{"hooks": {"Stop": [{"hooks": [{"args": ["-S", "ledger_hook.py"]}]}]}}', encoding="utf-8")
    user.write_text('{"model": "x"}', encoding="utf-8")
    files = [("this project", proj), ("this project", tmp_path / "missing.json"), ("your user settings", user)]
    assert service.hooks_found(files) == ["this project"]
    assert service.hooks_found([]) == []
    # the real project registers the hook (that's what the ledger dogfoods)
    assert "this project" in service.hooks_found()


def test_recording_health(ledger, cfg):
    ledger.append("cc-1", "claude-code", "tool_call", "claude", {"i": 1})
    ledger.append("cv-1", "claim-verifier", "llm_call", "claim-verifier", {"i": 2})
    ledger.append("cc-1", "agent-ledger", "signoff", "reviewer:Pat", {"i": 3})   # not activity
    h = service.recording_health(cfg=cfg, settings_files=[])
    assert [r["agent"] for r in h["last"]] == ["claim-verifier", "claude-code"]
    assert h["errors"] == [] and h["hooks"] == [] and h["days"] == 7


def test_change_stamp(ledger, cfg):
    first = service.change_stamp(cfg=cfg)
    assert first["head"] == 0 and first["session_last"] == 0
    fill(ledger, 3, session="s1")
    fill(ledger, 2, session="s2")
    now = service.change_stamp("s1", cfg=cfg)
    assert now["head"] == 5 and now["session_last"] == 3 and now["stamp"] != first["stamp"]
    assert service.change_stamp("s1", cfg=cfg)["stamp"] == now["stamp"]          # nothing new, same stamp
    cfg.errors_log.write_text("x\n", encoding="utf-8")
    assert service.change_stamp(cfg=cfg)["stamp"] != now["stamp"]               # a new hook error counts too


def test_change_stamp_without_a_ledger(tmp_path):
    from conftest import make_cfg
    assert service.change_stamp(cfg=make_cfg(tmp_path / "none"))["head"] == 0
