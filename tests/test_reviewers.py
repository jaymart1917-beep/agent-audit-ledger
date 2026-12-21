"""Separate reviewers: their own keys, signed sign-offs, and separation of duties."""
from __future__ import annotations

import json

import pytest

from agent_ledger import hooks, identity, reviewers, service, signing
from agent_ledger.store import Ledger, missing_triggers
from conftest import bypass_triggers, fill


@pytest.fixture
def rcfg(cfg, tmp_path):
    return cfg._replace(reviewer_key_path=tmp_path / "dana" / "reviewer-key.json")


def as_user(monkeypatch, user: str, computer: str = "PC-1"):
    monkeypatch.setenv("USERNAME", user)
    monkeypatch.setenv("COMPUTERNAME", computer)


def session(led: Ledger, sid: str, operator: str | None):
    payload = {"session_id": sid, "hook_event_name": "SessionStart", "source": "startup"}
    if operator is not None:
        payload["operator_account"] = operator
    led.append(sid, "claude-code", "SessionStart", "system", payload)
    fill(led, 2, session=sid)


def report(cfg, sid, tmp_path):
    return service.make_session_report(sid, cfg=cfg, out_dir=tmp_path / "reports").path


def test_account_id(monkeypatch):
    as_user(monkeypatch, "Alex")
    a = identity.account_id()
    assert len(a) == 16 and int(a, 16) >= 0
    as_user(monkeypatch, "ALEX", "pc-1")
    assert identity.account_id() == a                          # case doesn't matter
    as_user(monkeypatch, "Sam")
    assert identity.account_id() != a


def test_the_hook_records_who_ran_the_session(cfg, monkeypatch):
    as_user(monkeypatch, "Alex")
    hooks.handle(json.dumps({"session_id": "h1", "hook_event_name": "SessionStart", "source": "startup"}).encode(), cfg)
    hooks.handle(json.dumps({"session_id": "h1", "hook_event_name": "Stop"}).encode(), cfg)
    with Ledger(cfg.db_path, cfg) as led:
        assert reviewers.operators(led.conn) == {"h1": identity.account_id()}
        stop = json.loads(led.conn.execute("SELECT payload_json FROM entries WHERE seq = 2").fetchone()[0])
    assert "operator_account" not in stop                      # only on session start


def test_add_reviewer(rcfg, tmp_path, monkeypatch):
    as_user(monkeypatch, "Dana")
    r = service.add_reviewer("  Dana   Reviewer ", rcfg)
    assert r["name"] == "Dana Reviewer" and r["created"] and not r["already"]
    listed = reviewers.registered_reviewers(rcfg.anchors_path)
    assert list(listed) == [r["reviewer_id"]] and listed[r["reviewer_id"]]["account"] == identity.account_id()
    again = service.add_reviewer("Another Name", rcfg)          # same account, same key: unchanged
    assert again["already"] and again["name"] == "Dana Reviewer" and len(reviewers.registered_reviewers(rcfg.anchors_path)) == 1
    other = rcfg._replace(reviewer_key_path=tmp_path / "sam" / "reviewer-key.json")
    with pytest.raises(ValueError, match="already a reviewer called"):
        service.add_reviewer("dana reviewer", other)
    with pytest.raises(ValueError, match="name is required"):
        service.add_reviewer("   ", other)
    public = service.ROOT / "anchors" / "pytest-should-not-exist.jsonl"
    with pytest.raises(ValueError, match="inside this project"):
        service.add_reviewer("Sam", other._replace(anchors_path=public))
    assert not reviewers.reviewers_path(public).exists()


