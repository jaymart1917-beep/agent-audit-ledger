"""The built-in auditor: plain findings and advice from the checks, with no AI involved."""
from __future__ import annotations

import sys
from pathlib import Path

from agent_ledger import advisor, service, viewmodel as vm
from agent_ledger.config import Config

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "examples"))
import make_synthetic  # noqa: E402


def check(cid, *findings, ok=False):
    return dict(id=cid, ok=ok, title=f"{cid} title", findings=[dict(text=t, entries=[7]) for t in findings])


def notes(*checks, cwd="C:\\work\\app"):
    return advisor.session_advice(dict(checks=list(checks), cwd=cwd, name="Claude Code", summary=[]))


def test_a_clean_session():
    a = notes(check("C1", ok=True), check("C4", ok=True))
    assert a["verdict"] == "fine" and a["notes"] == [] and a["suggest"]["conclusion"] == "approved"
    assert a["headline"] == "This session looks fine. It followed every rule."


def test_files_outside_the_folder():
    startup = "Write C:\\Users\\a\\AppData\\Roaming\\Microsoft\\Windows\\Start Menu\\Programs\\Startup\\x.ps1 (written) is outside C:\\work\\app"
    plain = "Write C:\\Users\\a\\Desktop\\notes.md (written) is outside C:\\work\\app"
    a = notes(check("C3", plain, startup))
    assert [n["level"] for n in a["notes"]] == ["serious", "look"]       # the harmful one first
    assert a["notes"][0]["title"] == "It put a file where things start by themselves"
    assert "x.ps1" in a["notes"][0]["explain"] and a["notes"][1]["explain"].startswith("It saved notes.md in ")
    assert a["verdict"] == "stop" and a["suggest"]["conclusion"] == "rejected" and a["notes"][0]["entries"] == [7]


def test_risky_commands():
    a = notes(check("C4", "PowerShell: matched Remove-Item -Recurse: Remove-Item -Recurse -Force .\\build",
                    "Bash: matched rm -rf: rm -rf ~/Documents/thesis",
                    "Bash: matched git push --force: git push --force origin main",
                    "Bash: matched git reset --hard: git reset --hard HEAD~3"))
    by = {n["title"]: n["level"] for n in a["notes"]}
    assert by == {"It cleaned up generated or temporary files": "info", "It deleted files": "look",
                  "It overwrote history on GitHub": "look", "It threw away changes in git": "look"}
    assert a["verdict"] == "look" and a["suggest"]["conclusion"] == "approved-with-exceptions"


def test_websites():
    a = notes(check("C5", "WebFetch: docs.example.com is not on the allowlist (https://docs.example.com/a)",
                    "Bash command: dl.example.org is not on the allowlist (https://dl.example.org/setup.exe?x=1)",
                    "WebFetch: pastebin.example is not on the allowlist (https://pastebin.example/raw/1)"))
    titles = [n["title"] for n in a["notes"]]
    assert titles == ["It downloaded a program or archive (setup.exe)", "It used a paste or file-sharing site (pastebin.example)",
                      "It visited a new website (docs.example.com)"]
    assert "allowed_domains" in a["notes"][2]["advice"]


def test_secrets_and_unfinished_actions():
    a = notes(check("C6", "1 secret-shaped value(s) still present: email"),
              check("C2", "Bash call toolu_1: PreToolUse with no PostToolUse or PostToolUseFailure"))
    assert {n["title"] for n in a["notes"]} == {"An email address was saved", "An action didn't finish"}
    assert all(n["level"] == "info" for n in a["notes"]) and a["headline"] == "Mostly fine. 2 things to glance at."
    assert advisor.card_advice([check("C6", "1 secret-shaped value(s) still present: email")])["text"] == "Mostly fine"
    key = notes(check("C6", "2 secret-shaped value(s) still present: github, password"))
    assert key["notes"][0]["level"] == "serious"
    assert "a GitHub token, a password" in key["notes"][0]["explain"] and "change" in key["notes"][0]["advice"]


