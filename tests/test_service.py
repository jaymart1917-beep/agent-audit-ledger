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
    from agent_ledger import hooksetup
    assert service.ALL_PROJECTS not in service.hooks_found()
    hooksetup.install()
    assert service.ALL_PROJECTS in service.hooks_found()


def test_recording_health(ledger, cfg):
    ledger.append("cc-1", "claude-code", "tool_call", "claude", {"i": 1})
    ledger.append("cv-1", "claim-verifier", "llm_call", "claim-verifier", {"i": 2})
    ledger.append("cc-1", "agent-ledger", "signoff", "reviewer:Pat", {"i": 3})   # not activity
    h = service.recording_health(cfg=cfg, settings_files=[])
    assert [r["agent"] for r in h["last"]] == ["claim-verifier", "claude-code"]
    assert h["errors"] == [] and h["hooks"] == [] and h["days"] == 7 and h["projects"] == []
    for sid, cwd in (("a", "C:\\work\\alpha"), ("b", "C:/work/beta"), ("c", "C:\\work\\alpha")):
        ledger.append(sid, "claude-code", "SessionStart", "system", {"cwd": cwd})
    assert service.recording_health(cfg=cfg, settings_files=[])["projects"] == ["alpha", "beta"]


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


# --- Back up now -----------------------------------------------------------------------------

def _git_env(monkeypatch):
    for k, v in GIT_ENV.items():
        monkeypatch.setenv(k, v)


def test_back_up_now_anchors_commits_and_pushes(ledger, cfg, anchors_repo, monkeypatch):
    _git_env(monkeypatch)
    fill(ledger, 3)
    r = service.back_up_now(cfg=cfg)
    assert (r.anchored, r.anchor_seq, r.committed, r.push_tried, r.pushed, r.reason, r.pushed_count) == \
        (True, 3, True, True, True, "", 1)
    assert r.status.state == "up-to-date"
    again = service.back_up_now(cfg=cfg)
    assert (again.anchored, again.committed, again.push_tried, again.reason) == (False, False, False, "nothing-to-push")


def test_back_up_now_commits_a_leftover_anchor(ledger, cfg, anchors_repo, monkeypatch):
    _git_env(monkeypatch)
    fill(ledger, 2)
    write_anchor(ledger.conn, cfg.anchors_path)        # written but never committed (a failed commit earlier)
    r = service.back_up_now(cfg=cfg)
    assert (r.anchored, r.committed, r.pushed) == (False, True, True)


def test_back_up_now_without_github(ledger, cfg, tmp_path, monkeypatch):
    _git_env(monkeypatch)
    fill(ledger, 2)
    r = service.back_up_now(cfg=cfg)                    # anchors folder isn't a git repo at all
    assert (r.anchored, r.committed, r.push_tried, r.reason) == (True, False, False, "not-a-repo")
    git("init", "-q", "-b", "main", str(cfg.anchors_path.parent))
    fill(ledger, 1)
    r = service.back_up_now(cfg=cfg)                    # a repo, but no GitHub remote
    assert (r.anchored, r.committed, r.reason) == (True, True, "no-upstream")


def test_back_up_now_when_github_is_ahead_or_unreachable(tmp_path, ledger, cfg, anchors_repo, monkeypatch):
    _git_env(monkeypatch)
    _push_from_other_clone(tmp_path, tmp_path / "remote.git")
    service.fetch_anchors(cfg.anchors_path)
    fill(ledger, 2)
    r = service.back_up_now(cfg=cfg)
    assert (r.committed, r.push_tried, r.reason) == (True, False, "diverged")

    git("remote", "set-url", "origin", str(tmp_path / "gone.git"), cwd=anchors_repo)
    git("reset", "-q", "--hard", "origin/main", cwd=anchors_repo)    # back in step, so a push is tried
    fill(ledger, 1)
    r = service.back_up_now(cfg=cfg)
    assert (r.push_tried, r.pushed, r.reason) == (True, False, "push-failed") and r.push_output


def test_back_up_now_refuses_broken_chain_and_public_folder(ledger, cfg, anchors_repo, monkeypatch, tmp_path):
    fill(ledger, 3)
    public = ROOT / "anchors" / "pytest-should-not-exist.jsonl"
    cfg_public = cfg._replace(anchors_path=public)
    with pytest.raises(ValueError, match="inside this project"):
        service.back_up_now(cfg=cfg_public)
    assert not public.exists()
    bypass_triggers(ledger.conn)
    ledger.conn.execute("UPDATE entries SET payload_json = '{\"i\":9}' WHERE seq = 2")
    ledger.conn.commit()
    with pytest.raises(ValueError, match="broken"):
        service.back_up_now(cfg=cfg)
    assert not cfg.anchors_path.exists()


