"""Report, sign-off, export and CLI, on the synthetic ledger."""

from __future__ import annotations

import csv
import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from agent_ledger.report import code

ROOT = Path(__file__).resolve().parent.parent


def _load_synthetic():
    spec = importlib.util.spec_from_file_location("make_synthetic", ROOT / "examples" / "make_synthetic.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


synthetic = _load_synthetic()


def cli(*args, env=None):
    return subprocess.run([sys.executable, "-m", "agent_ledger", *args], cwd=ROOT, capture_output=True,
                          text=True, encoding="utf-8", env={**os.environ, **(env or {})})


@pytest.fixture
def synth(tmp_path):
    db = tmp_path / "synthetic.db"
    synthetic.build(db)
    anchors = tmp_path / "anchors.jsonl"
    base = ["--db", str(db)]
    assert cli(*base, "anchor", "--anchors-file", str(anchors)).returncode == 0
    return {"db": db, "anchors": anchors, "base": base, "out": tmp_path / "reports", "tmp": tmp_path}


def report(s, *extra):
    return cli(*s["base"], "report", *extra, "--anchors-file", str(s["anchors"]), "--out", str(s["out"]))


def test_audit_cli(synth):
    p = cli(*synth["base"], "audit", "--json")
    assert p.returncode == 0
    data = json.loads(p.stdout)
    res = {s["session_id"]: {c["id"]: c["result"] for c in s["controls"]} for s in data["sessions"]}
    assert set(res[synthetic.CLEAN].values()) == {"PASS"}
    assert res[synthetic.EXCEPTIONS] == {"C1": "PASS", "C2": "EXCEPTION", "C3": "EXCEPTION", "C4": "EXCEPTION",
                                        "C5": "EXCEPTION", "C6": "EXCEPTION"}
    assert res[synthetic.WRAPPER]["C5"] == "EXCEPTION"          # api.openalex.org is not allowlisted
    assert cli(*synth["base"], "audit", "--strict").returncode == 1
    assert cli(*synth["base"], "audit", "--session", synthetic.CLEAN, "--strict").returncode == 0


def test_report_contents(synth):
    p = report(synth, "--session", "synthetic-exc")            # unique prefix works
    assert p.returncode == 0, p.stdout
    md = (synth["out"] / f"{synthetic.EXCEPTIONS}.md").read_text(encoding="utf-8")
    for heading in ("# Agent audit report", "## Activity summary", "## Controls matrix", "## Exceptions detail",
                    "## Reviewer sign-off", "| Chain status (C1) | OK", "| Anchor status | OK"):
        assert heading in md, heading
    assert "**C4** Destructive commands" in md and "git push --force origin release" in md
    assert "Conclusion: [ ] Approved   [ ] Approved with exceptions   [ ] Rejected" in md
    assert "release-bot@" not in md                            # C6 never echoes the secret
    assert "## AI-generated narrative" not in md


def test_wrapper_report_has_llm_table(synth):
    assert report(synth, "--session", synthetic.WRAPPER).returncode == 0
    md = (synth["out"] / f"{synthetic.WRAPPER}.md").read_text(encoding="utf-8")
    assert "**LLM calls** (3)" in md
    assert "| `synthetic-local-8b` | 3 | 2742 | 445 | 7.0 | 0 |" in md
    assert "Claude Code:" not in md                    # wrapper sessions get no Claude Code line


def test_since_report_covers_all_sessions(synth):
    p = report(synth, "--since", "2000-01-01")
    assert p.returncode == 0
    md = (synth["out"] / "since-2000-01-01.md").read_text(encoding="utf-8")
    assert "## Sessions" in md and all(s in md for s in (synthetic.CLEAN, synthetic.EXCEPTIONS, synthetic.WRAPPER))
    assert cli(*synth["base"], "report", "--since", "not-a-date").returncode == 2


def test_signoff_flow(synth):
    sid = synthetic.EXCEPTIONS
    rp = synth["out"] / f"{sid}.md"
    args = [*synth["base"], "signoff", "--session", sid, "--reviewer", "Pat Reviewer",
            "--conclusion", "approved-with-exceptions", "--notes", "C4 items were planned.", "--report", str(rp)]
    assert cli(*args).returncode == 1                          # no report yet
    assert report(synth, "--session", sid).returncode == 0
    sha_before = __import__("hashlib").sha256(rp.read_bytes()).hexdigest()
    p = cli(*args)
    assert p.returncode == 0, p.stdout
    tail = json.loads(cli(*synth["base"], "tail", "-n", "1", "--json").stdout)
    assert tail["event_type"] == "signoff" and tail["actor"] == "reviewer:Pat Reviewer"
    assert tail["payload"]["report_sha256"] == sha_before
    assert tail["payload"]["control_results"]["C4"] == "EXCEPTION"
    assert cli(*synth["base"], "verify").returncode == 0       # the sign-off is chained

    # Regenerated report shows the recorded sign-off, and is still "current" (sign-offs aren't activity).
    assert report(synth, "--session", sid).returncode == 0
    md = rp.read_text(encoding="utf-8")
    assert "| Reviewer | Pat Reviewer |" in md and "**Approved with exceptions**" in md

    # New activity makes the report stale: sign-off refused until regenerated.
    cli(*synth["base"], "record", "--session", sid, "--agent", "claude-code", "--event", "Stop", "--payload", "{}")
    stale = cli(*args)
    assert stale.returncode == 1 and "stale" in stale.stdout
    assert cli(*args, "--force").returncode == 0

    # A report for another session cannot be signed for this one.
    assert report(synth, "--session", synthetic.CLEAN).returncode == 0
    wrong = cli(*synth["base"], "signoff", "--session", sid, "--reviewer", "x", "--conclusion", "rejected",
                "--report", str(synth["out"] / f"{synthetic.CLEAN}.md"))
    assert wrong.returncode == 1 and "not a report for session" in wrong.stdout


def test_narrative_is_labeled_and_optional(synth):
    """No LLM reachable: the report is still written, with the narrative marked unavailable.
    (Tests never call a real model; try `report --narrative` by hand.)"""
    p = cli(*synth["base"], "report", "--session", synthetic.CLEAN, "--narrative",
            "--anchors-file", str(synth["anchors"]), "--out", str(synth["out"]),
            env={"AGENT_LEDGER_LLM_URL": "http://127.0.0.1:9/v1"})
    assert p.returncode == 0
    md = (synth["out"] / f"{synthetic.CLEAN}.md").read_text(encoding="utf-8")
    assert "## AI-generated narrative" in md
    assert "not used to decide any control result" in md
    assert "Narrative unavailable" in md
    assert "| **C1** Chain integrity |" in md            # results unaffected


def test_narrative_unreachable_llm(synth, tmp_path, monkeypatch):
    from agent_ledger import report as rep
    from agent_ledger.config import load_config
    cfg = load_config()._replace(llm_base_url="http://127.0.0.1:9", llm_timeout=2)
    with pytest.raises(Exception):
        rep.generate_narrative({"x": 1}, cfg)


def test_export(synth):
    out = synth["tmp"] / "exports"
    p = cli(*synth["base"], "export", "--session", synthetic.CLEAN, "--out", str(out))
    assert p.returncode == 0
    rows = list(csv.DictReader((out / f"{synthetic.CLEAN}.csv").open(encoding="utf-8-sig")))
    lines = (out / f"{synthetic.CLEAN}.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(rows) == len(lines) == 16
    first = json.loads(lines[0])
    assert first["payload"]["hook_event_name"] == "SessionStart"
    assert rows[0]["entry_hash"] == first["entry_hash"] and rows[0]["payload_json"] == first["payload_json"]


@pytest.mark.parametrize("raw,want", [
    ("a | b", "`a \\| b`"),
    ("say `hi`", "`` say `hi` ``"),     # CommonMark strips one space each side
    ("line1\nline2", "`line1 \\n line2`"),
])
def test_markdown_code_escaping(raw, want):
    assert code(raw) == want
