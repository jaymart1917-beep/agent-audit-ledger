"""Smoke test: the window builds, loads status and sessions in the background,
and the helpers behave. Skipped where Tk has no display."""

from __future__ import annotations

import sys
import time
from pathlib import Path

import pytest

from agent_ledger.anchor import write_anchor

from conftest import fill

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def test_window_loads_status_and_sessions(ledger, cfg, monkeypatch):
    tk = pytest.importorskip("tkinter")
    fill(ledger, 3, session="gui-one")
    fill(ledger, 2, session="gui-two")
    write_anchor(ledger.conn, cfg.anchors_path)
    monkeypatch.setenv("AGENT_LEDGER_DB", str(cfg.db_path))
    monkeypatch.setenv("AGENT_LEDGER_ANCHORS", str(cfg.anchors_path))
    monkeypatch.setenv("AGENT_LEDGER_ERRORS", str(cfg.errors_log))
    import app_gui
    try:
        root = tk.Tk()
    except tk.TclError:
        pytest.skip("no display for Tk")
    root.withdraw()
    try:
        app = app_gui.App(root)
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline and not app.rows:
            root.update()
            time.sleep(0.02)
        assert list(app.tree.get_children()) == ["gui-two", "gui-one"]          # newest first
        assert app.status_vals["Chain"].cget("text").startswith("OK, 5 entries")
        assert app.status_vals["Anchors"].cget("text").startswith("OK")
        assert not app.busy and not cfg.errors_log.exists()
    finally:
        root.destroy()


def test_short_ts_and_log_error(cfg, monkeypatch):
    monkeypatch.setenv("AGENT_LEDGER_ERRORS", str(cfg.errors_log))
    import app_gui
    assert app_gui.short_ts("2026-12-19T03:28:46.123456Z") == "2026-12-19 03:28:46"
    assert app_gui.short_ts(None) == ""
    try:
        raise RuntimeError("boom")
    except RuntimeError as e:
        app_gui.log_error("test", e)
    text = cfg.errors_log.read_text(encoding="utf-8")
    assert '"source": "app_gui"' in text and "boom" in text
