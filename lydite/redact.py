#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Deterministic secret/PII redaction for ingested conversation text.

Applied when writing transcripts or validating exports so secrets/PII never persist in the store
(coding-agent logs in particular can contain API keys, OAuth codes, tokens,
proxy configs, emails, IPs, and home paths). Conservative, high-confidence
patterns only. Operates on the parsed object's string VALUES (see redact_json),
not the serialized text, so JSON escape sequences (\\n, \\t) are never corrupted.

Caveat: pattern-based, so it can over-redact (e.g. academic emails, 4-octet
version-like numbers) or miss exotic secret formats. Tune _RULES as needed.
"""
import json
import re
from pathlib import Path

# (name, regex, replacement). Specific patterns first.
_RULES = [
    ("private-key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----", re.S), "[REDACTED:private-key]"),
    ("anthropic-key", re.compile(r"sk-ant-[A-Za-z0-9_\-]{20,}"), "[REDACTED:api-key]"),
    ("openai-key", re.compile(r"sk-[A-Za-z0-9_\-]{10,}"), "[REDACTED:api-key]"),
    ("google-key", re.compile(r"AIza[0-9A-Za-z_\-]{30,}"), "[REDACTED:api-key]"),
    ("aws-key", re.compile(r"AKIA[0-9A-Z]{16}"), "[REDACTED:aws-key]"),
    ("github-token", re.compile(r"gh[pousr]_[A-Za-z0-9]{20,}"), "[REDACTED:token]"),
    ("slack-token", re.compile(r"xox[baprs]-[A-Za-z0-9-]{10,}"), "[REDACTED:token]"),
    ("jwt", re.compile(r"eyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}"), "[REDACTED:jwt]"),
    ("bearer", re.compile(r"(?i)\b(bearer)\s+[A-Za-z0-9._\-]{10,}"), r"\1 [REDACTED:token]"),
    # key:value / key=value secrets (incl OAuth code, AWS secret, password). Keeps the
    # key name, redacts the value; tolerates spaces and quotes around the separator.
    ("secret-kv", re.compile(r"(?i)\b(aws_secret_access_key|secret_access_key|client_secret|access_token|refresh_token|api[_-]?key|secret|password|passwd|token|code_challenge|code)\b\s*[:=]\s*[\"']?([A-Za-z0-9._\-/+]{6,})"), r"\1=[REDACTED]"),
    ("url-cred", re.compile(r"://[^/:@\s]+:[^/@\s]+@"), "://[REDACTED:creds]@"),
    ("email", re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}"), "[REDACTED:email]"),
    # IPv4 but not version numbers: reject if bordered by a word char or dot (so
    # v1.2.3.4 / 1.2.3.4.5 are left alone).
    ("ipv4", re.compile(r"(?<![\w.])(?:(?:25[0-5]|2[0-4]\d|1?\d?\d)\.){3}(?:25[0-5]|2[0-4]\d|1?\d?\d)(?![\w.])"), "[REDACTED:ip]"),
    ("posixhome", re.compile(r"(/home/)[^/\\\"\s]+"), r"\1<user>"),
    ("winuser", re.compile(r"(Users(?:[\\/])+)[^\\/\"\s]+"), r"\1<user>"),
]


def redact(text):
    if not text:
        return text
    for _name, rx, repl in _RULES:
        text = rx.sub(repl, text)
    return text


def redact_json(obj):
    """Recursively redact string VALUES of a parsed JSON object, then the caller
    serializes. Operating on values (not the serialized text) avoids corrupting
    JSON escape sequences like \\n / \\t (a text-level pass could eat the escape
    letter and orphan the backslash)."""
    if isinstance(obj, str):
        return redact(obj)
    if isinstance(obj, list):
        return [redact_json(x) for x in obj]
    if isinstance(obj, dict):
        return {k: redact_json(v) for k, v in obj.items()}
    return obj