def test_signed_sign_off(rcfg, tmp_path, monkeypatch):
    as_user(monkeypatch, "Dana")
    me = service.add_reviewer("Dana Reviewer", rcfg)
    with Ledger(rcfg.db_path, rcfg) as led:
        session(led, "s1", operator="someone-else")
    path = report(rcfg, "s1", tmp_path)
    with pytest.raises(ValueError, match="belongs to Dana Reviewer"):
        service.sign_off("s1", "Not Dana", "approved", report_path=path, cfg=rcfg)
    so = service.sign_off("s1", "", "approved", "ok", report_path=path, cfg=rcfg)   # the name comes from the key
    assert so.reviewer == "Dana Reviewer"
    with Ledger(rcfg.db_path, rcfg) as led:
        payload = json.loads(led.conn.execute("SELECT payload_json FROM entries WHERE seq = ?", (so.seq,)).fetchone()[0])
        assert payload["reviewer_id"] == me["reviewer_id"]
        assert led.conn.execute("SELECT seq, reviewer_id FROM review_signatures").fetchall() == [(so.seq, me["reviewer_id"])]
        r = reviewers.verify_reviews(led.conn, reviewers.registered_reviewers(rcfg.anchors_path))
    assert r.ok and (r.signed, r.unsigned) == (1, 0)
    assert r.by_seq[so.seq] == dict(state="signed", text=f"Signed with Dana Reviewer's reviewer key {me['reviewer_id']}",
                                     independent="yes")
    st = service.get_status(cfg=rcfg)
    assert st.reviews_ok and st.reviews_signed == 1 and st.reviewers == 1 and st.me_reviewer["name"] == "Dana Reviewer"


def test_unsigned_sign_offs_still_work_unless_independent(cfg, tmp_path):
    with Ledger(cfg.db_path, cfg) as led:
        session(led, "s1", operator=None)
    path = report(cfg, "s1", tmp_path)
    with pytest.raises(ValueError, match="needs a reviewer key"):
        service.sign_off("s1", "Pat", "approved", report_path=path, cfg=cfg._replace(review_independent=True))
    service.sign_off("s1", "Pat", "approved", report_path=path, cfg=cfg)
    r = service.review_check(cfg=cfg)
    assert r.ok and (r.signed, r.unsigned) == (0, 1) and "without one" not in r.message


def test_independent_review_refuses_your_own_session(rcfg, tmp_path, monkeypatch):
    cfg = rcfg._replace(review_independent=True)
    as_user(monkeypatch, "Dana")
    service.add_reviewer("Dana Reviewer", cfg)
    mine = identity.account_id()
    with Ledger(cfg.db_path, cfg) as led:
        session(led, "mine", operator=mine)
        session(led, "theirs", operator="0123456789abcdef")
    with pytest.raises(ValueError, match="your Windows account ran this session"):
        service.sign_off("mine", "", "approved", report_path=report(cfg, "mine", tmp_path), cfg=cfg)
    so = service.sign_off("theirs", "", "approved", report_path=report(cfg, "theirs", tmp_path), cfg=cfg)
    assert service.review_check(cfg=cfg).by_seq[so.seq]["independent"] == "yes"

    # a self-review recorded while independence was off is flagged once it is on
    so2 = service.sign_off("mine", "", "approved", report_path=report(cfg, "mine", tmp_path),
                           cfg=cfg._replace(review_independent=False))
    off = service.review_check(cfg=cfg._replace(review_independent=False))
    assert off.ok and off.by_seq[so2.seq]["independent"] == "no"
    on = service.review_check(cfg=cfg)
    assert not on.ok and on.failures == (f"seq {so2.seq}: Dana Reviewer signed off a session their own account ran",)
    from agent_ledger import viewmodel as vm
    from agent_ledger.anchor import write_anchor
    with Ledger(cfg.db_path, cfg) as led:
        write_anchor(led.conn, cfg.anchors_path)                 # Home's "never anchored" comes first
    st = service.get_status(cfg=cfg)
    home = vm.home_state(st)
    assert home["level"] == "red" and home["title"] == "A reviewer sign-off doesn't check out"
    assert "their own Windows account ran" in home["message"]


