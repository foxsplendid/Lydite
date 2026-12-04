# -*- coding: utf-8 -*-
"""Session transcript parsers for local coding agents and Lydite Capture web archives."""

from __future__ import annotations

import json
import re
import zipfile
from datetime import datetime, timezone
from pathlib import Path


def to_iso(ts: object) -> str:
    if ts is None or ts == "":
        return ""
    if isinstance(ts, (int, float)):
        try:
            sec = float(ts) / 1000.0 if float(ts) > 1e12 else float(ts)
            return datetime.fromtimestamp(sec, tz=timezone.utc).isoformat()
        except Exception:
            return ""
    return str(ts).strip()


def title_of(messages: list[tuple[str, str, str]]) -> str:
    for _ts, sender, text in messages:
        if sender == "human" and text.strip():
            ln = text.strip().splitlines()[0].strip()
            return (ln[:60] + ("..." if len(ln) > 60 else "")) or "(untitled)"
    return "(untitled)"


def _claude_content_text(content: object) -> str:
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts = [
            str(b.get("text") or "")
            for b in content
            if isinstance(b, dict) and b.get("type") == "text"
        ]
        return "\n".join(p for p in parts if p).strip()
    return ""


def parse_claude_code(path: Path | str) -> dict | None:
    """Parse a Claude Code local JSONL transcript."""
    p = Path(path)
    msgs: list[tuple[str, str, str]] = []
    title: str | None = None
    cwd: str | None = None
    with open(p, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except Exception:
                continue
            if not isinstance(obj, dict):
                continue
            typ = obj.get("type")
            if typ == "custom-title":
                title = obj.get("customTitle") or title
            elif typ == "ai-title" and not title:
                title = obj.get("aiTitle")
            elif typ in ("user", "assistant"):
                cwd = cwd or obj.get("cwd")
                text = _claude_content_text((obj.get("message") or {}).get("content"))
                if text:
                    msgs.append(
                        (
                            to_iso(obj.get("timestamp")),
                            "human" if typ == "user" else "assistant",
                            text,
                        )
                    )
    if not msgs:
        return None
    return {
        "session_id": p.stem,
        "name": title or title_of(msgs),
        "project": cwd,
        "messages": msgs,
    }


def _codex_message_text(content: object) -> str:
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, dict):
        return _codex_message_text([content])
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                if item.get("type") in ("output_text", "input_text", "text"):
                    parts.append(str(item.get("text") or ""))
                elif isinstance(item.get("text"), str):
                    parts.append(item["text"])
        return "\n".join(p for p in parts if p).strip()
    return ""


