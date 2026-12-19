"""Settings for the desktop app.

- App preferences (theme, welcome seen, last reviewer) live in app_settings.json
  next to config.toml. It is gitignored.
- The anchors repo is written to config.local.toml, because the Claude Code hook
  reads it from there too: the app and the hook must agree on where anchors go.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
import threading
import tomllib
from pathlib import Path

from .config import ROOT

THEMES = ("system", "light", "dark")
DEFAULTS = {"theme": "system", "welcome_seen": False, "last_reviewer": ""}
_lock = threading.Lock()   # the app calls in from several threads


def settings_path() -> Path:
    return Path(os.environ.get("AGENT_LEDGER_APP_SETTINGS") or ROOT / "app_settings.json")


def load_app_settings(path: Path | None = None) -> dict:
    path = Path(path or settings_path())
    data = dict(DEFAULTS)
    try:
        stored = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(stored, dict):
            data.update({k: v for k, v in stored.items() if k in DEFAULTS})
    except (OSError, ValueError):
        pass
    if data["theme"] not in THEMES:
        data["theme"] = "system"
    return data


def save_app_settings(changes: dict, path: Path | None = None) -> dict:
    path = Path(path or settings_path())
    with _lock:
        return _save(changes, path)


def _save(changes: dict, path: Path) -> dict:
    data = load_app_settings(path)
    for k, v in changes.items():
        if k not in DEFAULTS:
            raise ValueError(f"unknown setting: {k}")
        if k == "theme" and v not in THEMES:
            raise ValueError(f"theme must be one of: {', '.join(THEMES)}")
        data[k] = v
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".app_settings.", dir=path.parent)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(json.dumps(data, indent=2))
    os.replace(tmp, path)
    return data


# --- config.local.toml ------------------------------------------------------------------

def toml_string(value: str) -> str:
    """A TOML basic string (JSON escaping is valid TOML for these characters)."""
    return json.dumps(value, ensure_ascii=False)


def set_toml_value(text: str, table: str, key: str, value: str) -> str:
    """Set `key = value` (value already TOML-encoded) in `[table]`, keeping every
    other line, comment and table as it was."""
    lines = text.splitlines()
    header = re.compile(r"^\s*\[\s*([^\]]+?)\s*\]\s*(#.*)?$")
    key_re = re.compile(rf"^\s*{re.escape(key)}\s*=")
    start = end = None
    for i, line in enumerate(lines):
        m = header.match(line)
        if m and start is None and m.group(1) == table:
            start = i
        elif m and start is not None:
            end = i
            break
    new_line = f"{key} = {value}"
    if start is None:
        while lines and not lines[-1].strip():
            lines.pop()
        lines += ([""] if lines else []) + [f"[{table}]", new_line]
    else:
        end = len(lines) if end is None else end
        for i in range(start + 1, end):
            if key_re.match(lines[i]):
                lines[i] = new_line
                break
        else:
            insert = start + 1
            for i in range(start + 1, end):
                if lines[i].strip() and not lines[i].lstrip().startswith("#"):
                    insert = i + 1
            lines.insert(insert, new_line)
    out = "\n".join(lines) + "\n"
    tomllib.loads(out)                     # refuse to write anything that doesn't parse
    return out


def validate_anchors_repo(folder: str | Path) -> Path:
    """The folder must exist, be a git repo, and not be this project's own repo."""
    folder = Path(str(folder).strip().strip('"')).expanduser()
    if not str(folder).strip() or not folder.is_dir():
        raise ValueError("That folder doesn't exist.")
    folder = folder.resolve()
    if folder == ROOT.resolve() or ROOT.resolve() in folder.parents:
        raise ValueError("Anchors can't live inside this project's own repo, because it's public. "
                         "Pick a separate private repo.")
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        top = subprocess.run(["git", "-C", str(folder), "rev-parse", "--show-toplevel"], capture_output=True,
                             text=True, timeout=5, creationflags=flags, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        raise ValueError("Couldn't run git to check that folder. Is git installed?")
    if top.returncode != 0:
        raise ValueError("That folder isn't a git repository. Run `git init` in it first.")
    return folder


def set_anchors_repo(folder: str | Path, local_toml: Path | None = None) -> Path:
    """Point anchors at <folder>/anchors.jsonl in config.local.toml. Returns the anchors file."""
    folder = validate_anchors_repo(folder)
    anchors_file = folder / "anchors.jsonl"
    local_toml = Path(local_toml or ROOT / "config.local.toml")
    text = local_toml.read_text(encoding="utf-8") if local_toml.is_file() else ""
    new = set_toml_value(text, "ledger", "anchors_path", toml_string(anchors_file.as_posix()))
    tmp = local_toml.with_suffix(".tmp")
    tmp.write_text(new, encoding="utf-8", newline="\n")
    os.replace(tmp, local_toml)
    return anchors_file
