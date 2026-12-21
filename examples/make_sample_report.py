"""Rebuild examples/sample_report.md from SYNTHETIC data only.

    python examples/make_sample_report.py [--no-timestamp] [--no-narrative]

Everything happens in a fresh temporary folder: a synthetic ledger (examples/make_synthetic.py)
signed with a throwaway demo key, an anchor, a trusted timestamp, the report, a sign-off by a
synthetic reviewer with their own throwaway reviewer key, and the report again so it shows it.
Nothing touches your ledger, your anchors or your keys.

--no-timestamp   skip the RFC 3161 request (it sends only the synthetic anchor's hash to DigiCert)
--no-narrative   skip the AI paragraph (it needs LM Studio running on localhost:1234)
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "examples"))

import make_synthetic  # noqa: E402
from agent_ledger.canonical import utc_now  # noqa: E402
from agent_ledger.signing import add_trusted_key, create_key  # noqa: E402

SESSION = make_synthetic.EXCEPTIONS
NOTES = "Synthetic demo. C4 items were planned cleanup; C3, C5 and C6 need follow-up before the next release."


def main(argv: list[str]) -> int:
    unknown = [a for a in argv if a not in ("--no-timestamp", "--no-narrative")]
    if unknown:
        print(__doc__)
        return 2
    work = Path(tempfile.mkdtemp(prefix="agent-ledger-sample-"))
    try:
        key_path, anchors = work / "key" / "signing-key.json", work / "anchors" / "anchors.jsonl"
        signer = create_key(key_path, utc_now())
        add_trusted_key(anchors, signer, utc_now(), label="synthetic demo key")
        make_synthetic.build(work / "ledger.db", signer=signer)

        env = {**os.environ, "AGENT_LEDGER_DB": str(work / "ledger.db"), "AGENT_LEDGER_ANCHORS": str(anchors),
               "AGENT_LEDGER_ERRORS": str(work / "errors.log"), "AGENT_LEDGER_SIGNING_KEY": str(key_path),
               "AGENT_LEDGER_REVIEWER_KEY": str(work / "key" / "reviewer-key.json"),
               # the reviewer's account id is made from these: synthetic, not yours
               "COMPUTERNAME": "synthetic-pc", "USERNAME": "synthetic-reviewer"}

        def cli(*args: str) -> str:
            p = subprocess.run([sys.executable, "-m", "agent_ledger", *args], cwd=ROOT, env=env,
                               capture_output=True, text=True, encoding="utf-8")
            print(f"> agent_ledger {' '.join(args)}\n{p.stdout.strip()}")
            if p.returncode != 0:
                raise SystemExit(f"failed:\n{p.stderr.strip()}")
            return p.stdout

        reports = work / "reports"
        report = ["report", "--session", SESSION, "--out", str(reports)]
        if "--no-narrative" not in argv:
            report.append("--narrative")
        cli("reviewer", "add", "--name", "Synthetic Reviewer")
        cli("anchor")
        if "--no-timestamp" not in argv:
            cli("timestamp")
        cli(*report)
        cli("signoff", "--session", SESSION,                    # the name comes from the reviewer key
            "--conclusion", "approved-with-exceptions", "--notes", NOTES, "--report", str(reports / f"{SESSION}.md"))
        cli(*report)                                  # again, so the report shows the sign-off
        cli("verify", "--anchors")

        text = (reports / f"{SESSION}.md").read_text(encoding="utf-8")
        leaked = [s for s in (str(work), str(Path.home()), os.environ.get("USERNAME") or "\0") if s in text]
        if leaked:
            raise SystemExit(f"refusing to write the sample: it mentions {leaked}")
        out = ROOT / "examples" / "sample_report.md"
        out.write_bytes(text.encode("utf-8"))
        print(f"Wrote {out}")
        return 0
    finally:
        shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