def parse_codex(path: Path | str) -> dict | None:
    """Parse a Codex rollout JSONL session transcript."""
    p = Path(path)
    msgs: list[tuple[str, str, str]] = []
    sid = p.stem
    cwd: str | None = None
    with open(p, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            try:
                obj = json.loads(line)
            except Exception:
                continue
            if not isinstance(obj, dict):
                continue
            typ = obj.get("type")
            pl = obj.get("payload") if isinstance(obj.get("payload"), dict) else {}
            ts = to_iso(obj.get("timestamp"))
            if typ == "session_meta":
                sid = str(pl.get("session_id") or pl.get("id") or sid)
                cwd = pl.get("cwd") or cwd
            elif typ == "turn_context":
                cwd = pl.get("cwd") or cwd
            elif typ == "event_msg":
                pt = pl.get("type")
                if pt == "user_message":
                    text = str(pl.get("message") or "").strip()
                    if text:
                        msgs.append((ts, "human", text))
                elif pt == "agent_message":
                    text = str(pl.get("message") or "").strip()
                    if text:
                        msgs.append((ts, "assistant", text))
            elif typ == "response_item" and pl.get("type") == "message":
                if pl.get("role") == "assistant":
                    text = _codex_message_text(pl.get("content"))
                    if text:
                        msgs.append((ts, "assistant", text))
    if not msgs:
        return None
    return {
        "session_id": sid,
        "name": title_of(msgs),
        "project": cwd,
        "messages": msgs,
    }


def parse_antigravity(path: Path | str) -> dict | None:
    """Parse an Antigravity `transcript.jsonl` session file."""
    p = Path(path)
    sid = p.parents[2].name if len(p.parents) >= 3 else p.stem
    msgs: list[tuple[str, str, str]] = []
    with open(p, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            try:
                obj = json.loads(line)
            except Exception:
                continue
            if not isinstance(obj, dict):
                continue
            typ = obj.get("type")
            if typ not in ("USER_INPUT", "PLANNER_RESPONSE"):
                continue
            content = obj.get("content")
            if isinstance(content, str):
                text = content.strip()
            elif isinstance(content, dict):
                text = str(content.get("text") or "").strip()
            else:
                text = ""
            text = re.sub(r"</?USER_REQUEST>", "", text).strip()
            if text:
                msgs.append(
                    (
                        to_iso(obj.get("created_at")),
                        "human" if typ == "USER_INPUT" else "assistant",
                        text,
                    )
                )
    if not msgs:
        return None
    return {
        "session_id": sid,
        "name": title_of(msgs),
        "project": None,
        "messages": msgs,
    }


def _extract_chatgpt_mapping_messages(mapping: dict) -> list[tuple[str, str, str]]:
    sortable: list[tuple[float, int, str, str, str]] = []
    for idx, node in enumerate(mapping.values()):
        if not isinstance(node, dict):
            continue
        msg = node.get("message")
        if not isinstance(msg, dict):
            continue
        author = msg.get("author")
        role = author.get("role") if isinstance(author, dict) else None
        if role not in ("user", "assistant"):
            continue
        content = msg.get("content")
        parts: list = []
        if isinstance(content, dict):
            raw_parts = content.get("parts")
            if isinstance(raw_parts, list):
                parts = raw_parts
            elif isinstance(content.get("text"), str):
                parts = [content["text"]]
        elif isinstance(content, str):
            parts = [content]
        text_chunks: list[str] = []
        for part in parts:
            if isinstance(part, str) and part.strip():
                text_chunks.append(part.strip())
            elif isinstance(part, dict) and isinstance(part.get("text"), str) and part["text"].strip():
                text_chunks.append(part["text"].strip())
        text = "\n".join(text_chunks).strip()
        if not text:
            continue
        if role == "user" and text.startswith("Original custom instructions"):
            continue
        ct_raw = msg.get("create_time")
        try:
            ct_num = float(ct_raw) if ct_raw is not None else 0.0
        except (TypeError, ValueError):
            ct_num = 0.0
        sender = "human" if role == "user" else "assistant"
        sortable.append((ct_num, idx, to_iso(ct_raw), sender, text))
    sortable.sort(key=lambda item: (item[0] == 0.0, item[0], item[1]))
    return [(ts, sender, text) for _, _, ts, sender, text in sortable]


def _extract_claude_web_messages(chat_messages: list) -> list[tuple[str, str, str]]:
    msgs: list[tuple[str, str, str]] = []
    for item in chat_messages:
        if not isinstance(item, dict):
            continue
        sender_raw = str(item.get("sender") or item.get("role") or "").strip().lower()
        if sender_raw in ("human", "user"):
            sender = "human"
        elif sender_raw == "assistant":
            sender = "assistant"
        else:
            continue
        text = ""
        if isinstance(item.get("text"), str) and item["text"].strip():
            text = item["text"].strip()
        elif isinstance(item.get("content"), list):
            text = _claude_content_text(item["content"])
        elif isinstance(item.get("content"), str):
            text = item["content"].strip()
        if not text:
            continue
        ts = to_iso(item.get("created_at") or item.get("updated_at") or item.get("timestamp"))
        msgs.append((ts, sender, text))
    return msgs


def parse_web_payload(
    payload: object,
    *,
    provider: str | None = None,
    fallback_id: str = "chat",
) -> list[dict]:
    """Parse ChatGPT or Claude web JSON (single object or conversation list) into session dicts."""
    if isinstance(payload, list):
        out: list[dict] = []
        for idx, item in enumerate(payload, start=1):
            out.extend(
                parse_web_payload(
                    item,
                    provider=provider,
                    fallback_id=f"{fallback_id}-{idx}",
                )
            )
        return out

    if not isinstance(payload, dict):
        return []

    for list_key in ("conversations", "chat_conversations", "items"):
        if isinstance(payload.get(list_key), list) and "mapping" not in payload and "chat_messages" not in payload:
            return parse_web_payload(payload[list_key], provider=provider, fallback_id=fallback_id)

    msgs: list[tuple[str, str, str]] = []
    detected_provider = (provider or "").strip().lower()
    if isinstance(payload.get("mapping"), dict):
        msgs = _extract_chatgpt_mapping_messages(payload["mapping"])
        detected_provider = detected_provider or "chatgpt"
    elif isinstance(payload.get("chat_messages"), list):
        msgs = _extract_claude_web_messages(payload["chat_messages"])
        detected_provider = detected_provider or "claude-web"
    elif isinstance(payload.get("messages"), list):
        msgs = _extract_claude_web_messages(payload["messages"])
        detected_provider = detected_provider or "web-chat"

    if not msgs:
        return []

    sid = str(
        payload.get("conversation_id")
        or payload.get("uuid")
        or payload.get("id")
        or fallback_id
    ).strip() or fallback_id
    raw_title = str(payload.get("title") or payload.get("name") or "").strip()
    session_at = (
        to_iso(payload.get("update_time"))
        or to_iso(payload.get("updated_at"))
        or to_iso(payload.get("create_time"))
        or to_iso(payload.get("created_at"))
    )
    return [
        {
            "agent": detected_provider or "web-chat",
            "session_id": sid,
            "name": raw_title or title_of(msgs),
            "session_at": session_at,
            "messages": msgs,
        }
    ]


def _infer_provider_from_filename(name: str) -> str | None:
    low = name.lower()
    if "chatgpt" in low:
        return "chatgpt"
    if "claude" in low:
        return "claude-web"
    return None


def load_chat_archive(path: Path | str, *, provider: str | None = None) -> list[dict]:
    """Read a Lydite Capture `.zip` or ChatGPT/Claude `.json` export into normalized session dicts."""
    p = Path(path)
    if not p.is_file():
        raise FileNotFoundError(f"chat archive not found: {p}")

    eff_provider = provider or _infer_provider_from_filename(p.name)
    if p.suffix.lower() == ".zip":
        sessions: list[dict] = []
        with zipfile.ZipFile(p, "r") as zf:
            names = sorted(n for n in zf.namelist() if not n.endswith("/"))
            if "_export_meta.json" in names and not eff_provider:
                try:
                    meta = json.loads(zf.read("_export_meta.json").decode("utf-8", errors="replace"))
                    if isinstance(meta, dict) and isinstance(meta.get("source"), str):
                        src = meta["source"].strip().lower()
                        eff_provider = "claude-web" if src == "claude" else src
                except Exception:
                    pass
            for member in names:
                base = Path(member).name
                if not base.lower().endswith(".json") or base.startswith("_"):
                    continue
                raw_bytes = zf.read(member)
                obj = json.loads(raw_bytes.decode("utf-8", errors="replace"))
                member_provider = eff_provider or _infer_provider_from_filename(base)
                sessions.extend(
                    parse_web_payload(
                        obj,
                        provider=member_provider,
                        fallback_id=Path(base).stem,
                    )
                )
        return sessions

    if p.suffix.lower() == ".jsonl":
        parsed = parse_claude_code(p) or parse_codex(p) or parse_antigravity(p)
        if not parsed:
            return []
        return [
            {
                "agent": eff_provider or "local-agent",
                "session_id": parsed["session_id"],
                "name": parsed["name"],
                "session_at": "",
                "project": parsed.get("project"),
                "messages": parsed["messages"],
            }
        ]

    obj = json.loads(p.read_text(encoding="utf-8", errors="replace"))
    return parse_web_payload(obj, provider=eff_provider, fallback_id=p.stem)
