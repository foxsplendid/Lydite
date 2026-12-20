#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Lock-free, confirmed-only Tier 1 session briefing (`python -m lydite.briefing` / `lyd brief`, P2.3)."""

from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import sys
from pathlib import Path

from lydite import entry_schema as ES
from lydite import invalidation, store
from lydite import queue

HARD_CHAR_CAP = 6000
FOOTER_LINE = "Tier 2 MCP: search, recall_procedures, get_entry, propose_entries, record_outcome."


def _build_footer(confirmed: int, draft: int, stale: int, queued: int) -> str:
    return (
        f"Status: confirmed={confirmed} draft={draft} stale={stale} queued={queued}\n"
        f"{FOOTER_LINE}"
    )


def _compute_prefix_hash(text: str, footer: str) -> str:
    tail = "\n\n" + footer + "\n"
    prefix = text[: -len(tail)] if text.endswith(tail) else text
    return hashlib.sha256(prefix.encode("utf-8")).hexdigest()[:12]


def _find_contested_ids_ro(con: sqlite3.Connection, candidate_ids: set[str]) -> set[str]:
    if not candidate_ids:
        return set()
    ids = sorted(candidate_ids)
    ph = ", ".join("?" for _ in ids)
    rows = con.execute(
        f"SELECT l.to_id AS target_id FROM entry_links l "
        f"JOIN entries c ON c.id = l.from_id "
        f"WHERE l.rel_type IN ('retracts', 'contradicts') AND l.to_id IN ({ph}) "
        f"AND c.state IN ('draft', 'confirmed') "
        f"AND NOT (c.state = 'draft' AND c.origin = 'external_doc') "
        f"UNION "
        f"SELECT l.from_id AS target_id FROM entry_links l "
        f"JOIN entries c ON c.id = l.to_id "
        f"WHERE l.rel_type = 'contradicts' AND l.from_id IN ({ph}) "
        f"AND c.state IN ('draft', 'confirmed') "
        f"AND NOT (c.state = 'draft' AND c.origin = 'external_doc')",
        [*ids, *ids],
    ).fetchall()
    return {r["target_id"] for r in rows}


def _configure_utf8() -> None:
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        if stream is not None and hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass


def _count_queued(data_root: Path) -> int:
    qfile = queue.queue_file(data_root)
    if not qfile.is_file():
        return 0
    try:
        return sum(1 for ln in qfile.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip())
    except OSError:
        return 0


def _render_briefing_text(
    header: str,
    state_lines: list[str],
    todo_lines: list[str],
    dec_lines: list[str],
    fp_lines: list[str],
    footer: str,
) -> str:
    blocks = [header]
    if state_lines or todo_lines:
        st_block: list[str] = []
        if state_lines:
            st_block.append("State:")
            st_block.extend(state_lines)
        if todo_lines:
            st_block.append("Todo:")
            st_block.extend(todo_lines)
        blocks.append("\n".join(st_block))
    if dec_lines:
        blocks.append("Decisions:\n" + "\n".join(dec_lines))
    if fp_lines:
        blocks.append("Facts & Preferences:\n" + "\n".join(fp_lines))
    blocks.append(footer)
    return "\n\n".join(blocks) + "\n"


