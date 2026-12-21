"""Record your own Python agents into the ledger.

    import agent_ledger as ledger

    with ledger.session(agent="claim-verifier"):
        ledger.record("tool_call", {"tool": "search", "input": {...}, "status": "ok"})
        reply = ledger.traced_chat("http://localhost:1234/v1", messages)

Rules, same as the Claude Code hook: recording must never break the agent.
Every ledger failure is logged to errors.log and swallowed (pass strict=True
to raise instead). Outside a session, the module-level helpers do nothing, so
instrumented code still runs unchanged when no session is open.

Event types written here (the controls understand all of them):
  session_start, session_end, tool_call, file_write, command, http_request, llm_call
"""

from __future__ import annotations

import contextvars
import functools
import os
import secrets
import sys
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone

from .canonical import canonical_json, sha256_hex
from .config import Config, load_config
from .store import Entry, Ledger

_current: contextvars.ContextVar["Recorder | None"] = contextvars.ContextVar("agent_ledger_session", default=None)


def _log(cfg: Config | None, stage: str, exc: BaseException) -> None:
    from .hooks import log_error
    log_error(cfg.errors_log if cfg else None, stage, exc)


def new_session_id(agent: str) -> str:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return f"{agent}-{stamp}-{secrets.token_hex(3)}"


# --- llm_call payloads ------------------------------------------------------------

def prompt_sha256(request: dict) -> str:
    """SHA-256 of the canonical JSON of request["messages"] (or of the whole
    request if it has no messages). Recompute it from a transcript to prove
    which prompt was sent."""
    msgs = request.get("messages") if isinstance(request, dict) else None
    return sha256_hex(canonical_json(msgs if msgs is not None else request))


def response_text(response: dict | None) -> str | None:
    try:
        return response["choices"][0]["message"]["content"]
    except (TypeError, KeyError, IndexError):
        return None


def llm_call_payload(base_url: str, request: dict, response: dict | None, latency_ms: int | None,
                     error: BaseException | str | None = None, cached: bool = False,
                     include_text: bool = False) -> dict:
    request = request or {}
    text = response_text(response)
    usage = (response or {}).get("usage") or {}
    p = {
        "base_url": base_url,
        "model": (response or {}).get("model") or request.get("model") or "",
        "requested_model": request.get("model") or "",
        "prompt_sha256": prompt_sha256(request),
        "response_sha256": sha256_hex(text) if text is not None else None,
        "usage": {k: usage.get(k) for k in ("prompt_tokens", "completion_tokens", "total_tokens") if k in usage},
        "latency_ms": latency_ms,
        "status": "error" if error else "ok",
        "cached": bool(cached),
        "params": {k: request[k] for k in ("temperature", "max_tokens", "top_p", "seed") if k in request},
    }
    rf = request.get("response_format")
    if isinstance(rf, dict):
        p["params"]["response_format"] = rf.get("type")
    if error:
        p["error"] = f"{type(error).__name__}: {error}"[:500] if isinstance(error, BaseException) else str(error)[:500]
    if include_text:   # redacted and truncated by the ledger like any payload
        p["prompt"] = request.get("messages")
        p["response"] = text
    return p


# --- the recorder -------------------------------------------------------------------

class Recorder:
    """One open session. Thread-safe; every method swallows ledger errors unless strict."""

    def __init__(self, agent: str, session_id: str, led: Ledger | None, cfg: Config | None,
                 actor: str, strict: bool):
        self.agent, self.session_id, self.ledger, self.cfg = agent, session_id, led, cfg
        self.actor, self.strict = actor, strict
        self._lock = threading.Lock()

    def record(self, event_type: str, payload: dict | None = None, actor: str | None = None) -> Entry | None:
        if self.ledger is None:
            return None
        try:
            with self._lock:
                return self.ledger.append(self.session_id, self.agent, event_type, actor or self.actor, payload or {})
        except Exception as e:
            if self.strict:
                raise
            _log(self.cfg, f"wrapper.record({event_type})", e)
            return None

    def tool(self, name: str, input: dict | None = None, output=None, status: str = "ok",
             error: str | None = None, latency_ms: int | None = None) -> Entry | None:
        p = {"tool": name, "input": input or {}, "status": status}
        if output is not None:
            p["output"] = output
        if error:
            p["error"] = error
        if latency_ms is not None:
            p["latency_ms"] = latency_ms
        return self.record("tool_call", p)

    def file_write(self, path, nbytes: int | None = None, **extra) -> Entry | None:
        return self.record("file_write", {"path": os.fspath(path), "bytes": nbytes, **extra})

    def command(self, command: str, exit_code: int | None = None, **extra) -> Entry | None:
        return self.record("command", {"command": command, "exit_code": exit_code, **extra})

    def http(self, method: str, url: str, status: int | None = None, latency_ms: int | None = None,
             **extra) -> Entry | None:
        return self.record("http_request", {"method": method, "url": url, "status": status,
                                            "latency_ms": latency_ms, **extra})

    def llm_call(self, base_url: str, request: dict, response: dict | None = None,
                 latency_ms: int | None = None, error=None, cached: bool = False,
                 include_text: bool = False) -> Entry | None:
        try:
            p = llm_call_payload(base_url, request, response, latency_ms, error, cached, include_text)
        except Exception as e:      # malformed request/response must not break the agent
            if self.strict:
                raise
            _log(self.cfg, "wrapper.llm_call", e)
            p = {"base_url": base_url, "status": "error", "error": "could not summarize the call"}
        return self.record("llm_call", p)


