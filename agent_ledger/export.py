"""Export a session's entries as CSV and JSONL (all chain fields included)."""

from __future__ import annotations

import csv
import json
from pathlib import Path

from .store import COLUMNS, Entry


def export_entries(entries: list[Entry], out_dir: Path, stem: str) -> tuple[Path, Path]:
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    csv_path, jsonl_path = out_dir / f"{stem}.csv", out_dir / f"{stem}.jsonl"
    # utf-8-sig so Excel opens non-ASCII text correctly.
    with csv_path.open("w", encoding="utf-8-sig", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(COLUMNS)
        for e in entries:
            w.writerow([getattr(e, c) for c in COLUMNS])
    with jsonl_path.open("w", encoding="utf-8", newline="\n") as fh:
        for e in entries:
            d = e.as_dict()
            d["payload"] = json.loads(d["payload_json"])   # payload_json kept: it is what was hashed
            fh.write(json.dumps(d, ensure_ascii=False) + "\n")
    return csv_path, jsonl_path