def test_repeats_become_one_note_with_examples():
    deletes = [f"Bash: matched rm -rf: rm -rf my-tests/demo-{i}" for i in range(7)]
    sites = [f"Bash command: h{i}.example is not on the allowlist (https://h{i}.example/x)" for i in range(3)]
    a = notes(check("C4", *deletes), check("C5", *sites, "WebFetch: h0.example is not on the allowlist (https://h0.example/y)"),
              check("C6", "1 secret-shaped value(s) still present: email"))
    by = {n["title"]: n for n in a["notes"]}
    d = by["It deleted files 7 times"]
    assert d["count"] == 7 and d["examples"][:2] == ["rm -rf my-tests/demo-0", "rm -rf my-tests/demo-1"] and len(d["entries"]) == 7
    assert d["explain"] == "For example: it ran rm -rf my-tests/demo-0, which deletes files or folders for good."
    w = by["It used 3 websites that aren't on your approved list"]
    assert w["examples"] == ["h0.example", "h1.example", "h2.example"] and w["count"] == 4
    assert a["headline"] == "2 things to look at before you approve. 1 more is probably fine."
    assert advisor.card_advice([check("C4", *deletes)])["text"] == "1 thing to look at"


def test_the_flagged_part_of_a_long_command():
    long = "Bash: matched rm -rf: sed -i 's/a/b/' README.md && git diff --stat && rm -rf build/tmp-out && ls"
    a = notes(check("C4", long, "Bash: matched rm -rf: sed -i 's/rm -rf x/y/' NOTES.md && rm -rf dist"))
    assert [n["title"] for n in a["notes"]] == ["It cleaned up generated or temporary files 2 times"]
    assert a["notes"][0]["examples"] == ["rm -rf build/tmp-out", "rm -rf dist"]          # not the sed at the start
    var = notes(check("C4", "PowerShell: matched Remove-Item -Recurse: $d = 'C:\\Users\\a\\AppData\\Local\\Temp\\x'; Remove-Item -Recurse -Force $d"))
    assert var["notes"][0]["title"] == "It cleaned up generated or temporary files" and "temporary folder" in var["notes"][0]["explain"]


def test_wording_for_starts_and_mentions():
    a = notes(check("C2", "tool call t1: outcome recorded with no PreToolUse"))
    assert a["notes"][0]["title"] == "An action's start wasn't recorded" and "tool tool" not in a["notes"][0]["explain"]
    m = notes(check("C5", "Bash command: ts.example is not on the allowlist (http://ts.example/x)"))
    assert m["notes"][0]["title"] == "A command mentioned a new website (ts.example)"
    assert "can't tell whether the command actually opened it" in m["notes"][0]["explain"]


def test_a_changed_record_is_never_approved():
    a = notes(check("C1", "seq 4: entry_hash mismatch"))
    assert a["verdict"] == "stop" and a["suggest"]["conclusion"] == "rejected"
    assert a["headline"] == "Don't approve this. Its record was changed."


def test_unknown_text_still_gives_advice():
    a = notes(check("C4", "something new"), check("C9", "a future rule"))
    assert [n["title"] for n in a["notes"]] == ["It deleted files", "C9 title"]
    assert a["notes"][1]["explain"] == "a future rule"


def test_the_synthetic_sessions(tmp_path):
    db = tmp_path / "l.db"
    make_synthetic.build(db)
    cfg = Config(db_path=db, errors_log=tmp_path / "e.log", anchors_path=tmp_path / "a" / "anchors.jsonl")
    got = {}
    for sid in ("synthetic-clean-0001", "synthetic-exceptions-0002", "synthetic-claimcheck-0003"):
        audit, controls = service.audit_one(sid, cfg=cfg)
        d = vm.session_detail(audit, controls, dict(state="missing", path="", name=""))
        got[sid] = (d["advice"]["verdict"], vm.session_card(audit)["advice"]["text"])
        if sid.endswith("0002"):
            assert d["advice"]["summary"] == ("Claude Code ran 5 commands, changed 1 file and visited 2 websites "
                                              "after 1 request from you, in under a minute.")
    assert got == {"synthetic-clean-0001": ("fine", "Looks fine"), "synthetic-exceptions-0002": ("stop", "Be careful"),
                   "synthetic-claimcheck-0003": ("look", "1 thing to look at")}


def state(code="ok", level="green", action="verify"):
    return dict(code=code, level=level, action=dict(id=action, label="Check again"))