def _enforce_budget(
    header: str,
    state_lines: list[str],
    todo_lines: list[str],
    dec_lines: list[str],
    fp_lines: list[str],
    footer: str,
    cap: int = HARD_CHAR_CAP,
) -> str:
    s_lines = list(state_lines)
    t_lines = list(todo_lines)
    d_lines = list(dec_lines)
    f_lines = list(fp_lines)

    text = _render_briefing_text(header, s_lines, t_lines, d_lines, f_lines, footer)
    while f_lines and len(text) > cap:
        f_lines.pop()
        text = _render_briefing_text(header, s_lines, t_lines, d_lines, f_lines, footer)
    while d_lines and len(text) > cap:
        d_lines.pop()
        text = _render_briefing_text(header, s_lines, t_lines, d_lines, f_lines, footer)
    while t_lines and len(text) > cap:
        t_lines.pop()
        text = _render_briefing_text(header, s_lines, t_lines, d_lines, f_lines, footer)

    if len(text) > cap and s_lines:
        # Preserve header, as many active state items as fit within budget, and footer.
        overhead = len(_render_briefing_text(header, [], [], [], [], footer)) + len("State:\n") + len(s_lines) * 8
        avail = max(64, cap - overhead)
        per_line = max(24, avail // len(s_lines))
        trimmed_states = [
            (sl[: max(8, per_line - 3)].rstrip() + "...") if len(sl) > per_line else sl
            for sl in s_lines
        ]
        text = _render_briefing_text(header, trimmed_states, t_lines, d_lines, f_lines, footer)
        if len(text) > cap:
            kept: list[str] = []
            for idx, sl in enumerate(trimmed_states):
                rem = len(trimmed_states) - (idx + 1)
                suffix = [f"- ... (+{rem} more active states)"] if rem > 0 else []
                cand_text = _render_briefing_text(header, [*kept, sl, *suffix], t_lines, d_lines, f_lines, footer)
                if len(cand_text) <= cap:
                    kept.append(sl)
                else:
                    if not kept:
                        # Single oversized state line: trim it directly to fit beside header & footer.
                        base_len = len(_render_briefing_text(header, [], [], [], [], footer)) + len("State:\n") + len(suffix[0] if suffix else "") + 8
                        take = max(16, cap - base_len)
                        kept.append(sl[:take].rstrip() + "...")
                    break
            rem = len(trimmed_states) - len(kept)
            final_states = [*kept, f"- ... (+{rem} more active states)"] if rem > 0 else kept
            text = _render_briefing_text(header, final_states, t_lines, d_lines, f_lines, footer)

    if len(text) > cap:
        fixed_tail = "\n\n" + footer + "\n"
        max_head = max(0, cap - len(fixed_tail))
        text = (header[:max_head]) + fixed_tail
    return text


def build_briefing(
    root: Path | str | None = None,
    *,
    cwd: Path | str | None = None,
    project: str | None = None,
    now: str | None = None,
) -> dict:
    """Build deterministic, lock-free Tier 1 briefing (`?mode=ro`, active `confirmed` only)."""
    data_root = Path(root or store.default_data_root())
    db = store.db_path(data_root)
    queued = _count_queued(data_root)
    eff_cwd = Path(cwd) if cwd is not None else Path.cwd()
    explicit_project = project.strip() if isinstance(project, str) and project.strip() else None

    if not db.is_file():
        counts = {"confirmed": 0, "draft": 0, "stale": 0, "queued": queued}
        label = explicit_project or "uninitialized"
        header = f"[Lydite] project={label} (store not initialized; run 'lyd init')"
        footer = _build_footer(0, 0, 0, queued)
        text = _enforce_budget(header, [], [], [], [], footer)
        return {
            "db_exists": False,
            "project": explicit_project,
            "resolved": bool(explicit_project),
            "counts": counts,
            "chars": len(text),
            "stable_prefix_hash": _compute_prefix_hash(text, footer),
            "text": text,
        }

    con = store._connect_ro(db)
    contested_ids: set[str] = set()
    try:
        try:
            with store._ro_snapshot(con):
                resolved_proj = (
                    explicit_project
                    if explicit_project is not None
                    else store.resolve_project(data_root, eff_cwd)
                )
                if resolved_proj is None:
                    eval_res = invalidation.evaluate_active_entries_ro(
                        con,
                        project="",
                        include_global_preferences=True,
                        now=now,
                    )
                    valid_prefs = [
                        e
                        for e in eval_res["entries"]
                        if e["id"] in eval_res["valid_ids"] and e["kind"] == "preference" and e["project"] == ""
                    ]
                    pref_contested = _find_contested_ids_ro(con, {e["id"] for e in valid_prefs})
                    drifted_prefs = sum(
                        1
                        for e in eval_res["entries"]
                        if e["id"] in eval_res["drifted"] and e["kind"] == "preference" and e["project"] == ""
                    )
                    db_stale_global = con.execute(
                        "SELECT COUNT(*) FROM entries WHERE state = 'stale' AND kind = 'preference' AND project = ''"
                    ).fetchone()[0]
                    stale_total = db_stale_global + drifted_prefs
                    fp_lines = [
                        f"- [global pref] {e['text']}" + (" [contested]" if e["id"] in pref_contested else "")
                        for e in valid_prefs
                    ]
                    header = "[Lydite] project=unknown (unregistered cwd; run 'lyd init')"
                    footer = _build_footer(len(valid_prefs), 0, stale_total, queued)
                    text = _enforce_budget(header, [], [], [], fp_lines, footer)
                    return {
                        "db_exists": True,
                        "project": None,
                        "resolved": False,
                        "counts": {
                            "confirmed": len(valid_prefs),
                            "draft": 0,
                            "stale": stale_total,
                            "queued": queued,
                        },
                        "chars": len(text),
                        "stable_prefix_hash": _compute_prefix_hash(text, footer),
                        "text": text,
                    }

                eval_res = invalidation.evaluate_active_entries_ro(
                    con,
                    project=resolved_proj,
                    include_global_preferences=True,
                    now=now,
                )
                contested_ids = _find_contested_ids_ro(con, set(eval_res["valid_ids"]))
                has_task = store._has_table_ro(con, "fold_checkpoints") and con.execute(
                    "SELECT 1 FROM fold_checkpoints WHERE project=? AND status='ACTIVE' LIMIT 1",
                    (resolved_proj,),
                ).fetchone() is not None
                db_draft = con.execute(
                    "SELECT COUNT(*) FROM entries WHERE state = 'draft' AND project = ?",
                    (resolved_proj,),
                ).fetchone()[0]
                db_stale = con.execute(
                    "SELECT COUNT(*) FROM entries WHERE state = 'stale' AND project = ?",
                    (resolved_proj,),
                ).fetchone()[0]
        except sqlite3.DatabaseError:
            label = explicit_project or "unreadable"
            header = f"[Lydite] project={label} (store unreadable; run 'lyd status')"
            footer = _build_footer(0, 0, 0, queued)
            text = _enforce_budget(header, [], [], [], [], footer)
            return {
                "db_exists": True,
                "db_error": True,
                "project": explicit_project,
                "resolved": False,
                "counts": {"confirmed": 0, "draft": 0, "stale": 0, "queued": queued},
                "chars": len(text),
                "stable_prefix_hash": _compute_prefix_hash(text, footer),
                "text": text,
            }
    finally:
        con.close()

    valid_ids = eval_res["valid_ids"]
    drifted = eval_res["drifted"]
    valid_entries = [e for e in eval_res["entries"] if e["id"] in valid_ids]

    def _suffix(ent: dict) -> str:
        parts: list[str] = []
        ev = (ent.get("event_time") or "").strip()
        if ev:
            parts.append(f"[event: {ev[:10]}]")
        if ent["id"] in contested_ids:
            parts.append("[contested]")
        return (" " + " ".join(parts)) if parts else ""

    latest_states: dict[str, dict] = {}
    for ent in valid_entries:
        if ent["kind"] != "state":
            continue
        prev = latest_states.get(ent["name"])
        if prev is None or (ent["recorded_at"], ent["id"]) > (prev["recorded_at"], prev["id"]):
            latest_states[ent["name"]] = ent
    state_lines = [
        f"- {name}: {latest_states[name]['text']}{_suffix(latest_states[name])}"
        for name in sorted(latest_states)
    ]

    todo_lines = [
        f"- {e['text']}{_suffix(e)}"
        for e in valid_entries
        if e["kind"] == "todo"
    ]
    dec_lines = [
        (f"- {e['text']} — {e['why']}" if e.get("why") else f"- {e['text']}") + _suffix(e)
        for e in valid_entries
        if e["kind"] == "decision"
    ]
    fp_lines: list[str] = []
    for e in valid_entries:
        if e["kind"] == "fact":
            fp_lines.append(f"- [fact] {e['text']}{_suffix(e)}")
        elif e["kind"] == "preference":
            tag = "global pref" if not e["project"] else "pref"
            fp_lines.append(f"- [{tag}] {e['text']}{_suffix(e)}")

    confirmed_proj_count = sum(1 for e in valid_entries if e["project"] == resolved_proj)
    drifted_proj_count = sum(
        1 for e in eval_res["entries"] if e["id"] in drifted and e["project"] == resolved_proj
    )
    stale_total = db_stale + drifted_proj_count
    counts = {
        "confirmed": confirmed_proj_count,
        "draft": db_draft,
        "stale": stale_total,
        "queued": queued,
    }
    header = f"[Lydite] project={resolved_proj}"
    footer = _build_footer(confirmed_proj_count, db_draft, stale_total, queued)
    if has_task:
        footer += '\nFor an open task call resume_task with this project and view="approved". Never fill gaps from project history.'
    text = _enforce_budget(header, state_lines, todo_lines, dec_lines, fp_lines, footer)
    return {
        "db_exists": True,
        "project": resolved_proj,
        "resolved": True,
        "counts": counts,
        "chars": len(text),
        "stable_prefix_hash": _compute_prefix_hash(text, footer),
        "text": text,
    }


def _read_hook_cwd_from_stdin() -> str | None:
    if sys.stdin is None or sys.stdin.isatty():
        return None
    try:
        raw = sys.stdin.read()
    except Exception:
        return None
    raw = (raw or "").strip()
    if not raw:
        return None
    try:
        obj = json.loads(raw)
    except Exception:
        return None
    if isinstance(obj, dict) and isinstance(obj.get("cwd"), str) and obj["cwd"].strip():
        return obj["cwd"].strip()
    return None


def main(argv: list[str] | None = None) -> int:
    _configure_utf8()
    parser = argparse.ArgumentParser(
        prog="lydite.briefing",
        description="Emit lock-free confirmed-only Tier 1 session briefing",
    )
    parser.add_argument("--root", default=None, help="Override $LYDITE_HOME data root")
    parser.add_argument("--project", default=None, help="Explicit project identifier")
    parser.add_argument("--cwd", default=None, help="Working directory used to resolve project")
    parser.add_argument("--json", action="store_true", help="Emit JSON output")
    args = parser.parse_args(argv)

    data_root = Path(args.root or store.default_data_root())
    try:
        cwd = args.cwd if args.cwd is not None else _read_hook_cwd_from_stdin()
        res = build_briefing(data_root, cwd=cwd, project=args.project)
        if args.json:
            sys.stdout.write(json.dumps(res, ensure_ascii=False, indent=2) + "\n")
        else:
            sys.stdout.write(res["text"])
    except Exception as exc:
        if data_root.exists():
            try:
                elog = queue.errors_log(data_root)
                elog.parent.mkdir(parents=True, exist_ok=True)
                with elog.open("a", encoding="utf-8") as fh:
                    fh.write(f"{ES.now_utc()} briefing error: {exc!r}\n")
            except OSError:
                pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
