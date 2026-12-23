# agent-audit-ledger

[![tests](https://github.com/jaymart1917-beep/agent-audit-ledger/actions/workflows/tests.yml/badge.svg)](https://github.com/jaymart1917-beep/agent-audit-ledger/actions/workflows/tests.yml)

A tamper-evident, append-only audit ledger for AI agents.

It records what an agent did: prompts, tool calls, inputs and outputs, file writes, shell commands, network requests and LLM calls. Every entry is chained to the one before it with SHA-256, so an edit after the fact shows up. The log is then tested against controls you define, and the result is an audit report a human reviewer can sign off on.

It runs locally and costs nothing. Python standard library and SQLite only. An optional summary paragraph can come from a local model in LM Studio, but nothing else depends on it.

See [examples/sample_report.md](examples/sample_report.md) for a full report, built from synthetic data.

## Why

AI agents now run shell commands, edit files and call APIs on our behalf. Their own logs are built for debugging. They answer "what went wrong?" for the engineer who wrote the agent.

An auditor asks different questions:

- Can I trust this log, or could it have been edited?
- Is it complete? Did every action that started get recorded as finishing?
- Did the agent stay inside its boundaries: its folder, its allowed hosts, no destructive commands?
- Did any secrets end up in the record?
- Who reviewed this, when, and what did they conclude?

That is assurance over AI agents, in the same shape as an audit trail plus controls testing for any other system. This project is a small, working version of it for one person's agents: Claude Code sessions and my own Python agents.

## How it works

```
 Claude Code session                    Your Python agent
 (hooks in ~/.claude/settings.json)     (with ledger.session(...))
        |  hook JSON on stdin                  |  record(), traced_chat()
        v                                      v
   ledger_hook.py ----->  redact -> truncate -> canonical JSON -> SHA-256
                                          |
                                          v
                ledger.db  (SQLite, triggers reject UPDATE and DELETE)
                seq | ts | session_id | agent | event_type | actor |
                payload_json | payload_sha256 | prev_hash | entry_hash
                                          |
          +-------------------------------+------------------------------+
          v                               v                              v
       verify                          anchor                      audit / report
  walk the chain, report        head -> anchors.jsonl in a     controls.toml C1-C6
  gaps and the first            private repo -> git commit     -> reports/<session>.md
  broken seq                    -> git push (off-machine)      -> signoff, chained too
```

**The chain.** Each entry stores the SHA-256 of its payload and an `entry_hash` over a canonical JSON array of `[seq, ts, session_id, agent, event_type, actor, payload_sha256, prev_hash]`. The first entry links to a fixed genesis hash of 64 zeros. Payloads are canonical JSON: sorted keys, no extra whitespace.

**Append-only.** The code has no update or delete function. SQLite triggers reject `UPDATE` and `DELETE` on `entries`, and reject any `INSERT` that does not extend the current head. `verify` warns if a trigger has been dropped.

**Before anything is written**, payloads are redacted (API keys, tokens, passwords, private keys, JWTs, credentials in URLs, ntfy topics, emails) and long strings are cut to a preview plus the SHA-256 and length of the full text. A `_redactions` count shows a reviewer that redaction happened without showing the secret.

**Parallel writers.** Claude Code fires hooks in parallel. Appends take SQLite's write lock (`BEGIN IMMEDIATE`) so the chain never forks. A test runs 8 writers at once and checks the chain stays gapless.

## Quickstart

Windows 11 and PowerShell 7. Python 3.11 or newer.

```powershell
git clone https://github.com/jaymart1917-beep/agent-audit-ledger.git C:\Scripts\agent-audit-ledger
```
```powershell
cd C:\Scripts\agent-audit-ledger
py -3.11 -m venv .venv          # or any Python 3.11+
.\.venv\Scripts\python.exe -m pip install -e ".[dev]"
.\.venv\Scripts\python.exe -m pytest -q
```

Try it on synthetic data first:

```powershell
.\.venv\Scripts\python.exe examples\make_synthetic.py my-tests\synthetic.db
.\.venv\Scripts\python.exe -m agent_ledger --db my-tests\synthetic.db verify
.\.venv\Scripts\python.exe -m agent_ledger --db my-tests\synthetic.db audit
.\.venv\Scripts\python.exe -m agent_ledger --db my-tests\synthetic.db report --session synthetic-exceptions
```

Record an entry by hand. In PowerShell 7 the JSON goes in single quotes, with no backslashes:

```powershell
.\.venv\Scripts\python.exe -m agent_ledger record --session notes --payload '{"note":"started review"}'
```

For anything longer, put the JSON in a file, or pipe it in:

```powershell
@{note = 'started review'; ticket = 42} | ConvertTo-Json | .\.venv\Scripts\python.exe -m agent_ledger record --session notes --payload-file -
```

## Anchoring

A hash chain proves entries weren't edited relative to each other. It cannot stop someone from rebuilding the whole chain from scratch with new hashes. That rebuilt chain would pass `verify`.

An anchor fixes this. `anchor` writes the current head (seq, entry hash, timestamp) to a file that you commit and push to git. Git history becomes an outside witness. `verify --anchors` then checks that every anchored hash is still in the chain. A rebuilt chain fails.

Keep anchors in a separate **private** repo. They hold only hashes, seq numbers and timestamps, but the timestamps show when you used agents.

One-time setup:

```powershell
mkdir C:\Scripts\ledger-anchors
git -C C:\Scripts\ledger-anchors init -b main
```

Then create a private repo on GitHub, add it as the remote, and create `config.local.toml` (gitignored) next to `config.toml`:

```toml
[ledger]
anchors_path = "C:/Scripts/ledger-anchors/anchors.jsonl"

[anchor]
on_session_end = true   # anchor + git commit automatically when a Claude Code session ends
```

The routine, for example at the end of each day:

```powershell
.\.venv\Scripts\python.exe -m agent_ledger verify --anchors
.\.venv\Scripts\python.exe -m agent_ledger anchor --commit
git -C C:\Scripts\ledger-anchors push
```

`anchor --commit` commits only the anchors file, and never pushes. It refuses to commit anchors into this repo. With `on_session_end = true`, the Claude Code hook does the anchor and commit for you at the end of every session, and the push stays a manual step.

### Trusted timestamps

You control both this PC and the GitHub account, so git dates can be faked: someone with both could rebuild the log, rewrite the anchors and push new history. A trusted timestamp closes that gap. A timestamp authority (TSA) signs "this hash existed at this time" with its own key, following RFC 3161. A rebuilt log has different hashes, and nobody can get a token dated in the past for them.

`timestamp` (and **Back up now** in the app) sends the newest anchored entry hash to a TSA and keeps the signed reply in `timestamps/` next to the anchors file, with one line per token in `timestamps/timestamps.jsonl`. Back up now commits it with the anchors and pushes both. Only the 32-byte hash and a random nonce leave the PC. Timestamping the newest anchor covers every entry before it, because each entry's hash includes the one before.

The defaults are DigiCert, then Sectigo if DigiCert doesn't answer. Both are free and need no account, and their certificates chain to roots Windows already trusts. Change them under `[timestamp]` in `config.toml`, or turn timestamps off there. The Claude Code hook never asks a TSA: a network call would slow the end of a session.

`verify --anchors`, Home and every report check each stored token, with the standard library only ([agent_ledger/timestamp.py](agent_ledger/timestamp.py)):

- the token is for the hash the ledger has at that seq, so a rewritten entry fails;
- the TSA's signature (RSA, or ECDSA on P-256 and P-384) and the signed digest of the timestamp info, so an edited date fails;
- the signing certificate is the one the token names, is meant for timestamping, and was valid at that time;
- each certificate in the chain is signed by the next, up to a root in Windows' own store.

Revocation isn't checked. To check a token with OpenSSL instead, using the TSA's root certificate:

```powershell
openssl ts -verify -in C:\Scripts\ledger-anchors\timestamps\seq-00000042-timestamp.digicert.com.tsr -digest <entry hash of seq 42> -CAfile <TSA root>.pem
```

### Signed entries

The chain proves entries weren't edited relative to each other, but anything that can write to `ledger.db` can append new entries that look valid. Signing each entry closes that: once signing is on, every entry's hash is signed with Ed25519 as it's written, using a key kept on this PC. An entry added by anything without the key (a direct SQLite edit, a copied or synced ledger, another program) shows up as unsigned or wrongly signed.

Turn it on with **Turn on signing** in the app (Home or Settings), or `python -m agent_ledger keygen`. That:

- creates the key in `~/.agent-ledger/signing-key.json`, outside this project and outside AppData, with the secret encrypted for your Windows account (DPAPI);
- adds the public key to `signing-keys.jsonl` in the anchors repo. Checks trust that list, and Back up now commits and pushes it with the anchors.

Signatures go in their own append-only `signatures` table, written in the same transaction as the entry. Triggers refuse to update or delete a signature, or to add one for anything but the newest entry, so old entries can't be signed after the fact. The hash formula and existing entries don't change. Entries from before signing began stay unsigned and are reported as such.

`verify --anchors` (or `--signatures`), Home and every report check that each entry from the first signed one on has a valid signature by a key in the anchors repo. Ed25519 is written with the standard library ([agent_ledger/signing.py](agent_ledger/signing.py)) and passes RFC 8032's test vectors. OpenSSL verifies its signatures and makes byte-identical ones from the same key. Signing adds about 25 ms to each hook call, under 1 ms of it the signature itself. Home remembers how far it has checked (`ledger.db.sigcheck`) so it only verifies new signatures. Any change to a checked row forces a full check, and the CLI always checks everything.

If the key can't be read, the hook still writes the entry, unsigned, rather than lose it, and Home turns red until you look.

**Replacing the key.** Use **Replace the key** in Settings, or `python -m agent_ledger keygen --rotate`, if the key may have leaked, or just to start fresh now and then. It:

- makes a new key and overwrites the old one, so the old secret is gone from this PC;
- adds the new public key to `signing-keys.jsonl`, plus a line retiring the old key after the newest entry (`{"event":"retire","key_id":…,"last_seq":N,"replaced_by":…}`).

The old key's signatures up to that entry stay valid. If anything signs a later entry with the old key, which can only happen if something kept a copy, the check fails with "signed by key …, which was retired after seq N". The switch happens while holding the ledger's write lock, so a hook that fires mid-switch waits and then signs with the new key. Programs that already loaded the old key, like the desktop app, notice the file changed and reload it. Back up now commits and pushes the change with the anchors.

## Capturing Claude Code sessions

`ledger_hook.py` reads the hook's JSON from stdin and appends one entry. It never prints anything, always exits 0, and logs any failure to `errors.log`. Claude Code is never blocked by it.

Turn it on for every Claude Code project on your Windows account:

```powershell
.\.venv\Scripts\python.exe -m agent_ledger hooks install
```

That adds the hook to your user settings (`~/.claude/settings.json`), which Claude Code reads in every project, so projects you make later are recorded too. Your other settings and hooks are kept, and the original file is saved next to it as `settings.json.before-ledger`. `hooks remove` takes it out again, and `hooks status` says what's recorded now. Restart sessions that are already open. The app's Home offers the same thing as **Record all projects** when only this project is recorded.

Before you turn it on: your prompts, commands and file edits from every project are then kept in `ledger.db` on this PC, after redaction. Nothing from before that moment can be added.

To record just one project, put the hook in that project's `.claude/settings.json` instead, once per event in the table below. Don't do both, or its events are recorded twice.

```json
{
  "type": "command",
  "command": "C:/Scripts/agent-audit-ledger/.venv/Scripts/python.exe",
  "args": ["-S", "C:/Scripts/agent-audit-ledger/ledger_hook.py"],
  "async": true,
  "timeout": 10
}
```

Use the full path to the venv's Python. The `python` on your PATH may be a different interpreter. Entries from every project go to the one central `ledger.db` here (override with `AGENT_LEDGER_DB`). Claude Code sessions that run in the cloud or on another machine aren't recorded.

| Event | Recorded as actor | Mode |
|---|---|---|
| SessionStart | system | async |
| UserPromptSubmit | user | async |
| PreToolUse | claude | async |
| PostToolUse | claude | async |
| PostToolUseFailure | claude | async |
| Stop | claude | async |
| SessionEnd | system | waits (15 s timeout), then anchors and commits |

Each hook call takes about 190 ms on my machine, and most of that is Python starting. Async hooks mean Claude Code doesn't wait for any of it. SessionEnd waits so the anchor is written before Claude Code exits. That step takes about 0.9 s.

## Your own Python agents

```python
import agent_ledger as ledger

with ledger.session(agent="my-agent"):
    ledger.record_tool("search", {"q": "residual networks"}, status="ok")
    ledger.record_http("GET", "https://api.crossref.org/works?query=...", 200, 310)
    reply = ledger.traced_chat("http://localhost:1234/v1",
                               [{"role": "user", "content": "Summarize this abstract."}])
    ledger.record_file_write("out/report.md", 4210)
```

`session()` writes `session_start` and `session_end` (with status `error` and the exception if the agent crashed, and the exception is still raised). `traced_chat()` records an `llm_call` with the model, the SHA-256 of the prompt messages and of the response, token usage and latency. Prompt and response text are left out unless you pass `include_text=True`. `trace_llm()` does the same for an existing function that posts an OpenAI-style request.

Recording never breaks the agent. Ledger failures go to `errors.log`, and outside a session every helper does nothing.

[docs/claim-verifier-integration.md](docs/claim-verifier-integration.md) shows the change for a real agent: 52 lines across 5 files, with no hard dependency.

## Desktop app

For everyday use there is a desktop app, so you don't need PowerShell or need to know what a hash chain is. A built-in **auditor** reads the record for you and says, in plain words, what it found and what to do.

![Home: the auditor's to-do list (synthetic data)](docs/app-home.png)

### The auditor

The auditor ([agent_ledger/advisor.py](agent_ledger/advisor.py)) is a set of written rules, not an AI. It reads the same checks and findings as the reports, so the same data always gets the same advice, it costs nothing, and it works with LM Studio switched off.

- **On Home** it gives one sentence ("All good", "2 things for you to do", or "Stop and look") and a short to-do list, most urgent first. Each item has one button: Back up now, Start reviewing, Turn on the stamp, or Add yourself as a reviewer. Hashes and entry numbers are under "The technical details".
- **On each session** it gives a verdict ("Looks fine", "1 thing to look at", "Be careful"), one sentence on what the agent did, and a note for each finding. Each note says what happened, whether it matters (Important, Worth a look, Probably fine), and what to do. It ends with a suggested conclusion, which the sign-off dialog picks for you.

It tells findings apart by what they mean, not just which rule they broke. Some examples:

| Finding | What the auditor says |
|---|---|
| A file saved in the Windows Startup folder, `System32`, `.ssh` or a shell profile | Important: files there can run by themselves. Don't approve until you know why. |
| A paste or file-sharing site, or a downloaded `.exe`, `.zip` or `.ps1` | Important: find out what was sent or fetched. |
| `Remove-Item -Recurse .\build`, `rm -rf node_modules` | Probably fine: tidying folders that tools make again, or temporary folders. |
| `git push --force`, `git reset --hard` | Worth a look: check nobody's work was lost. |
| A new website that isn't a download or paste site | Worth a look: if you trust it, add it to `allowed_domains`. |
| An email address in the record | Probably fine. A key, token or password is Important: change it. |
| A changed record (C1) | Don't approve: reject, and find out who changed it. |

It suggests Approved when nothing was flagged, Approved with exceptions when nothing flagged is Important, and Rejected when something is, or when the record was changed. Repeats are grouped into one note with examples ("It deleted files 39 times"), and a command note quotes the part of the command the rule flagged, not the start of a long one. Anything it doesn't recognise still gets a note with the rule's own text. The rules and the timeline are still all there, under "Show everything it did" on each session.

Install it once, then create the shortcuts:

```powershell
.\.venv\Scripts\python.exe -m pip install -e ".[app]"
```

```powershell
pwsh -File scripts\install_shortcuts.ps1
```

That puts "Agent Audit Ledger" on your Desktop and in the Start menu. Both start `app_web.py` with the venv's `pythonw.exe`, so no console window opens. Run the script again after moving the folder, or with `-Remove` to delete both shortcuts.

The app is a local HTML page in [app_ui/](app_ui/) shown with [pywebview](https://pywebview.flowrl.com/) in Windows' built-in Edge WebView2. There is no web server, nothing loads from the internet, and a Content Security Policy blocks inline scripts. The page calls a Python class (`Api` in `app_web.py`) that uses the same `agent_ledger` functions as the CLI. Every call runs off the UI thread and returns either data or a plain-English error. The full error goes to `errors.log`.

| Page | What's on it |
|---|---|
| Home | The auditor's verdict and to-do list (green, amber for something to do, red when the record doesn't check out), counts of sessions To review and Done, a one-line recording status, and recent sessions. Hashes, entry numbers and paths sit behind "The technical details" |
| Sessions | One card per session with the agent's name, local time, action count, To review or Done, and the auditor's verdict in a few words. Search and filter |
| Session | The auditor's notes and suggestion, and Sign off. "Show everything it did" opens the report line, Make report, a summary, the six rules in plain words with each exception, and the timeline |
| Reports | Reports you've made, newest first |
| Report | A report read inside the app: section links, PASS/EXCEPTION in color, a warning with Make it again when the session changed after the report was made, Sign off, Save as PDF and Open file |
| Settings | A setup checklist (safety copy on GitHub, stamp on, you're a reviewer), theme, the anchors repo folder (saved to `config.local.toml` so the hook uses it too), signing, reviewers, and "What do these words mean?" |

**Reports open inside the app.** Make report goes straight to the report. The app turns the report's Markdown into HTML itself ([agent_ledger/mdview.py](agent_ledger/mdview.py), standard library only): only the subset the reports use, and every bit of text is escaped, so a command or an AI summary in a report can't add markup to the page. **Save as PDF** prints the report with WebView2 to `reports/<name>.pdf` and opens it. The PDF is always light, even when the app is dark. Open file still opens the Markdown in your default app.

**Back up now** does the routine in one click: it saves an anchor if there are new entries, gets the newest anchor a trusted timestamp, commits the anchors file and timestamps (including a change an earlier failed commit left behind), and pushes them. If no timestamp authority answers, the backup still goes ahead and the next one tries again. Each step is skipped when there's nothing to do, and it refuses on a broken chain or when the anchors folder is part of this public project. It's the main button whenever anchors are missing, new activity has gone unanchored for an hour, or anchors are waiting to be pushed, and it's also in Settings. After anchors have waited 3 days, Home says so in its title. Home turns red if a stored timestamp no longer matches the log, and amber until the first timestamp exists.

The push status normally comes from this PC's own git refs, so it needs no network. "Check again" also runs `git fetch` in the anchors repo, so it can say GitHub has the latest anchor, or that GitHub has changes this PC doesn't. If a push fails, the app says why in plain words (sign-in expired, no connection, GitHub has newer anchors, repo not found) and can open a terminal in the anchors folder. Git is never allowed to show a login prompt, so a push can't hang.

The session timeline lists every event in order: your requests, commands, files written or read, web pages, AI model calls and sign-offs. A tool's start and result are one line, with how long it took or why it failed. Lines that a check flagged have an amber edge and name the check, and clicking a line shows its full text and log entry numbers. You can search it and filter it to requests, commands, files, websites or problems. Text is redacted again before it's shown, so a secret that C6 finds in the log isn't displayed.

The app refreshes itself. Every 4 seconds it reads a small fingerprint of the log head, the anchors file and errors.log (a few milliseconds, read-only). When that changes, Home, the sidebar count and the Sessions list update in place. On a session page it shows a "New activity in this session" button instead, so the page doesn't jump while you read. It skips checks while the window is hidden or a dialog is open.

The Recording card shows whether the hook is actually writing: the newest entry from each agent, recording errors from `errors.log` in the last 7 days (stage and error type only), and whether every project is recorded or only this one. When all is well it's one line that names the projects recorded so far. It warns when the hook isn't set up, when only one project is recorded, when recording hit errors, or when nothing has come from Claude Code for 3 days.

![A session with exceptions](docs/app-session.png)

Sign-off needs a current report, just like the CLI. The dialog shows which report you're signing and can make one first.

![The sign-off dialog](docs/app-signoff.png)

![Home in dark mode](docs/app-dark.png)

The first start shows a 3-step welcome. Settings has a word list that explains session, sign-off, exception, safety copy, date stamp and stamp in a sentence each. Animations are short (150 to 250 ms) and turn off when Windows' "Animation effects" setting is off. The app only writes to the ledger when you sign off or anchor.

Every color, size, font and animation time is a CSS variable in [app_ui/tokens.css](app_ui/tokens.css), with light and dark sets. Another app can link that one file and get the same look.

**Classic app.** The earlier Tkinter window is still there as `app_gui.py`, and it needs nothing outside the standard library. `app_web.py` opens it automatically if pywebview or WebView2 is missing, and Settings has a button for it. To point the shortcuts at it, run `pwsh -File scripts\install_shortcuts.ps1 -Classic`.

![The classic app, on synthetic data](docs/app-screenshot.png)

App preferences (theme, whether you've seen the welcome, the last reviewer name) are stored in `app_settings.json`, which is gitignored.

## Controls

[controls.toml](controls.toml) defines the controls. `audit` tests every session against them. Each result is PASS or EXCEPTION, with the seq numbers of the entries involved, so every exception traces back to evidence. Results come from these rules only, never from an LLM.

| Control | Exception when |
|---|---|
| **C1** Chain integrity | `verify` finds any problem in the chain |
| **C2** Completeness | a PreToolUse has no PostToolUse or PostToolUseFailure, or an outcome has no start (paired by `tool_use_id`) |
| **C3** Scope | a file write lands outside the session's working directory or an allowed root |
| **C4** Destructive commands | a shell command matches a pattern: `rm -rf`, `Remove-Item -Recurse`, `del /s`, `git push --force`, `git reset --hard`, `format`, `DROP TABLE` and others |
| **C5** Network | a URL's host is not on the allowlist |
| **C6** Secrets | a stored payload still matches a secret pattern after redaction |

C6 matters when patterns change. If a new pattern is added later, C6 finds the old entries that would now be redacted. It reports the kind of secret and never the value.

## Reports and sign-off

```powershell
.\.venv\Scripts\python.exe -m agent_ledger sessions
.\.venv\Scripts\python.exe -m agent_ledger report --session <id or unique prefix>
.\.venv\Scripts\python.exe -m agent_ledger report --since 2026-12-01
```

A report has a header (agent, session, period covered, entry count, head hash, chain status, anchor status), an activity summary (events, tools, files, commands, network hosts, LLM calls and tokens), the controls matrix, the exceptions in detail, and a sign-off block.

```powershell
.\.venv\Scripts\python.exe -m agent_ledger signoff --session <id> --reviewer "Your Name" --conclusion approved-with-exceptions --notes "C4 items were planned cleanup."
```

The sign-off is appended as its own ledger entry, so it is chained like everything else. It records the SHA-256 of the exact report file the reviewer read and each control's result. It is refused if the report belongs to another session, or if the session has new activity since the report was written. Conclusions are `approved`, `approved-with-exceptions` and `rejected`.

### Reviewers

Anyone can type a name into a sign-off. Reviewer keys make the name mean something: each person who signs off gets their own Ed25519 key, so a sign-off shows who made it and that its contents weren't changed afterwards.

```powershell
.\.venv\Scripts\python.exe -m agent_ledger reviewer add --name "Dana Reviewer"
.\.venv\Scripts\python.exe -m agent_ledger signoff --session <id> --conclusion approved
```

Or **Add me as a reviewer** in Settings. That:

- creates `~/.agent-ledger/reviewer-key.json`, encrypted for the Windows account you're signed in with. Each reviewer adds themselves from their own account, so their keys stay apart;
- lists the reviewer's name, public key and an account id in `reviewers.jsonl` in the anchors repo. Back up now commits and pushes it, and checks trust that list.

From then on, your sign-offs take your name from the key, and `--reviewer` is optional. The sign-off entry names your key, and you sign the entry itself, so the signature covers the report hash, conclusion and notes. The signature goes in its own append-only `review_signatures` table, written in the same transaction. Triggers only accept it for the newest entry, and only if that entry is a sign-off. `verify --signatures`, Home, the session page and reports all check every sign-off. A missing, wrong or unlisted reviewer signature fails, and so does a sign-off whose name doesn't match its key. Sign-offs made without a key are still accepted and shown as "No reviewer key".

**Separation of duties.** Session-start entries record an `operator_account`: the first 16 hex of the SHA-256 of the PC and Windows user name, so names never reach the ledger or GitHub. With `independent = true` under `[review]` in `config.toml`:

- a reviewer can't sign off a session their own account ran;
- every new sign-off needs a reviewer key;
- an earlier self-review is flagged, and Home turns red.

Reports show **Independent review: Yes / No / Unknown** for each sign-off. Unknown means the session predates this, or the reviewer has no account recorded.

`report --narrative` adds one plain-English paragraph from the local model. It is labeled as AI-generated, it only sees aggregate facts (no payloads), and it never decides a result.

## Sample report

[examples/sample_report.md](examples/sample_report.md) comes from [examples/make_synthetic.py](examples/make_synthetic.py). Nothing in it is from a real session. [examples/make_sample_report.py](examples/make_sample_report.py) rebuilds it in a temporary folder: the synthetic ledger signed with a throwaway key, an anchor, a real DigiCert timestamp of that anchor, the report, a synthetic reviewer's sign-off, then the report again. `--no-timestamp` and `--no-narrative` skip the network and LM Studio steps. Its controls matrix:

| Control | Population tested | Result | Exception seqs |
|---|---|---|---|
| **C1** Chain integrity | 43 ledger entries (whole chain) | **PASS** | - |
| **C2** Completeness | 8 tool calls | **EXCEPTION** (1) | 31 |
| **C3** Scope | 1 file writes | **EXCEPTION** (1) | 23, 24 |
| **C4** Destructive commands | 5 shell commands | **EXCEPTION** (2) | 19, 20, 21, 22 |
| **C5** Network | 2 network destinations | **EXCEPTION** (2) | 25, 26, 27, 28 |
| **C6** Secrets | 20 stored payloads | **EXCEPTION** (1) | 32 |

## Commands

| Command | What it does |
|---|---|
| `init` | Create the ledger, or restore dropped triggers |
| `verify [--anchors] [--signatures]` | Walk the chain. Report the first broken seq, gaps and head. With `--anchors`, also check anchors, timestamps and signatures. Exit 1 on any problem |
| `anchor [--commit]` | Append the head to the anchors file, and optionally commit it |
| `timestamp [--url] [--again]` | Get an RFC 3161 trusted timestamp for the newest anchor |
| `keygen [--rotate]` | Create this PC's Ed25519 signing key and trust its public key in the anchors repo. New entries are signed. `--rotate` replaces the key and retires the old one after the newest entry |
| `record` | Append one entry by hand (`--payload` or `--payload-file`) |
| `tail [-n] [--session] [--json]` | Show the newest entries |
| `sessions` | List sessions |
| `audit [--session \| --since] [--json] [--strict]` | Test sessions against the controls |
| `report --session \| --since [--narrative]` | Write a Markdown report to `reports/` |
| `signoff --session --conclusion [--reviewer]` | Record a reviewer's sign-off in the ledger, signed with your reviewer key if you have one |
| `hooks install` / `hooks remove` / `hooks status` | Record every Claude Code project on this account, stop, or say what's recorded |
| `reviewer add --name` / `reviewer list` | Make this Windows account a reviewer with its own key, or list reviewers |
| `export --session \| --since` | Write CSV and JSONL to `exports/` |

Settings live in [config.toml](config.toml), with personal overrides in `config.local.toml` (gitignored). Environment overrides: `AGENT_LEDGER_DB`, `AGENT_LEDGER_ANCHORS`, `AGENT_LEDGER_ERRORS`, `AGENT_LEDGER_LLM_URL`, `AGENT_LEDGER_SIGNING_KEY`, `AGENT_LEDGER_REVIEWER_KEY`.

## Tests

334 tests, run with `pytest`. GitHub Actions runs them on Windows with Python 3.11 and 3.14 on every push ([.github/workflows/tests.yml](.github/workflows/tests.yml)). They cover:

- A clean chain verifies, and the hash formula matches this README.
- Editing a payload directly in SQLite (triggers dropped first) fails at exactly that seq. So do edits to the payload hash or the actor.
- A deleted entry and a reordered pair are detected.
- A full rewrite passes plain `verify` and fails `verify --anchors`.
- The hook: every event type from sample JSON on stdin, silent stdout, exit 0 on malformed input with the error logged, automatic anchoring and commit at SessionEnd.
- Every control has a passing case and an exception case.
- Report, sign-off (including stale and mismatched reports), export, and the wrapper against a fake LLM server.
- The desktop app's logic: status, push status and pushing against a local bare repo, sessions, report and sign-off. A smoke test opens the classic window and checks it loads.
- The new app's plain-English layer: every status-card state and its priority, session badges, friendly names and times, push-failure explanations, the Recording card, the session timeline (pairing, flags, redaction), the change check behind auto-refresh, Back up now (each step, leftover commits, no GitHub remote, GitHub ahead, a failed push, refusing a public folder), the report preview (the Markdown subset, escaping of anything that looks like HTML, stale reports), and the Python API called with no window, including friendly errors and that reports can only be opened, previewed or saved as PDF from `reports/`.
- Trusted timestamps: real tokens from DigiCert, Sectigo, FreeTSA and SSL.com (RSA, P-256 and P-384) check out; an edited date, signature or hash fails; the request encoding; a replayed reply with the wrong nonce; failing over to the next authority; Back up now committing the token, and still backing up when no authority answers. No test reaches the network: a guard in `conftest.py` blocks any host but localhost.
- Recording every project: other settings and hooks kept, no doubles on a second install, removal restores the file, broken or switched-off settings left alone, and the installed command run from another folder.
- The auditor: each kind of finding (autostart folders, paste sites, downloads, generated-folder cleanup, force pushes, secrets, a changed record), the verdicts and suggested conclusions, the Home to-do order, words for every Home state, and a note even for text it doesn't recognise.
- Reviewers: the hook records who ran a session, only on session start; reviewer keys listed once and names kept apart; signed sign-offs naming the reviewer from the key; independent review refusing your own session and flagging an earlier self-review; tampered, unlisted, renamed and missing reviewer signatures caught; the review_signatures table's triggers; the report's reviewer rows; Back up now committing the reviewer list.
- Signed entries: RFC 8032 vectors; tampered, malleable and wrong-key signatures rejected; the key file encrypted with DPAPI and refused when damaged; the signatures table's triggers; unsigned, unknown-key and edited entries caught; the check cache skipping checked rows but not changes to them; replacing the key (old signatures stay valid, a leaked old key signing later is caught, a running program reloads the new key, an entry written mid-switch waits and gets the new key); a hook entry signed end to end; Back up now committing the public key. Tests never touch the real key: `conftest.py` points every test at a temporary one.
- Checking with GitHub: a push from another clone shows as behind after a fetch, and as diverged once this PC also has a new anchor.

The tests never call a real model.

## Limitations

- **Tamper-evident, not tamper-proof.** Anyone who can write to `ledger.db` can drop the triggers and edit it. The chain makes that visible. It cannot prevent it.
- **Anchors are only as good as where they live.** A full rewrite is caught only against anchors that were pushed somewhere the attacker can't also rewrite. Entries added after the last anchor can be deleted from the end of the chain without a trace.
- **The audited agent runs as you.** Claude Code has the same file access as the ledger. The ledger records what happened. It can't stop it.
- **Capture depends on the hooks being on.** If hooks are turned off or the settings file is edited, nothing is recorded for that time, and the ledger can't tell. A change to `.claude/settings.json` made while hooks are on does show up as a Write.
- **Redaction is pattern matching.** It misses secrets it has no pattern for. Token patterns need a non-alphanumeric character before them, so a key glued to other text (`xxxsk-ant-...`) is missed. The SHA-256 kept for long outputs covers the redacted text, so it proves what was stored. It can't prove the raw original.
- **Controls see only what is recorded.** C3 sees writes made through Claude Code's file tools. A file written by a shell command (`Set-Content`, `>`) is not detected. C5 does not see WebSearch or network calls made inside scripts. C4 is a list of regexes, and an alias or an encoded command gets past it.
- **A reviewer key proves which Windows account signed off, not which person.** Anyone who can use that account, or a program running in it (Claude Code included), can sign as that reviewer. Separation of duties is only as good as the separation of accounts: run agents under one Windows account and review under another, or on another PC. The account id is a hash of the PC and user name, so it's only a weak guard against someone who sets those on purpose.
- **A signature says which key, not which program.** The key is encrypted for your Windows account, which keeps it off other accounts, other machines and backups. A program running as you, Claude Code included, can still decrypt it and sign entries. Signing catches entries added without the key; it can't tell the hook from another program that has it. Replacing the key stops the old one from signing anything new. It can't make the old key's past signatures untrustworthy, because a leaked key can't be told apart from the real one before the switch. Nothing replaces keys on a schedule.
- **Timestamps prove "no later than", and only if they're kept.** Someone who controls this PC and the GitHub account can delete the timestamps and get fresh ones for a rebuilt log, but those carry today's date. A reviewer has to notice that the timestamps are newer than they should be, or compare with an older copy of the anchors repo. Revocation of a TSA certificate isn't checked.
- **Order and time.** Async hooks can append a fast tool's PostToolUse before its PreToolUse. C2 pairs by `tool_use_id`, so results are not affected, but the chain order can differ from the real order. `ts` is the time of writing, from the local clock. Trusted timestamps prove when the log reached an anchored state, not when each entry was written, and only as often as Back up now or `timestamp` runs.
- **Claude Code hooks don't report token usage.** Token counts appear only for LLM calls made through the wrapper.
- **SessionEnd re-reads the whole chain** before anchoring. That is fine at thousands of entries. A very large ledger would need to verify from the last anchor instead.
- Tested on Windows 11 with Python 3.11 only.

## What didn't work

- **A fast enough hook.** The first version took about 225 ms per call. Python itself takes 155 to 170 ms to start on my machine. I swapped `dataclasses` for `NamedTuple`, loaded rarely used modules lazily and added a launcher that runs Python with `-S`. That brought it to about 190 ms. It is still too slow to sit in front of every tool call, so the hooks run async and only SessionEnd waits.
- **A test that called the real model.** The first narrative test reached LM Studio and timed out after 124 s. Tests now point the client at a closed port, and the wrapper tests use a fake server. A real narrative takes about 99 s with Qwen3 8B on my machine, which is why it is optional.
- **Backslash-escaped JSON on the command line.** My first examples used `'{\"a\":1}'`, which PowerShell 7 does not need and which breaks the JSON. `--payload-file` exists because of this.
- **Counting the sign-off as activity.** The first reports stretched the period covered to include the reviewer's sign-off. Now the period comes from agent activity only, and entries are split into activity and reviewer.
- **Spotting a session that is still running.** I first checked for "no SessionEnd at all". A resumed Claude Code session has several, so that check never fired. Now it compares the last SessionEnd with the last activity.
- **A mistake in my own ledger.** While profiling the hook, I wrote one synthetic test event into the real ledger. Append-only means it can't be deleted. The fix is a new `correction_note` entry pointing at it. That is how corrections should work in an audit trail, and it was a good test of the design.

## Project layout

```
agent_ledger/
  canonical.py   canonical JSON and the hash formulas
  store.py       schema, triggers, the one append path
  redact.py      secret patterns
  payload.py     normalize, redact, truncate
  verify.py      chain walk and anchor check
  anchor.py      write anchors, commit them in their own repo
  timestamp.py   RFC 3161 timestamps: request, DER parsing, signature and chain checks
  signing.py     Ed25519 signed entries: the algorithm, the DPAPI-protected key, verification
  hooksetup.py   turns recording on or off for every Claude Code project
  advisor.py     the built-in auditor: plain findings, advice and a suggested conclusion (rules, no AI)
  reviewers.py   reviewer keys, reviewers.jsonl, signed sign-offs and separation of duties
  identity.py    the opaque account id recorded at session start
  mdview.py      Markdown to escaped HTML for the report preview
  hooks.py       Claude Code hook entrypoint
  wrapper.py     session(), record(), traced_chat()
  controls.py    C1-C6
  audit.py       sessions, audits, sign-off
  report.py      Markdown report and optional narrative
  export.py      CSV and JSONL
  llm.py         small OpenAI-compatible client for LM Studio
  service.py     operations shared by the CLI and the desktop app
  viewmodel.py   plain-English words for the desktop app
  appsettings.py app preferences and the anchors folder setting
app_web.py       desktop app (pywebview); falls back to app_gui.py
app_ui/          the app's HTML, CSS, JS; design tokens in tokens.css
app_gui.py       classic desktop app (Tkinter)
ledger_hook.py   fast launcher registered in ~/.claude/settings.json
controls.toml    control definitions
config.toml      defaults (personal overrides in config.local.toml)
examples/        synthetic data generator and sample report
docs/            claim-verifier integration guide, app screenshots
scripts/         shortcut installer, icon generator
assets/          app icon
tests/
```

## License

MIT. See [LICENSE](LICENSE).
