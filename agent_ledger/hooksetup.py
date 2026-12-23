"""Turn recording on or off for every Claude Code project of this Windows account.

Claude Code reads hooks from the user settings file (~/.claude/settings.json) in every project,
so registering the ledger hook there records all of them, including projects made later. Only
the ledger's own hooks are touched; everything else in the file is kept, and the first change
leaves a copy next to it.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

from .config import ROOT

MARKERS = ("ledger_hook", "agent_ledger.hooks")
# event -> does it take a matcher
EVENTS = {"SessionStart": False, "UserPromptSubmit": False, "PreToolUse": True, "PostToolUse": True,
          "PostToolUseFailure": True, "Stop": False, "SessionEnd": False}


def user_settings_path() -> Path:
    base = os.environ.get("CLAUDE_CONFIG_DIR")
    return (Path(base) if base else Path.home() / ".claude") / "settings.json"


def _python() -> str:
    for p in (ROOT / ".venv" / "Scripts" / "python.exe", ROOT / ".venv" / "bin" / "python"):
        if p.is_file():
            return p.as_posix()
    return Path(sys.executable).as_posix()


def hook_for(event: str) -> dict:
    hook = {"type": "command", "command": _python(), "args": ["-S", (ROOT / "ledger_hook.py").as_posix()]}
    # SessionEnd waits, so the anchor is written before Claude Code exits; the rest never hold it up
    hook.update({"timeout": 15} if event == "SessionEnd" else {"async": True, "timeout": 10})
    return {**({"matcher": "*"} if EVENTS[event] else {}), "hooks": [hook]}


def _is_ours(hook) -> bool:
    return any(m in json.dumps(hook) for m in MARKERS)


def _read(path: Path) -> dict:
    try:
        text = path.read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        return {}
    try:
        data = json.loads(text) if text.strip() else {}
    except ValueError as e:
        raise ValueError(f"{path} isn't valid JSON, so it was left alone: {e}") from None
    if not isinstance(data, dict) or not isinstance(data.get("hooks", {}), dict):
        raise ValueError(f"{path} doesn't look like a Claude Code settings file, so it was left alone")
    return data


def registered(path: Path) -> list[str]:
    """The events this file records, or [] if it can't be read or turns all hooks off."""
    try:
        data = _read(Path(path))
    except (OSError, ValueError):
        return []
    if data.get("disableAllHooks"):
        return []
    return [e for e in EVENTS if _is_ours(data.get("hooks", {}).get(e, []))]


def _without_ours(hooks: dict) -> dict:
    out = {}
    for event, groups in hooks.items():
        if not isinstance(groups, list):
            out[event] = groups
            continue
        kept = []
        for g in groups:
            if isinstance(g, dict) and isinstance(g.get("hooks"), list) and _is_ours(g):
                rest = [h for h in g["hooks"] if not _is_ours(h)]
                if rest:
                    kept.append({**g, "hooks": rest})
            else:
                kept.append(g)
        if kept:
            out[event] = kept
    return out


def _write(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    backup = path.with_name(path.name + ".before-ledger")
    if path.exists() and not backup.exists():
        backup.write_bytes(path.read_bytes())
    tmp = path.with_name(path.name + ".ledger-tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def install(path: Path | None = None) -> dict:
    """Record every project. Safe to run again: it replaces the ledger's hooks, never doubles them."""
    path = Path(path or user_settings_path())
    data = _read(path)
    if data.get("disableAllHooks"):
        raise ValueError(f'"disableAllHooks" is on in {path}, so no hook would run. Turn that off first.')
    hooks = _without_ours(data.get("hooks", {}))
    for event in EVENTS:
        hooks[event] = [*hooks.get(event, []), hook_for(event)]
    new = {**data, "hooks": hooks}
    changed = new != data
    if changed:
        _write(path, new)
    return dict(path=str(path), changed=changed)


def remove(path: Path | None = None) -> dict:
    path = Path(path or user_settings_path())
    data = _read(path)
    hooks = _without_ours(data.get("hooks", {}))
    new = {k: v for k, v in data.items() if k != "hooks"}
    if hooks:
        new["hooks"] = hooks
    changed = new != data
    if changed:
        _write(path, new)
    return dict(path=str(path), changed=changed)
