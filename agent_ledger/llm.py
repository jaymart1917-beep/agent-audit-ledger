"""Minimal OpenAI-compatible chat client (stdlib urllib), for LM Studio.

Used only for the optional, clearly labeled AI narrative in reports and by the
Python wrapper. Nothing in verify/audit depends on it.
"""

from __future__ import annotations

import json
import re
import time
import urllib.error
import urllib.request


class LLMError(RuntimeError):
    pass


def _request(url: str, body: dict | None, timeout: float) -> dict:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, method="POST" if body is not None else "GET",
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8"))
    except (urllib.error.URLError, TimeoutError, ConnectionError, ValueError) as e:
        raise LLMError(f"{url}: {e}") from e


def pick_model(base_url: str, timeout: float = 3) -> str:
    """First loaded non-embedding model, as LM Studio lists them."""
    data = _request(f"{base_url}/models", None, timeout)
    ids = [m.get("id", "") for m in data.get("data", [])]
    ids = [i for i in ids if i and "embed" not in i.lower()]
    if not ids:
        raise LLMError(f"no chat model loaded at {base_url}")
    return ids[0]


def strip_reasoning(text: str) -> str:
    return re.sub(r"<think>.*?</think>", "", text or "", flags=re.DOTALL).strip()


def chat(base_url: str, messages: list[dict], model: str = "", timeout: float = 120,
         max_tokens: int = 400, temperature: float = 0.2) -> dict:
    """Returns {"model", "content", "usage", "latency_ms", "raw"}."""
    model = model or pick_model(base_url)
    body = {"model": model, "messages": messages, "max_tokens": max_tokens, "temperature": temperature}
    t0 = time.perf_counter()
    raw = _request(f"{base_url}/chat/completions", body, timeout)
    latency = round((time.perf_counter() - t0) * 1000)
    try:
        content = raw["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError) as e:
        raise LLMError(f"unexpected response: {str(raw)[:200]}") from e
    return {"model": raw.get("model", model), "content": content, "usage": raw.get("usage") or {},
            "latency_ms": latency, "raw": raw}
