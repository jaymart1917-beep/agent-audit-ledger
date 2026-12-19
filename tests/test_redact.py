"""Redaction tests.

Every fake secret is assembled at runtime from pieces, so this file never holds
a string that looks like a real token (and never trips GitHub push protection).
"""

from __future__ import annotations

import json

import pytest

from agent_ledger.canonical import sha256_hex
from agent_ledger.payload import prepare
from agent_ledger.redact import find_secrets, find_secrets_obj, redact_obj, redact_text

A = "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8S9t0"  # 40 mixed chars, not a real secret

SAMPLES = {
    "anthropic_key": "key is " + "sk-" + "ant-" + "api03-" + A + " ok",
    "openai_key": "OPENAI " + "sk-" + "proj-" + A,
    "github_token": "remote https://" + "gh" + "p_" + A[:36] + "@github.com/x/y",
    "github_pat": "tok " + "github_" + "pat_" + A[:30],
    "aws_access_key": "id " + "AK" + "IA" + "ABCDEFGHIJKLMNOP" + " end",
    "slack_token": "slack " + "xo" + "xb-" + "123456789012-" + A[:20],
    "google_api_key": "maps " + "AI" + "za" + A[:35],
    "jwt": "auth " + "ey" + "J" + "hbGciOiJIUzI1NiJ9" + "." + "ey" + "J" + "zdWIiOiIxMjM0NSJ9" + "." + A[:20],
    "bearer": "Authorization: " + "Bearer " + A,
    "private_key": "-----BEGIN " + "RSA PRIVATE KEY-----\nMIIEow" + A + "\n-----END " + "RSA PRIVATE KEY-----",
    "url_credentials": "postgres://admin:" + "S3cretPa55" + "@db.example.internal/app",
    "password_kv": 'password = "' + "hunter2isMyPass" + '"',
    "token_kv": "API_TOKEN=" + "abcd" + "efgh1234",
    "yaml_secret": "client_secret: " + "zz9" + "plural-z-alpha",
    "json_in_text": '{"api_key": "' + "k3y" + "-value-xyz" + '"}',
    "email": "contact " + "jane.doe" + "@" + "example.com" + " today",
    "ntfy_url": "requests.post('https://" + "ntfy.sh/" + "my-secret-topic42', data=msg)",
    "ntfy_bare": "curl -d hi " + "ntfy.sh/" + "my-secret-topic42",
    "ntfy_selfhosted": "http://" + "ntfy.example.org:8080/" + "my-secret-topic42/json",
    "ntfy_topic_var": 'NTFY_TOPIC = "' + "my-secret-topic42" + '"',
    "ntfy_reply_var": "NTFY_REPLY_TOPIC='" + "my-secret-topic42" + "'",
}


@pytest.mark.parametrize("name", sorted(SAMPLES))
def test_each_pattern_is_redacted(name):
    raw = SAMPLES[name]
    assert find_secrets(raw), f"{name}: sample not detected"
    out, kinds = redact_text(raw)
    assert kinds, name
    assert "[REDACTED:" in out
    assert find_secrets(out) == [], f"{name}: survived redaction: {out!r}"


def test_secret_value_never_survives():
    for raw in SAMPLES.values():
        out, _ = redact_text(raw)
        for secret_piece in (A[:20], "hunter2isMyPass", "S3cretPa55", "efgh1234", "plural-z-alpha",
                             "-value-xyz", "jane.doe", "my-secret-topic42"):
            assert secret_piece not in out


def test_dict_keys_redact_whole_value():
    obj = {"password": "x" + "yz12", "nested": {"github_token": "abc"}, "user": "jay", "n": 3}
    kinds: list[str] = []
    out = redact_obj(obj, kinds=kinds)
    assert out["password"] == "[REDACTED:secret]"
    assert out["nested"]["github_token"] == "[REDACTED:secret]"
    assert out["user"] == "jay" and out["n"] == 3
    assert find_secrets_obj(out) == []
    assert find_secrets_obj(obj)            # the unredacted original is flagged


@pytest.mark.parametrize("text", [
    "max_tokens=1200 and prompt_tokens: 345",
    "git@github.com:someone/repo.git",
    "the task-runner skipped sk tests",
    "PS> $credential.helper = manager",
    "Bearer of bad news",
    "token: [REDACTED:secret]",
    "pip install pkg@1.2.3",
    "decorated with @property",
    'url = f"https://ntfy.sh/{NTFY_TOPIC}"',
    "notifications go through ntfy.sh",
    "see https://notntfy.sh/topic and myntfy.example.com/x",
])
def test_no_false_positives(text):
    assert find_secrets(text) == [], text
    assert redact_text(text)[0] == text


def test_ntfy_keeps_host_and_path_shape():
    out, kinds = redact_text(SAMPLES["ntfy_selfhosted"])
    assert out == "http://ntfy.example.org:8080/[REDACTED:ntfy_topic]/json"
    assert kinds == ["ntfy_topic"]
    assert redact_obj({"ntfy_topic": "abc"}) == {"ntfy_topic": "[REDACTED:secret]"}


def test_emails_can_be_kept():
    raw = SAMPLES["email"]
    assert redact_text(raw, redact_emails=False)[0] == raw


def test_prepare_redacts_then_truncates_and_hashes_redacted_text():
    secret = "sk-" + "ant-" + A
    long = ("x" * 3000) + " " + secret + " " + ("y" * 3000)
    out = prepare({"output": long, "short": "fine"}, max_chars=4000, preview_chars=100)
    t = out["output"]
    assert t["truncated"] is True and t["preview"] == "x" * 100
    redacted_full, _ = redact_text(long)
    assert redacted_full != long
    assert t["length"] == len(redacted_full)
    assert t["sha256"] == sha256_hex(redacted_full)
    assert secret not in json.dumps(out)
    assert out["_redactions"] == {"anthropic_key": 1}
    assert out["short"] == "fine"


def test_prepare_wraps_non_dict_and_normalizes():
    assert prepare("hello") == {"value": "hello"}
    out = prepare({"t": (1, 2), "b": b"bytes", 3: float("nan"), "s": "bad\ud800surrogate"})
    assert out["t"] == [1, 2] and out["b"] == "bytes" and out["3"] == "nan"
    out["s"].encode("utf-8")  # no lone surrogate left


def test_ledger_stores_redacted_payload(ledger):
    secret = "sk-" + "proj-" + A
    e = ledger.append("s", "agent", "tool_call", "claude",
                      {"command": f"set OPENAI_API_KEY={secret}", "env": {"API_KEY": "plain"}})
    assert secret not in e.payload_json and "plain" not in e.payload_json
    assert find_secrets_obj(json.loads(e.payload_json)) == []
