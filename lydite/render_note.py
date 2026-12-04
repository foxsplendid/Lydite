#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Lock-free confirmed-only Markdown progress view (`lyd render-note`, §9.1)."""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path

from lydite import invalidation, store


def _check_safe_out_path(out_path: Path) -> Path:
    resolved = out_path.expanduser()
    cur = resolved
    while True:
        if cur.exists() and store._is_reparse_or_symlink(cur) and not store._is_macos_system_symlink(cur):
            raise store.StoreError(f"refusing to write through symlink or junction: {cur}")
        parent = cur.parent
        if parent == cur:
            break
        cur = parent
    return resolved


def _atomic_write_utf8(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + ".", suffix=".tmp")
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except Exception:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def render_project_note(
    root: Path | str | None,
    project: str,
    *,
    out_path: Path | str | None = None,
    now: str | None = None,
) -> dict:
    """Render a read-only (`?mode=ro`) Markdown view of confirmed active entries for one project."""
    clean_proj = store._clean_project_id(project)
    if not clean_proj:
        raise store.StoreError("project identifier is required")

    data_root = Path(root or store.default_data_root())
    db = store.db_path(data_root)
    if not db.is_file():
        raise store.StoreError(f"entries.db is not initialized under {data_root}")

    con = store._connect_ro(db)
    try:
        with store._ro_snapshot(con):
            proj_row = con.execute(
                "SELECT project_id, title, repo_roots_json FROM projects WHERE project_id = ?",
                (clean_proj,),
            ).fetchone()
            total_for_proj = con.execute(
                "SELECT COUNT(*) FROM entries WHERE project = ?",
                (clean_proj,),
            ).fetchone()[0]
            if proj_row is None and total_for_proj == 0:
                raise store.StoreError(f"unknown project: {clean_proj!r}")

            eval_res = invalidation.evaluate_active_entries_ro(
                con,
                project=clean_proj,
                include_global_preferences=False,
                now=now,
            )
            db_draft = con.execute(
                "SELECT COUNT(*) FROM entries WHERE state = 'draft' AND project = ?",
                (clean_proj,),
            ).fetchone()[0]
            db_stale = con.execute(
                "SELECT COUNT(*) FROM entries WHERE state = 'stale' AND project = ?",
                (clean_proj,),
            ).fetchone()[0]
    finally:
        con.close()

    valid_ids = eval_res["valid_ids"]
    drifted = eval_res["drifted"]
    valid_entries = [
        e for e in eval_res["entries"] if e["id"] in valid_ids and e["project"] == clean_proj
    ]
    drifted_count = sum(
        1 for e in eval_res["entries"] if e["id"] in drifted and e["project"] == clean_proj
    )

    title = (proj_row["title"] if proj_row is not None else "") or clean_proj
    lines: list[str] = [f"# {title} (`{clean_proj}`)", ""]

    latest_states: dict[str, dict] = {}
    for ent in valid_entries:
        if ent["kind"] != "state":
            continue
        prev = latest_states.get(ent["name"])
        if prev is None or (ent["recorded_at"], ent["id"]) > (prev["recorded_at"], prev["id"]):
            latest_states[ent["name"]] = ent

    if latest_states:
        lines.append("## Active State")
        for sname in sorted(latest_states):
            st = latest_states[sname]
            lines.append(f"- **{sname}**: {st['text']} (`{st['id']}`, {st['origin']})")
        lines.append("")

    todos = [e for e in valid_entries if e["kind"] == "todo"]
    if todos:
        lines.append("## Active Todos")
        for e in todos:
            lines.append(f"- [ ] {e['text']} (`{e['id']}`)")
        lines.append("")

    decisions = [e for e in valid_entries if e["kind"] == "decision"]
    if decisions:
        lines.append("## Confirmed Decisions")
        for e in decisions:
            why = f" — {e['why']}" if e.get("why") else ""
            lines.append(f"- {e['text']}{why} (`{e['id']}`, {e['origin']})")
        lines.append("")

    facts = [e for e in valid_entries if e["kind"] == "fact"]
    if facts:
        lines.append("## Confirmed Facts")
        for e in facts:
            lines.append(f"- {e['text']} (`{e['id']}`, {e['origin']})")
        lines.append("")

    prefs = [e for e in valid_entries if e["kind"] == "preference"]
    if prefs:
        lines.append("## Preferences")
        for e in prefs:
            lines.append(f"- {e['text']} (`{e['id']}`, {e['origin']})")
        lines.append("")

    procs = [e for e in valid_entries if e["kind"] == "procedure"]
    if procs:
        lines.append("## Verified Procedures")
        for e in procs:
            payload = json.loads(e["payload_json"]) if e.get("payload_json") else {}
            trig = str(payload.get("trigger") or "").strip()
            ver = str(payload.get("verification") or "").strip()
            suffix = f" | trigger: {trig}" if trig else ""
            suffix += f" | verify: {ver}" if ver else ""
            lines.append(
                f"- {e['text']}{suffix} (`{e['id']}`, helped={e['helped_count']}/{e['used_count']})"
            )
        lines.append("")

    if len(lines) == 2:
        lines.extend(["_No active confirmed entries._", ""])

    stale_total = db_stale + drifted_count
    lines.append(
        f"<!-- lydite:render-note project={clean_proj} confirmed={len(valid_entries)} "
        f"draft={db_draft} stale={stale_total} -->"
    )
    markdown = "\n".join(lines) + "\n"

    written_path: str | None = None
    if out_path is not None:
        safe_out = _check_safe_out_path(Path(out_path))
        _atomic_write_utf8(safe_out, markdown)
        written_path = str(safe_out)

    return {
        "project": clean_proj,
        "title": title,
        "counts": {
            "confirmed": len(valid_entries),
            "draft": db_draft,
            "stale": stale_total,
        },
        "out_path": written_path,
        "bytes": len(markdown.encode("utf-8")),
        "markdown": markdown,
    }
