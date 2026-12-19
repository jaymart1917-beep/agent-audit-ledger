# Dropping the ledger into claim-verifier

This shows how a Python agent you wrote yourself gets an audit trail with a
small, optional change. The example is
[claim-verifier](https://github.com/jaymart1917-beep/claim-verifier), a local research-report checker, but
the same pattern fits any agent that makes LLM calls, network requests and
file writes.

The change touches five files, adds 52 lines and removes 2. It was tried on a
`ledger-demo` branch, never on `main`.

## What gets recorded

| Event | Where | Payload |
|---|---|---|
| `session_start` / `session_end` | `__main__.py` wraps `run_check` | cwd, argv, report path, stage; end status, duration, error if any |
| `llm_call` | `LLM._post` and the cache-hit path in `chat_json` | model, SHA-256 of the prompt messages, SHA-256 of the response text, token usage, latency, status, `cached` |
| `http_request` | `Http.get` (every network read goes through it) | URL, query params, HTTP status, latency, `from_cache` (headers are not recorded: they can carry API keys) |
| `file_write` | `report.write_reports` | absolute path and size of each output report |

Prompts and responses are stored as hashes only. Pass `include_text=True` to
`record_llm_call` if you want the text itself; it is redacted and truncated
like every other payload. Contact emails in query params (`mailto=`) are
redacted automatically.

## Design rules

1. **No hard dependency.** `claim_verifier/ledger.py` tries
   `import agent_ledger`. If that fails, every hook point is skipped and
   claim-verifier behaves exactly as before; its 123 tests pass with and
   without the ledger importable.
2. **Recording never breaks the agent.** If the ledger can't be written, the
   wrapper logs to `errors.log` and carries on.
3. **One session per run.** The whole `check` command is one ledger session,
   so `report --session` covers exactly one run.

## Making `agent_ledger` importable

The ledger is stdlib-only, so either of these works:

```powershell
# Install it into claim-verifier's venv (editable, so ledger updates apply)
C:\Scripts\claim-verifier\.venv\Scripts\python.exe -m pip install -e C:\Scripts\agent-audit-ledger
```

```powershell
# Or, without installing anything, for one shell session:
$env:PYTHONPATH = 'C:\Scripts\agent-audit-ledger'
```

Entries go to the central ledger configured in agent-audit-ledger's
`config.toml` / `config.local.toml` (or `AGENT_LEDGER_DB`).

## Auditing a run

```powershell
cd C:\Scripts\agent-audit-ledger
.\.venv\Scripts\python.exe -m agent_ledger sessions
.\.venv\Scripts\python.exe -m agent_ledger audit --session claim-verifier-
.\.venv\Scripts\python.exe -m agent_ledger report --session claim-verifier-<id>
```

C5 (network) will flag the scholarly APIs claim-verifier uses until you add
them to `allowed_domains` in `controls.toml`, for example `api.crossref.org`,
`api.openalex.org`, `api.unpaywall.org`, `export.arxiv.org`,
`api.semanticscholar.org`, `doi.org`. That is the point of the control: the
allowlist is a deliberate, reviewable statement of where the agent may go.

## The diff

````diff
diff --git a/claim_verifier/__main__.py b/claim_verifier/__main__.py
index 5f48b31..43340c3 100644
--- a/claim_verifier/__main__.py
+++ b/claim_verifier/__main__.py
@@ -38,7 +38,9 @@ def main(argv: list[str] | None = None) -> int:
     args = build_parser().parse_args(argv)
     if args.command == "check":
         from .cli_check import run_check
-        return run_check(args)
+        from .ledger import ledger_session
+        with ledger_session(meta={"report": args.report, "stage": args.stage, "no_llm": args.no_llm}):
+            return run_check(args)
     return 1
 
 
diff --git a/claim_verifier/http.py b/claim_verifier/http.py
index bd33946..fcc2b03 100644
--- a/claim_verifier/http.py
+++ b/claim_verifier/http.py
@@ -14,6 +14,7 @@ from urllib.parse import urlparse
 import requests
 
 from .cache import Cache, make_key
+from .ledger import ledger
 
 USER_AGENT = "claim-verifier/0.1 (local research-report checker)"
 CACHEABLE = {401, 403, 404, 410, 451}  # plus every 2xx (paywalls/blocks are stable too)
@@ -69,6 +70,14 @@ class Http:
         self._last_call[host] = time.monotonic()
 
     def get(self, url: str, params: dict | None = None, headers: dict | None = None) -> Response:
+        t0 = time.perf_counter()
+        resp = self._get(url, params, headers)
+        if ledger:   # headers are not recorded: they can carry API keys
+            ledger.record_http("GET", url, resp.status, round((time.perf_counter() - t0) * 1000),
+                               params=params or {}, from_cache=resp.from_cache)
+        return resp
+
+    def _get(self, url: str, params: dict | None = None, headers: dict | None = None) -> Response:
         """GET `url`, from the cache when possible. Contact-email params are sent
         but left out of the cache key."""
         params = {k: v for k, v in (params or {}).items() if v not in (None, "")}
diff --git a/claim_verifier/ledger.py b/claim_verifier/ledger.py
new file mode 100644
index 0000000..e297f24
--- /dev/null
+++ b/claim_verifier/ledger.py
@@ -0,0 +1,18 @@
+"""Optional audit trail via agent-audit-ledger.
+
+If agent_ledger is not installed, everything here is a no-op and
+claim-verifier runs exactly as before.
+"""
+
+from __future__ import annotations
+
+from contextlib import nullcontext
+
+try:
+    import agent_ledger as ledger
+except ImportError:
+    ledger = None
+
+
+def ledger_session(**kw):
+    return ledger.session(agent="claim-verifier", **kw) if ledger else nullcontext()
diff --git a/claim_verifier/llm.py b/claim_verifier/llm.py
index d65fde6..fe4bca5 100644
--- a/claim_verifier/llm.py
+++ b/claim_verifier/llm.py
@@ -7,11 +7,13 @@ from __future__ import annotations
 
 import json
 import re
+import time
 
 import requests
 
 from .cache import Cache, make_key
 from .config import Config
+from .ledger import ledger
 
 
 class LLMError(RuntimeError):
@@ -62,6 +64,10 @@ class LLM:
         if not self.cfg.refresh:
             hit = self.cache.get_llm(key)
             if hit is not None:
+                if ledger:   # a cached answer is still evidence of what the step used
+                    ledger.record_llm_call(self.base, {"model": model, "messages": [
+                        {"role": "system", "content": system}, {"role": "user", "content": user}]},
+                        {"model": model, "choices": [{"message": {"content": hit}}]}, 0, cached=True)
                 return json.loads(hit)
 
         payload = {
@@ -86,20 +92,31 @@ class LLM:
         return data
 
     def _post(self, payload: dict) -> str | None:
+        t0 = time.perf_counter()
         try:
             r = requests.post(f"{self.base}/chat/completions", json=payload, timeout=self.cfg.llm_timeout)
         except requests.RequestException as e:
+            _record(self.base, payload, None, t0, e)
             raise LLMError(f"LM Studio request failed: {e}") from e
         if r.status_code == 400 and "response_format" in payload:
+            _record(self.base, payload, None, t0, "HTTP 400: structured output rejected, retrying")
             return None
         if not r.ok:
+            _record(self.base, payload, None, t0, f"HTTP {r.status_code}")
             raise LLMError(f"LM Studio returned HTTP {r.status_code}: {r.text[:200]}")
         try:
-            return r.json()["choices"][0]["message"]["content"]
+            data = r.json()
+            _record(self.base, payload, data, t0)
+            return data["choices"][0]["message"]["content"]
         except (ValueError, KeyError, IndexError) as e:
             raise LLMError(f"Unexpected LM Studio response: {r.text[:200]}") from e
 
 
+def _record(base: str, payload: dict, response: dict | None, t0: float, error=None) -> None:
+    if ledger:
+        ledger.record_llm_call(base, payload, response, round((time.perf_counter() - t0) * 1000), error)
+
+
 def parse_json_object(text: str) -> dict | None:
     """Parse a JSON object from model output, tolerating ```json fences and
     <think>...</think> preambles from reasoning models."""
diff --git a/claim_verifier/report.py b/claim_verifier/report.py
index a1f39cd..7fc5dfb 100644
--- a/claim_verifier/report.py
+++ b/claim_verifier/report.py
@@ -14,6 +14,7 @@ from collections import Counter
 from datetime import datetime
 from pathlib import Path
 
+from .ledger import ledger
 from .models import ClaimResult, ResolveStatus, Source, Verdict
 
 ORDER = [Verdict.SUPPORTED, Verdict.PARTIAL, Verdict.UNSUPPORTED, Verdict.CONTRADICTED,
@@ -334,4 +335,7 @@ def write_reports(result, out_dir: Path) -> tuple[Path, Path]:
     md_path, html_path = out_dir / f"{stem}.md", out_dir / f"{stem}.html"
     md_path.write_text(render_markdown(result), encoding="utf-8")
     html_path.write_text(render_html(result), encoding="utf-8")
+    if ledger:
+        for p in (md_path, html_path):
+            ledger.record_file_write(p.resolve(), p.stat().st_size)
     return md_path, html_path
````