def test_push_status_reports_oldest_unpushed(ledger, cfg, anchors_repo, monkeypatch):
    fill(ledger, 1)
    _commit_head_anchor(ledger, cfg, monkeypatch)
    ps = service.push_status(anchors_repo)
    assert ps.state == "ahead" and ps.oldest_unpushed and ps.oldest_unpushed[:4].isdigit()


def test_refuse_public_anchors_allows_a_nested_private_repo(tmp_path, monkeypatch):
    proj = tmp_path / "proj"
    git("init", "-q", "-b", "main", str(proj))
    monkeypatch.setattr(service, "ROOT", proj)
    with pytest.raises(ValueError, match="inside this project"):
        service.refuse_public_anchors(proj / "anchors" / "anchors.jsonl")      # part of the public repo
    nested = proj / "my-tests" / "anchors"
    git("init", "-q", "-b", "main", str(nested))
    service.refuse_public_anchors(nested / "anchors.jsonl")                    # its own repo: allowed
    service.refuse_public_anchors(tmp_path / "elsewhere" / "anchors.jsonl")    # outside: allowed


# --- trusted timestamps in Back up now -------------------------------------------------------------

TSA_REPLY = (Path(__file__).parent / "fixtures" / "tsa" / "timestamp.sectigo.com.tsr").read_bytes()


def _fake_tsa(monkeypatch, fail=False):
    """Stand in for the authority: return a saved real reply (for another hash) or fail."""
    from agent_ledger import timestamp as ts

    def fake(digest, url, timeout=15):
        if fail:
            raise OSError("offline")
        tok = ts.parse_response(TSA_REPLY)
        return TSA_REPLY, tok, ts.check_token(tok)
    monkeypatch.setattr(ts, "request", fake)


def test_back_up_now_timestamps_and_commits_the_token(ledger, cfg, anchors_repo, monkeypatch):
    _git_env(monkeypatch)
    _fake_tsa(monkeypatch)
    fill(ledger, 3)
    r = service.back_up_now(cfg=cfg)
    assert r.pushed and r.timestamp["seq"] == 3 and r.timestamp["tsa_url"] == "http://timestamp.digicert.com"
    files = git("ls-files", cwd=anchors_repo).stdout.split()
    assert "timestamps/timestamps.jsonl" in files and "timestamps/seq-00000003-timestamp.digicert.com.tsr" in files
    assert "timestamped by timestamp.digicert.com" in git("log", "-1", "--format=%s", cwd=anchors_repo).stdout
    again = service.back_up_now(cfg=cfg)
    assert again.timestamp is None and again.reason == "nothing-to-push"
    # the saved reply is for another hash, so the check against this ledger must fail loudly
    st = service.get_status(cfg=cfg)
    assert not st.timestamps_ok and not st.ok and "different hash" in st.timestamp_failures[0]


def test_back_up_now_when_no_authority_answers(ledger, cfg, anchors_repo, monkeypatch):
    _git_env(monkeypatch)
    _fake_tsa(monkeypatch, fail=True)
    fill(ledger, 2)
    r = service.back_up_now(cfg=cfg)
    assert r.pushed and r.timestamp is None and "offline" in r.timestamp_error
    _fake_tsa(monkeypatch)
    later = service.back_up_now(cfg=cfg)                  # nothing new to anchor; it still gets the timestamp
    assert (later.anchored, later.committed, later.pushed) == (False, True, True) and later.timestamp


def test_timestamps_off_in_config(ledger, cfg, anchors_repo, monkeypatch):
    _git_env(monkeypatch)
    _fake_tsa(monkeypatch)
    fill(ledger, 2)
    r = service.back_up_now(cfg=cfg._replace(timestamp_enabled=False))
    assert r.timestamp is None and r.timestamp_error == "" and r.pushed


def test_back_up_now_commits_the_signing_key(ledger, cfg, anchors_repo, monkeypatch, tmp_path):
    _git_env(monkeypatch)
    _fake_tsa(monkeypatch, fail=True)
    cfg = cfg._replace(signing_key_path=tmp_path / "home" / "signing-key.json")
    service.enable_signing(cfg)
    fill(ledger, 2)
    r = service.back_up_now(cfg=cfg)
    assert r.committed and r.pushed
    assert "signing-keys.jsonl" in git("ls-files", cwd=anchors_repo).stdout.split()


def test_back_up_now_commits_the_reviewer_list(ledger, cfg, anchors_repo, monkeypatch, tmp_path):
    _git_env(monkeypatch)
    _fake_tsa(monkeypatch, fail=True)
    cfg = cfg._replace(reviewer_key_path=tmp_path / "rev" / "reviewer-key.json")
    service.add_reviewer("Dana Reviewer", cfg)
    fill(ledger, 1)
    r = service.back_up_now(cfg=cfg)
    assert r.committed and r.pushed
    assert "reviewers.jsonl" in git("ls-files", cwd=anchors_repo).stdout.split()