def test_tampered_or_unknown_reviewer_signatures(rcfg, tmp_path, monkeypatch):
    as_user(monkeypatch, "Dana")
    me = service.add_reviewer("Dana Reviewer", rcfg)
    with Ledger(rcfg.db_path, rcfg) as led:
        session(led, "s1", operator=None)
    so = service.sign_off("s1", "", "approved", report_path=report(rcfg, "s1", tmp_path), cfg=rcfg)
    people = reviewers.registered_reviewers(rcfg.anchors_path)
    with Ledger(rcfg.db_path, rcfg) as led:
        assert reviewers.verify_reviews(led.conn, {}).failures == (
            f"seq {so.seq}: the sign-off is signed by reviewer key {me['reviewer_id']}, which isn't in reviewers.jsonl",)
        led.conn.execute("DROP TRIGGER review_signatures_no_update")
        sig = led.conn.execute("SELECT sig FROM review_signatures").fetchone()[0]
        led.conn.execute("UPDATE review_signatures SET sig = ?", (sig[::-1],))
        assert reviewers.verify_reviews(led.conn, people).failures == (
            f"seq {so.seq}: the sign-off has a reviewer signature that doesn't match the entry",)
        led.conn.execute("UPDATE review_signatures SET sig = ?", (sig,))
        bypass_triggers(led.conn)                               # rename the reviewer in the stored entry
        p = json.loads(led.conn.execute("SELECT payload_json FROM entries WHERE seq = ?", (so.seq,)).fetchone()[0])
        led.conn.execute("UPDATE entries SET payload_json = ? WHERE seq = ?",
                         (json.dumps({**p, "reviewer": "Mallory"}), so.seq))
        r = reviewers.verify_reviews(led.conn, people)
        assert r.failures == (f"seq {so.seq}: the sign-off names 'Mallory', but key {me['reviewer_id']} belongs to 'Dana Reviewer'",)


def test_a_sign_off_naming_a_key_without_its_signature(cfg):
    with Ledger(cfg.db_path, cfg) as led:
        fill(led, 1)
        led.append("s1", "agent-ledger", "signoff", "reviewer:x", {"reviewer": "x", "reviewer_id": "abcd" * 4})
        r = reviewers.verify_reviews(led.conn, {})
    assert r.failures == ("seq 2: names reviewer key abcdabcdabcdabcd but isn't signed by it",)


def test_review_signatures_table_rules(cfg, tmp_path):
    rev = signing.create_key(tmp_path / "r.json", "now")
    with Ledger(cfg.db_path, cfg) as led:
        fill(led, 1)
        with pytest.raises(Exception, match="only be added to a sign-off"):
            led.append("s1", "test-agent", "note", "x", {}, cosigner=rev)       # not a sign-off
        assert led.count() == 1                                                  # nothing half-written
        led.append("s1", "agent-ledger", "signoff", "reviewer:x", {"reviewer": "x"}, cosigner=rev)
        for sql in ("UPDATE review_signatures SET sig = 'x'", "DELETE FROM review_signatures",
                    "INSERT INTO review_signatures VALUES (1, 'k', 'x')"):
            with pytest.raises(Exception, match="append-only|sign-off"):
                led.conn.execute(sql)
        assert missing_triggers(led.conn) == []
        led.conn.execute("DROP TRIGGER review_signatures_no_delete")
        assert missing_triggers(led.conn) == ["review_signatures_no_delete"]


def test_report_shows_the_reviewer_rows(rcfg, tmp_path, monkeypatch):
    as_user(monkeypatch, "Dana")
    me = service.add_reviewer("Dana Reviewer", rcfg)
    with Ledger(rcfg.db_path, rcfg) as led:
        session(led, "s1", operator="0123456789abcdef")
    service.sign_off("s1", "", "approved", report_path=report(rcfg, "s1", tmp_path), cfg=rcfg)
    text = report(rcfg, "s1", tmp_path).read_text(encoding="utf-8")
    assert "| Reviewer sign-offs | OK: 1 signed by a reviewer key |" in text
    assert f"| Reviewer key | OK: Signed with Dana Reviewer's reviewer key {me['reviewer_id']} |" in text
    assert "| Independent review | Yes: the reviewer's Windows account didn't run this session |" in text
