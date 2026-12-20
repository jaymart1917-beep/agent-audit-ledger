"""Write the current chain head to an anchors file meant to be committed to git.

The hash chain proves entries weren't edited relative to each other; it can't
stop someone from rebuilding the whole chain. A committed (and pushed) anchor
is an outside witness: a rebuilt chain won't contain the anchored hashes.
"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
from pathlib import Path

from .canonical import canonical_json, utc_now
from .store import Entry, COLUMNS


def last_anchor(anchors_path: Path) -> dict | None:
    anchors_path = Path(anchors_path)
    if not anchors_path.is_file():
        return None
    last = None
    for line in anchors_path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            try:
                last = json.loads(line)
            except ValueError:
                continue
    return last


def write_anchor(conn: sqlite3.Connection, anchors_path: Path) -> tuple[dict, bool]:
    """Append {seq, entry_hash, ts, anchored_at}. Returns (anchor, written).
    Does not write a duplicate when the head is already anchored."""
    row = conn.execute(f"SELECT {', '.join(COLUMNS)} FROM entries ORDER BY seq DESC LIMIT 1").fetchone()
    if row is None:
        raise ValueError("ledger is empty: nothing to anchor")
    head = Entry.from_row(row)
    prev = last_anchor(anchors_path)
    if prev and prev.get("seq") == head.seq and prev.get("entry_hash") == head.entry_hash:
        return prev, False
    anchor = {"seq": head.seq, "entry_hash": head.entry_hash, "ts": head.ts, "anchored_at": utc_now()}
    anchors_path = Path(anchors_path)
    anchors_path.parent.mkdir(parents=True, exist_ok=True)
    with anchors_path.open("a", encoding="utf-8", newline="\n") as fh:
        fh.write(canonical_json(anchor) + "\n")
    return anchor, True


def _git(repo: Path, *args: str, timeout: float = 5.0) -> subprocess.CompletedProcess:
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "never"}
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True,
                          timeout=timeout, env=env, stdin=subprocess.DEVNULL, creationflags=flags)


def commit_anchor(anchors_path: Path, anchor: dict, forbidden_repo: Path | None = None,
                  extra: tuple = (), note: str = "") -> str:
    """`git commit` only the anchors file (plus `extra` paths, such as the timestamps
    folder) in the repo that contains it. Never pushes.

    Refuses if that repo is `forbidden_repo` (this project's own public repo),
    so real anchors can't be committed there by accident. Returns the commit id.
    """
    anchors_path = Path(anchors_path).resolve()
    repo_dir = anchors_path.parent
    top = _git(repo_dir, "rev-parse", "--show-toplevel")
    if top.returncode != 0:
        raise RuntimeError(f"{repo_dir} is not inside a git repository")
    toplevel = Path(top.stdout.strip()).resolve()
    if forbidden_repo is not None and toplevel == Path(forbidden_repo).resolve():
        raise RuntimeError(f"refusing to auto-commit anchors into {toplevel} (this project's repo)")
    rels = [anchors_path.relative_to(toplevel).as_posix()]
    rels += [Path(x).resolve().relative_to(toplevel).as_posix() for x in extra if Path(x).exists()]
    add = _git(toplevel, "add", "--", *rels)
    if add.returncode != 0:
        raise RuntimeError(f"git add failed: {add.stderr.strip()}")
    msg = f"anchor seq {anchor['seq']} {anchor['entry_hash'][:16]}" + (f" ({note})" if note else "")
    # Only these paths are committed, even if other changes are staged.
    com = _git(toplevel, "commit", "-q", "-m", msg, "--", *rels)
    if com.returncode != 0:
        raise RuntimeError(f"git commit failed: {(com.stderr or com.stdout).strip()}")
    return _git(toplevel, "rev-parse", "--short", "HEAD").stdout.strip()