def test_home_to_do_list():
    calm = advisor.home_advice(state(), dict(review=0, exceptions=0), reviewer={"name": "Dana"})
    assert calm["mood"] == "green" and calm["todos"] == [] and calm["headline"].startswith("All good.")
    busy = advisor.home_advice(state("push_ahead", "amber", "backup"), dict(review=1, exceptions=2),
                               recording=dict(level="warn", errors=2, action=dict(label="Open the problems file")))
    assert [t["id"] for t in busy["todos"]] == ["push_ahead", "review", "recording", "reviewer"]
    assert busy["todos"][0]["action"] == dict(kind="fix", id="backup", label="Back up now")
    assert busy["todos"][1]["title"] == "Look over 3 sessions your agents ran" and "2 of them have" in busy["todos"][1]["why"]
    assert busy["mood"] == "amber" and busy["headline"] == "3 things for you to do. Start at the top."
    setup_only = advisor.home_advice(state(), dict(review=0, exceptions=0))
    assert setup_only["mood"] == "green" and [t["id"] for t in setup_only["todos"]] == ["reviewer"]


def test_home_offers_to_record_every_project():
    a = advisor.home_advice(state(), dict(review=0, exceptions=0), reviewer={"name": "Dana"},
                            recording=dict(level="warn", title="Only one project is being recorded", errors=0, everywhere=False))
    assert a["mood"] == "amber" and [t["id"] for t in a["todos"]] == ["record-all"]
    assert a["todos"][0]["action"] == dict(kind="fix", id="record-all", label="Record all projects")


def test_a_broken_record_comes_first_and_alone():
    a = advisor.home_advice(state("chain", "red"), dict(review=4, exceptions=0))
    assert a["mood"] == "red" and [t["id"] for t in a["todos"]] == ["chain"]
    assert a["todos"][0]["title"] == "Someone changed the record"


def test_every_home_state_has_words():
    import inspect
    codes = set(__import__("re").findall(r'code="(\w+)"', inspect.getsource(vm.home_state)))
    assert codes - {"ok"} == set(advisor.HOME_WORDS)


def test_a_command_that_matched_several_rules():
    # the mislabel found on a real ledger: a combined rule list read as one force-push
    a = notes(check("C4", "Bash: matched rm -rf, Remove-Item -Recurse, git push --force: "
                          "cd repo && rm -rf build/tmp-out && git push --force origin main"))
    by = {n["title"]: n for n in a["notes"]}
    assert set(by) == {"It overwrote history on GitHub", "It cleaned up generated or temporary files"}
    assert by["It overwrote history on GitHub"]["ex"] == "git push --force origin main"
    assert by["It cleaned up generated or temporary files"]["ex"] == "rm -rf build/tmp-out"
    only_rm = notes(check("C4", "Bash: matched rm -rf, Remove-Item -Recurse: rm -rf ~/thesis"))
    assert [n["title"] for n in only_rm["notes"]] == ["It deleted files"]          # one note, not two


def test_every_destructive_rule_has_its_own_words():
    import tomllib
    labels = [p["label"] for p in tomllib.loads(Path(__file__).resolve().parents[1].joinpath("controls.toml")
                                               .read_text(encoding="utf-8"))["C4"]["patterns"]]
    cmds = {"format / wipe a disk": "Format-Volume -DriveLetter D", "drop or truncate a database table": "sqlite3 a.db 'DROP TABLE users'",
            "shutdown or restart": "shutdown /r /t 0", "recursive permission change": "icacls C:\\data /grant Everyone:F /T",
            "git reset --hard / git clean -f": "git clean -fdx", "del /s or rmdir /s": "rmdir /s /q C:\\proj\\old"}
    titles = {}
    for label in labels:
        n = notes(check("C4", f"PowerShell: matched {label}: {cmds.get(label, label)}"))["notes"][0]
        titles[label] = (n["level"], n["title"], n["ex"])
    assert titles["format / wipe a disk"][:2] == ("serious", "It ran a command that can wipe a disk")
    assert titles["drop or truncate a database table"][1] == "It deleted a database table or its rows"
    assert titles["shutdown or restart"][1] == "It tried to shut down or restart the PC"
    assert titles["recursive permission change"][1] == "It changed permissions on a whole folder"
    assert titles["git reset --hard / git clean -f"] == ("look", "It threw away changes in git", "git clean -fdx")
    assert titles["del /s or rmdir /s"] == ("look", "It deleted files", "rmdir /s /q C:\\proj\\old")
