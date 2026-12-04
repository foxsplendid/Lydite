#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Queue paths and SessionEnd hook enqueue entrypoint (`python -m lydite.queue`)."""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

AGENT_SOURCES = frozenset({"claude-code", "codex", "antigravity", "cursor"})
DEFAULT_SOURCE = "claude-code"
EVENT_FIELDS = ("session_id", "transcript_path", "cwd", "hook_event_name", "reason", "source")

NO_ENQUEUE_ENV = "LYDITE_NO_ENQUEUE"
_FALSEY = {"", "0", "false", "no", "off"}


def _default_root() -> Path:
    from lydite import store

    return store.default_data_root()


def queue_dir(root: Path | str | None = None) -> Path:
    return (Path(root) if root is not None else _default_root()) / "queue"


def queue_file(root: Path | str | None = None) -> Path:
    """Append-only event log written by SessionEnd hooks and drained by `lyd maintain`."""
    return queue_dir(root) / "queue.jsonl"


def lock_file(root: Path | str | None = None) -> Path:
    """Serialized kernel write lock path."""
    return queue_dir(root) / "worker.lock"


def errors_log(root: Path | str | None = None) -> Path:
    """Best-effort error log for non-blocking hook executions."""
    return queue_dir(root) / "_enqueue-errors.log"


def _configure_utf8() -> None:
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        if stream is not None and hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass


def enqueue_suppressed() -> bool:
    return os.environ.get(NO_ENQUEUE_ENV, "").strip().lower() not in _FALSEY


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def read_event(
    stdin_text: str | None,
    *,
    default_source: str = DEFAULT_SOURCE,
    source_override: str | None = None,
) -> dict:
    """Parse SessionEnd hook STDIN JSON payload into a normalized event record."""
    raw = (stdin_text or "").strip()
    obj: dict = {}
    if raw:
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                obj = parsed
        except Exception:
            pass
    event = {k: obj.get(k) for k in EVENT_FIELDS}
    fallback = (
        default_source.strip()
        if isinstance(default_source, str) and default_source.strip()
        else DEFAULT_SOURCE
    )
    if isinstance(source_override, str) and source_override.strip():
        event["source"] = source_override.strip()
    else:
        raw_source = event.get("source")
        clean_source = raw_source.strip() if isinstance(raw_source, str) else ""
        event["source"] = clean_source if clean_source in AGENT_SOURCES else fallback
    event["enqueued_at"] = _now_iso()
    event["stdin_received"] = bool(raw)
    return event


def _resolve_project(cwd: str | None, root: Path) -> str | None:
    if not cwd:
        return None
    try:
        from lydite import store

        if store.db_path(root).is_file():
            return store.resolve_project(root, cwd)
    except Exception:
        return None
    return None


def enqueue(event: dict, root: Path | str | None = None, *, respect_suppression: bool = True) -> dict:
    """Resolve `project_id` if registered and append one JSONL event line."""
    if respect_suppression and enqueue_suppressed():
        sys.stderr.write(f"[lydite] enqueue skipped: {NO_ENQUEUE_ENV} set\n")
        return dict(event)
    eff_root = Path(root) if root is not None else _default_root()
    record = dict(event)
    record["source"] = record.get("source") or DEFAULT_SOURCE
    record["project_id"] = _resolve_project(record.get("cwd"), eff_root)
    qf = queue_file(eff_root)
    qf.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(record, ensure_ascii=False) + "\n"
    with open(qf, "a", encoding="utf-8") as fh:
        fh.write(line)
        fh.flush()
    return record


def main(argv: list[str] | None = None) -> int:
    """Hook entrypoint — never exits non-zero so host agent shutdown is never blocked."""
    _configure_utf8()
    args_list = list(sys.argv[1:] if argv is None else argv)
    parser = argparse.ArgumentParser(
        prog="lydite.queue",
        description="Append a SessionEnd event to $LYDITE_HOME/queue/queue.jsonl.",
    )
    parser.add_argument(
        "--source",
        default=None,
        help="Explicit agent source label (for example 'claude-code' or 'codex')",
    )
    parser.add_argument("--root", default=None, help="Override $LYDITE_HOME data root")
    try:
        ns = parser.parse_args(args_list)
        raw = "" if sys.stdin.isatty() else sys.stdin.read()
        ev = read_event(raw, source_override=ns.source)
        enqueue(ev, root=ns.root)
    except SystemExit as exc:
        if exc.code == 0:
            return 0
        return 0
    except Exception as exc:
        try:
            ef = errors_log()
            ef.parent.mkdir(parents=True, exist_ok=True)
            with open(ef, "a", encoding="utf-8") as fh:
                fh.write(f"{_now_iso()}\t{type(exc).__name__}: {exc}\n")
        except Exception:
            pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
