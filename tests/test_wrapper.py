"""The Python wrapper: sessions, records, and traced LLM calls against a fake
OpenAI-compatible server (no real model is ever called)."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

import agent_ledger as ledger
from agent_ledger.audit import audit_sessions
from agent_ledger.canonical import canonical_json, sha256_hex
from agent_ledger.controls import load_controls
from agent_ledger.store import Ledger
from agent_ledger.verify import verify_chain


class FakeLLM(BaseHTTPRequestHandler):
    fail = False

    def log_message(self, *a):
        pass

    def do_GET(self):
        self._send(200, {"data": [{"id": "text-embedding-x"}, {"id": "fake-model-1b"}]})

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if FakeLLM.fail:
            return self._send(500, {"error": "boom"})
        last = body["messages"][-1]["content"]
        self._send(200, {"model": body["model"], "choices": [{"message": {"role": "assistant", "content": f"echo: {last}"}}],
                         "usage": {"prompt_tokens": 11, "completion_tokens": 5, "total_tokens": 16}})

    def _send(self, code, obj):
        data = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


@pytest.fixture
def llm_url():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), FakeLLM)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    FakeLLM.fail = False
    yield f"http://127.0.0.1:{srv.server_address[1]}/v1"
    srv.shutdown()


def rows(cfg, sid=None):
    with Ledger(cfg.db_path, cfg) as led:
        return [(e, json.loads(e.payload_json)) for e in led.entries(sid)]


def test_session_records_start_and_end(cfg):
    with ledger.session(agent="demo", cfg=cfg, meta={"input": "report.md"}) as s:
        assert ledger.current() is s
        ledger.record("tool_call", {"tool": "search", "input": {"q": "x"}, "status": "ok"})
        ledger.record_file_write("C:\\work\\out.md", 120)
        ledger.record_http("GET", "https://api.example.org/x", 200, 35)
        ledger.record_command("git status", 0)
    assert ledger.current() is None
    got = rows(cfg)
    assert [e.event_type for e, _ in got] == ["session_start", "tool_call", "file_write", "http_request",
                                             "command", "session_end"]
    assert {e.session_id for e, _ in got} == {s.session_id} and s.session_id.startswith("demo-")
    assert got[0][1]["meta"] == {"input": "report.md"} and got[0][0].actor == "system"
    assert got[1][0].actor == "demo"
    assert got[-1][1]["status"] == "ok" and got[-1][1]["duration_ms"] >= 0


def test_exception_is_recorded_and_reraised(cfg):
    with pytest.raises(KeyError):
        with ledger.session(agent="demo", session_id="boom", cfg=cfg):
            raise KeyError("missing")
    end = rows(cfg, "boom")[-1][1]
    assert end["status"] == "error" and "KeyError" in end["error"]


def test_helpers_are_noops_outside_a_session(cfg):
    assert ledger.record("tool_call", {"x": 1}) is None
    assert ledger.record_llm_call("http://x", {"messages": []}) is None


def test_ledger_failure_never_breaks_the_agent(cfg, tmp_path):
    bad = cfg._replace(db_path=tmp_path / "a_directory")
    (tmp_path / "a_directory").mkdir()
    with ledger.session(agent="demo", cfg=bad) as s:            # cannot open the ledger
        assert s.ledger is None
        assert ledger.record("tool_call", {"x": 1}) is None
    assert "wrapper.session(open)" in cfg.errors_log.read_text(encoding="utf-8")
    with pytest.raises(Exception):
        with ledger.session(agent="demo", cfg=bad, strict=True):
            pass


def test_traced_chat_records_hashes_usage_latency(cfg, llm_url):
    msgs = [{"role": "system", "content": "be brief"}, {"role": "user", "content": "hello"}]
    with ledger.session(agent="demo", session_id="chat", cfg=cfg):
        r = ledger.traced_chat(llm_url, msgs, max_tokens=50, temperature=0)
    assert r["content"] == "echo: hello" and r["model"] == "fake-model-1b"   # auto-picked, embeddings skipped
    e, p = [x for x in rows(cfg, "chat") if x[0].event_type == "llm_call"][0]
    assert p["model"] == "fake-model-1b" and p["status"] == "ok" and p["cached"] is False
    assert p["prompt_sha256"] == sha256_hex(canonical_json(msgs))
    assert p["response_sha256"] == sha256_hex("echo: hello")
    assert p["usage"] == {"prompt_tokens": 11, "completion_tokens": 5, "total_tokens": 16}
    assert p["latency_ms"] >= 0 and p["params"] == {"temperature": 0, "max_tokens": 50}
    assert "prompt" not in p and "hello" not in e.payload_json                # hashes only by default


def test_traced_chat_error_is_recorded_then_raised(cfg, llm_url):
    FakeLLM.fail = True
    with ledger.session(agent="demo", session_id="err", cfg=cfg):
        with pytest.raises(Exception):
            ledger.traced_chat(llm_url, [{"role": "user", "content": "x"}], model="fake-model-1b")
    p = [p for e, p in rows(cfg, "err") if e.event_type == "llm_call"][0]
    assert p["status"] == "error" and "500" in p["error"] and p["response_sha256"] is None


def test_include_text_is_redacted(cfg, llm_url):
    secret = "sk-" + "proj-" + "A1b2C3d4E5f6G7h8I9j0K1l2"
    with ledger.session(agent="demo", session_id="txt", cfg=cfg):
        ledger.traced_chat(llm_url, [{"role": "user", "content": f"key {secret}"}], model="m", include_text=True)
    e, p = [x for x in rows(cfg, "txt") if x[0].event_type == "llm_call"][0]
    assert secret not in e.payload_json and p["prompt"][0]["content"].startswith("key [REDACTED")


def test_trace_llm_decorator(cfg):
    calls = []

    @ledger.trace_llm("http://localhost:1234/v1")
    def post(payload):
        calls.append(payload)
        return {"model": "m", "choices": [{"message": {"content": "{}"}}], "usage": {"total_tokens": 3}}

    payload = {"model": "m", "messages": [{"role": "user", "content": "q"}], "response_format": {"type": "json_schema"}}
    with ledger.session(agent="demo", session_id="dec", cfg=cfg):
        assert post(payload)["model"] == "m"
    assert calls == [payload]
    p = [p for e, p in rows(cfg, "dec") if e.event_type == "llm_call"][0]
    assert p["params"]["response_format"] == "json_schema" and p["usage"] == {"total_tokens": 3}
    assert post(payload)                                           # no session: still works, records nothing


def test_threads_share_a_session(cfg):
    with ledger.session(agent="demo", session_id="thr", cfg=cfg) as s:
        ts = [threading.Thread(target=lambda i=i: [s.tool("t", {"i": i, "j": j}) for j in range(20)]) for i in range(4)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
    with Ledger(cfg.db_path, cfg) as led:
        assert verify_chain(led.conn).ok and led.count() == 82


def test_wrapper_session_audits_cleanly(cfg):
    with ledger.session(agent="demo", session_id="aud", cwd="C:\\work\\demo", cfg=cfg) as s:
        s.file_write("C:\\work\\demo\\out.md", 10)
        s.http("GET", "https://api.github.com/repos/x/y", 200, 50)
        s.llm_call("http://localhost:1234/v1", {"model": "m", "messages": []},
                   {"model": "m", "choices": [{"message": {"content": "ok"}}]}, 100)
    with Ledger(cfg.db_path, cfg) as led:
        _chain, (a,) = audit_sessions(led, ["aud"], load_controls())
    assert {r.id: r.result for r in a.results} == {c: "PASS" for c in ("C1", "C2", "C3", "C4", "C5", "C6")}
