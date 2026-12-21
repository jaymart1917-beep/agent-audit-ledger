"""Configuration: config.toml, then config.local.toml, then environment overrides.

Kept import-light on purpose: the Claude Code hook loads this on every event.
"""

from __future__ import annotations

import os
import tomllib
from pathlib import Path
from typing import NamedTuple

ROOT = Path(__file__).resolve().parent.parent

DEFAULTS: dict = {
    "ledger": {
        "db_path": "ledger.db",
        "errors_log": "errors.log",
        "anchors_path": "anchors/anchors.jsonl",
        "busy_timeout_ms": 3000,
    },
    "payload": {"max_field_chars": 4000, "preview_chars": 500},
    "redaction": {"redact_emails": True},
    "llm": {"base_url": "http://localhost:1234/v1", "model": "", "timeout": 120, "prompt_suffix": ""},
    "anchor": {"on_session_end": False, "git_commit": True},
    "signing": {"enabled": True, "key_path": "~/.agent-ledger/signing-key.json"},
    "review": {"independent": False, "key_path": "~/.agent-ledger/reviewer-key.json"},
    "timestamp": {"enabled": True, "timeout": 15,
                  "urls": ["http://timestamp.digicert.com", "http://timestamp.sectigo.com"]},
}


class Config(NamedTuple):   # NamedTuple, not dataclass: dataclasses costs ~30 ms to import in the hook
    db_path: Path
    errors_log: Path
    anchors_path: Path
    busy_timeout_ms: int = 3000
    max_field_chars: int = 4000
    preview_chars: int = 500
    redact_emails: bool = True
    llm_base_url: str = "http://localhost:1234/v1"
    llm_model: str = ""
    llm_timeout: int = 120
    llm_prompt_suffix: str = ""
    anchor_on_session_end: bool = False
    anchor_git_commit: bool = True
    timestamp_enabled: bool = True
    timestamp_urls: tuple = ("http://timestamp.digicert.com", "http://timestamp.sectigo.com")
    timestamp_timeout: float = 15.0
    signing_enabled: bool = True
    signing_key_path: Path | None = None      # None: no key (load_config fills in the real path)
    review_independent: bool = False          # a reviewer can't sign off a session their account ran
    reviewer_key_path: Path | None = None     # this Windows account's reviewer key


def _merge(base: dict, over: dict) -> dict:
    out = {k: dict(v) if isinstance(v, dict) else v for k, v in base.items()}
    for k, v in over.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k].update(v)
        else:
            out[k] = v
    return out


def _resolve(p: str | os.PathLike, root: Path) -> Path:
    path = Path(os.path.expandvars(os.path.expanduser(str(p))))
    return path if path.is_absolute() else root / path


def load_config(root: Path | None = None) -> Config:
    root = root or ROOT
    data = DEFAULTS
    for name in ("config.toml", "config.local.toml"):
        f = root / name
        if f.is_file():
            with f.open("rb") as fh:
                data = _merge(data, tomllib.load(fh))
    led, pay, red, llm, anc = (data["ledger"], data["payload"], data["redaction"], data["llm"],
                               data["anchor"])
    return Config(
        db_path=_resolve(os.environ.get("AGENT_LEDGER_DB") or led["db_path"], root),
        errors_log=_resolve(os.environ.get("AGENT_LEDGER_ERRORS") or led["errors_log"], root),
        anchors_path=_resolve(os.environ.get("AGENT_LEDGER_ANCHORS") or led["anchors_path"], root),
        busy_timeout_ms=int(led["busy_timeout_ms"]),
        max_field_chars=int(pay["max_field_chars"]),
        preview_chars=int(pay["preview_chars"]),
        redact_emails=bool(red["redact_emails"]),
        llm_base_url=str(os.environ.get("AGENT_LEDGER_LLM_URL") or llm["base_url"]).rstrip("/"),
        llm_model=str(llm["model"]),
        llm_timeout=int(llm["timeout"]),
        llm_prompt_suffix=str(llm.get("prompt_suffix", "")),
        anchor_on_session_end=bool(anc["on_session_end"]),
        anchor_git_commit=bool(anc["git_commit"]),
        timestamp_enabled=bool(data["timestamp"]["enabled"]),
        timestamp_urls=tuple(str(u) for u in data["timestamp"]["urls"]),
        timestamp_timeout=float(data["timestamp"]["timeout"]),
        signing_enabled=bool(data["signing"]["enabled"]),
        signing_key_path=_resolve(os.environ.get("AGENT_LEDGER_SIGNING_KEY") or data["signing"]["key_path"], root),
        review_independent=bool(data["review"]["independent"]),
        reviewer_key_path=_resolve(os.environ.get("AGENT_LEDGER_REVIEWER_KEY") or data["review"]["key_path"], root),
    )
