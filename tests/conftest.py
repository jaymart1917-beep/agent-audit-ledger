from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from agent_ledger.config import Config
from agent_ledger.store import Ledger


def make_cfg(tmp_path: Path) -> Config:
    return Config(db_path=tmp_path / "ledger.db", errors_log=tmp_path / "errors.log",
                  anchors_path=tmp_path / "anchors" / "anchors.jsonl")


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    """Tests never reach a real timestamp authority or any other outside host: only localhost."""
    import urllib.request
    real = urllib.request.urlopen

    def guard(req, *a, **kw):
        url = getattr(req, "full_url", None) or str(req)
        if url.startswith(("http://127.0.0.1", "http://localhost")):
            return real(req, *a, **kw)
        raise OSError(f"tests don't use the network ({url})")
    monkeypatch.setattr(urllib.request, "urlopen", guard)


@pytest.fixture(autouse=True)
def no_real_signing_key(tmp_path, monkeypatch):
    """Never sign with (or create) the real key in ~/.agent-ledger: point every test elsewhere."""
    monkeypatch.setenv("AGENT_LEDGER_SIGNING_KEY", str(tmp_path / "no-signing-key" / "signing-key.json"))
    monkeypatch.setenv("AGENT_LEDGER_REVIEWER_KEY", str(tmp_path / "no-reviewer-key" / "reviewer-key.json"))


@pytest.fixture(autouse=True)
def no_real_claude_settings(tmp_path, monkeypatch):
    """Never read or change the real ~/.claude/settings.json."""
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "no-claude-config"))


@pytest.fixture
def cfg(tmp_path) -> Config:
    return make_cfg(tmp_path)


@pytest.fixture
def ledger(cfg):
    led = Ledger(cfg.db_path, cfg)
    yield led
    led.close()


def fill(led: Ledger, n: int = 5, session: str = "s1") -> None:
    for i in range(1, n + 1):
        led.append(session, "test-agent", "tool_call", "claude", {"i": i, "cmd": f"echo {i}"})


def bypass_triggers(conn: sqlite3.Connection) -> None:
    """What an attacker with file access can do: drop the append-only triggers."""
    for t in ("entries_no_update", "entries_no_delete", "entries_chain_insert"):
        conn.execute(f"DROP TRIGGER IF EXISTS {t}")