@contextmanager
def session(agent: str, session_id: str | None = None, cwd: str | None = None, meta: dict | None = None,
            db=None, cfg: Config | None = None, actor: str | None = None, strict: bool = False):
    """Open a ledger session: writes session_start now and session_end (status
    ok, or error with the exception) on exit. Exceptions from the agent are
    re-raised unchanged."""
    session_id = session_id or new_session_id(agent)
    led = None
    try:
        cfg = cfg or load_config()
        led = Ledger(db or cfg.db_path, cfg, check_same_thread=False)
    except Exception as e:
        if strict:
            raise
        _log(cfg, "wrapper.session(open)", e)
    rec = Recorder(agent, session_id, led, cfg, actor or agent, strict)
    token = _current.set(rec)
    t0 = time.perf_counter()
    from .identity import account_id
    rec.record("session_start", {"cwd": cwd or os.getcwd(), "argv": sys.argv, "pid": os.getpid(),
                                 "python": sys.version.split()[0], "meta": meta or {},
                                 "operator_account": account_id()}, actor="system")
    status, err = "ok", None
    try:
        yield rec
    except BaseException as e:
        status, err = "error", f"{type(e).__name__}: {e}"[:500]
        raise
    finally:
        end = {"status": status, "duration_ms": round((time.perf_counter() - t0) * 1000)}
        if err:
            end["error"] = err
        rec.record("session_end", end, actor="system")
        _current.reset(token)
        if led is not None:
            try:
                led.close()
            except Exception as e:
                _log(cfg, "wrapper.session(close)", e)


# --- module-level helpers (no-ops outside a session) --------------------------------------

def current() -> Recorder | None:
    return _current.get()


def record(event_type: str, payload: dict | None = None, actor: str | None = None) -> Entry | None:
    rec = current()
    return rec.record(event_type, payload, actor) if rec else None


def record_tool(name: str, input: dict | None = None, output=None, status: str = "ok", **kw) -> Entry | None:
    rec = current()
    return rec.tool(name, input, output, status, **kw) if rec else None


def record_file_write(path, nbytes: int | None = None, **extra) -> Entry | None:
    rec = current()
    return rec.file_write(path, nbytes, **extra) if rec else None


def record_command(command: str, exit_code: int | None = None, **extra) -> Entry | None:
    rec = current()
    return rec.command(command, exit_code, **extra) if rec else None


def record_http(method: str, url: str, status: int | None = None, latency_ms: int | None = None,
                **extra) -> Entry | None:
    rec = current()
    return rec.http(method, url, status, latency_ms, **extra) if rec else None


def record_llm_call(base_url: str, request: dict, response: dict | None = None, latency_ms: int | None = None,
                    error=None, cached: bool = False, include_text: bool = False) -> Entry | None:
    rec = current()
    return rec.llm_call(base_url, request, response, latency_ms, error, cached, include_text) if rec else None


def traced_chat(base_url: str, messages: list[dict], model: str = "", include_text: bool = False,
                **kw) -> dict:
    """OpenAI-compatible chat call (stdlib urllib) that records an llm_call.
    Returns {"model", "content", "usage", "latency_ms", "raw"}; errors are
    recorded, then re-raised."""
    from .llm import chat
    base_url = base_url.rstrip("/")
    request = {"model": model, "messages": messages, **{k: v for k, v in kw.items() if k in
                                                         ("max_tokens", "temperature")}}
    t0 = time.perf_counter()
    try:
        r = chat(base_url, messages, model=model, **kw)
    except Exception as e:
        record_llm_call(base_url, request, None, round((time.perf_counter() - t0) * 1000), e,
                        include_text=include_text)
        raise
    request["model"] = request["model"] or r["model"]
    record_llm_call(base_url, request, r["raw"], r["latency_ms"], include_text=include_text)
    return r


def trace_llm(base_url: str, include_text: bool = False):
    """Decorator for an existing function `post(payload: dict) -> dict` that sends
    an OpenAI-style request and returns the parsed response JSON."""
    def deco(fn):
        @functools.wraps(fn)
        def inner(payload: dict, *a, **kw):
            t0 = time.perf_counter()
            try:
                resp = fn(payload, *a, **kw)
            except Exception as e:
                record_llm_call(base_url, payload, None, round((time.perf_counter() - t0) * 1000), e,
                                include_text=include_text)
                raise
            record_llm_call(base_url, payload, resp if isinstance(resp, dict) else None,
                            round((time.perf_counter() - t0) * 1000), include_text=include_text)
            return resp
        return inner
    return deco
