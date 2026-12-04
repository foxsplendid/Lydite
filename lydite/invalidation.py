# -*- coding: utf-8 -*-
"""Tri-axis grounded invalidation engine: bi-temporal, pure-Python anchors, and dependency cascade (P2.1)."""

from __future__ import annotations

import json
import sqlite3
import unicodedata
from collections import deque
from pathlib import Path, PurePosixPath

from lydite import entry_schema as ES
from lydite import store

_SQLITE_IN_CHUNK = 450


def _chunks(items: list[str], size: int = _SQLITE_IN_CHUNK):
    for i in range(0, len(items), size):
        yield items[i : i + size]


def verify_anchor(anchor: dict, registered_roots: list[str]) -> tuple[str, str]:
    """Verify one `entry_anchors` record safely without following symlinks or spawning `git`."""
    try:
        clean_rel = ES.validate_rel_path(anchor.get("rel_path"))
    except ES.EntryValidationError:
        return "anchor_changed", "invalid_rel_path"

    kind = anchor.get("anchor_kind")
    if kind not in ES.ANCHOR_KINDS:
        return "anchor_changed", "invalid_anchor_kind"

    raw_repo = str(anchor.get("repo_root") or "").strip()
    if (
        not raw_repo
        or "\x00" in raw_repo
        or "\n" in raw_repo
        or "\r" in raw_repo
        or "\t" in raw_repo
        or any(unicodedata.category(c) in ("Cc", "Cf") for c in raw_repo)
        or store._is_unc_or_traversal_path(raw_repo)
    ):
        return "anchor_changed", "invalid_repo_root"

    cand_repo = Path(raw_repo)
    if not cand_repo.is_absolute():
        return "anchor_changed", "invalid_repo_root"

    matched = store._match_root_prefix(cand_repo, registered_roots)
    if matched is None:
        return "anchor_changed", "unregistered_repo_root"
    matched_base, rem_parts = matched

    if store._is_reparse_or_symlink(matched_base):
        return "anchor_changed", "symlink_or_escape"
    if not matched_base.exists():
        return "anchor_missing", "missing"
    if not matched_base.is_dir():
        return "anchor_changed", "unregistered_repo_root"

    sub_cur = matched_base
    for part in rem_parts:
        sub_cur = sub_cur / part
        if store._is_reparse_or_symlink(sub_cur):
            return "anchor_changed", "symlink_or_escape"
        if not sub_cur.exists():
            return "anchor_missing", "missing"

    if store._is_reparse_or_symlink(cand_repo):
        return "anchor_changed", "symlink_or_escape"
    if not cand_repo.exists():
        return "anchor_missing", "missing"

    try:
        repo_path = cand_repo.resolve(strict=True)
    except OSError:
        return "anchor_missing", "missing"

    if not repo_path.is_dir() or store._is_reparse_or_symlink(repo_path):
        return "anchor_changed", "symlink_or_escape"

    norm_resolved = store.normalize_path(repo_path)
    if not any(
        norm_resolved == store.normalize_path(r)
        or norm_resolved.startswith(store.normalize_path(r).rstrip("/") + "/")
        or (
            Path(r).exists()
            and (
                norm_resolved == store.normalize_path(Path(r).resolve(strict=False))
                or norm_resolved.startswith(
                    store.normalize_path(Path(r).resolve(strict=False)).rstrip("/") + "/"
                )
            )
        )
        for r in registered_roots
    ):
        return "anchor_changed", "symlink_or_escape"

    cur = cand_repo
    resolved_cur = repo_path
    for part in PurePosixPath(clean_rel).parts:
        cur = cur / part
        resolved_cur = resolved_cur / part
        if store._is_reparse_or_symlink(cur) or store._is_reparse_or_symlink(resolved_cur):
            return "anchor_changed", "symlink_or_escape"
        if not cur.exists():
            return "anchor_missing", "missing"

    try:
        target = cur.resolve(strict=True)
        target.relative_to(repo_path)
    except (OSError, ValueError):
        return "anchor_changed", "symlink_or_escape"

    if store._is_reparse_or_symlink(target):
        return "anchor_changed", "symlink_or_escape"

    if kind == "path_exists":
        return "ok", ""

    if not target.is_file():
        return "anchor_changed", "not_regular_file"

    try:
        actual_hash = store.compute_anchor_hash(target, "file_blob")
    except OSError:
        return "anchor_changed", "unreadable"
    if actual_hash is None:
        return "anchor_missing", "missing"
    if actual_hash != anchor.get("anchor_hash", ""):
        return "anchor_changed", "hash_mismatch"
    return "ok", ""


def cascade_dependents_tx(con: sqlite3.Connection, seed_ids: list[str]) -> list[str]:
    """Cycle-safe BFS inside an active transaction marking `confirmed` dependents `dependency_stale`."""
    queue: deque[str] = deque(dict.fromkeys(seed_ids))
    processed: set[str] = set()
    cascaded: list[str] = []

    while queue:
        pid = queue.popleft()
        if pid in processed:
            continue
        processed.add(pid)
        dependents = con.execute(
            "SELECT e.id, e.state FROM entry_links l JOIN entries e ON e.id = l.from_id "
            "WHERE l.to_id = ? AND l.rel_type = 'depends_on' ORDER BY e.id ASC",
            (pid,),
        ).fetchall()
        for row in dependents:
            cid = row["id"]
            if row["state"] == "confirmed":
                con.execute(
                    "UPDATE entries SET state = 'stale', stale_reason = 'dependency_stale' "
                    "WHERE id = ? AND state = 'confirmed'",
                    (cid,),
                )
                cascaded.append(cid)
                if cid not in processed:
                    queue.append(cid)
    return cascaded


def _first_anchor_drift(anchors: list[dict], project_roots: dict[str, list[str]], project: str) -> str | None:
    if not anchors:
        return None
    roots = project_roots.get(project, [])
    for anc in anchors:
        status, _ = verify_anchor(anc, roots)
        if status != "ok":
            return status
    return None


def _fetch_anchors_by_entry(con: sqlite3.Connection, entry_ids: list[str]) -> dict[str, list[dict]]:
    out: dict[str, list[dict]] = {}
    for batch in _chunks(entry_ids):
        ph = ", ".join("?" for _ in batch)
        for arow in con.execute(
            f"SELECT entry_id, repo_root, rel_path, anchor_kind, anchor_hash, commit_sha, verified_at "
            f"FROM entry_anchors WHERE entry_id IN ({ph}) ORDER BY repo_root ASC, rel_path ASC",
            batch,
        ).fetchall():
            out.setdefault(arow["entry_id"], []).append(dict(arow))
    return out


def evaluate_active_entries_ro(
    con: sqlite3.Connection,
    *,
    project: str | None = None,
    include_global_preferences: bool = False,
    now: str | None = None,
) -> dict:
    """Lock-free tri-axis check over active `confirmed` entries (caller holds `_ro_snapshot`)."""
    now_ts = ES.normalize_utc(now) if now else ES.now_utc()
    project_roots: dict[str, list[str]] = {
        r["project_id"]: json.loads(r["repo_roots_json"])
        for r in con.execute("SELECT project_id, repo_roots_json FROM projects").fetchall()
    }

    if project is not None:
        if include_global_preferences:
            rows = con.execute(
                "SELECT * FROM entries WHERE state = 'confirmed' "
                "AND (project = ? OR (kind = 'preference' AND project = '')) "
                "ORDER BY recorded_at DESC, id ASC",
                (project,),
            ).fetchall()
        else:
            rows = con.execute(
                "SELECT * FROM entries WHERE state = 'confirmed' AND project = ? "
                "ORDER BY recorded_at DESC, id ASC",
                (project,),
            ).fetchall()
    else:
        rows = con.execute(
            "SELECT * FROM entries WHERE state = 'confirmed' ORDER BY recorded_at DESC, id ASC"
        ).fetchall()

    entries = [dict(r) for r in rows]
    scoped_ids = [e["id"] for e in entries]
    scoped_by_id = {e["id"]: e for e in entries}

    anchors_by_entry = _fetch_anchors_by_entry(con, scoped_ids)
    for ent in entries:
        ent["anchors"] = anchors_by_entry.get(ent["id"], [])

    drifted: dict[str, str] = {}
    for ent in entries:
        eid = ent["id"]
        if ent["valid_until"] is not None and ent["valid_until"] < now_ts:
            drifted[eid] = "expired"
            continue
        adrift = _first_anchor_drift(ent["anchors"], project_roots, ent["project"])
        if adrift is not None:
            drifted[eid] = adrift

    # Axis 3: evaluate transitive depends_on cascade cleanly without leaking draft->rejected paths.
    edge_rows = con.execute(
        "SELECT from_id, to_id FROM entry_links WHERE rel_type = 'depends_on' ORDER BY from_id ASC, to_id ASC"
    ).fetchall()
    reverse_deps: dict[str, list[str]] = {}
    candidate_dep_targets: set[str] = set()
    for er in edge_rows:
        reverse_deps.setdefault(er["to_id"], []).append(er["from_id"])
        candidate_dep_targets.add(er["to_id"])

    seed_broken: set[str] = set(drifted.keys())
    dep_target_list = sorted(candidate_dep_targets)
    if dep_target_list:
        extra_confirmed: list[dict] = []
        seen_in_entries: set[str] = set()
        for batch in _chunks(dep_target_list):
            ph_dep = ", ".join("?" for _ in batch)
            for dr in con.execute(
                f"SELECT id, project, state, valid_until FROM entries WHERE id IN ({ph_dep})",
                batch,
            ).fetchall():
                did = dr["id"]
                seen_in_entries.add(did)
                if did in drifted:
                    continue
                if dr["state"] in ("stale", "superseded"):
                    seed_broken.add(did)
                elif dr["state"] == "confirmed" and did not in scoped_by_id:
                    extra_confirmed.append(dict(dr))

        missing_from_entries = [did for did in dep_target_list if did not in seen_in_entries]
        for batch in _chunks(missing_from_entries):
            ph_tomb = ", ".join("?" for _ in batch)
            for tr in con.execute(
                f"SELECT id FROM tombstones WHERE id IN ({ph_tomb}) AND final_state IN ('stale', 'superseded')",
                batch,
            ).fetchall():
                seed_broken.add(tr["id"])

        if extra_confirmed:
            extra_ids = [x["id"] for x in extra_confirmed]
            extra_anchors = _fetch_anchors_by_entry(con, extra_ids)
            for ext in extra_confirmed:
                xid = ext["id"]
                if ext["valid_until"] is not None and ext["valid_until"] < now_ts:
                    seed_broken.add(xid)
                elif _first_anchor_drift(extra_anchors.get(xid, []), project_roots, ext["project"]) is not None:
                    seed_broken.add(xid)

    bfs: deque[str] = deque(sorted(seed_broken))
    visited: set[str] = set()
    while bfs:
        parent_id = bfs.popleft()
        if parent_id in visited:
            continue
        visited.add(parent_id)
        for child_id in reverse_deps.get(parent_id, ()):
            if child_id in scoped_by_id:
                if child_id not in drifted:
                    drifted[child_id] = "dependency_stale"
                if child_id not in visited:
                    bfs.append(child_id)
            else:
                row = con.execute("SELECT state FROM entries WHERE id = ?", (child_id,)).fetchone()
                if row is not None and row["state"] == "confirmed" and child_id not in visited:
                    bfs.append(child_id)

    valid_ids = {e["id"] for e in entries if e["id"] not in drifted}
    return {
        "now": now_ts,
        "valid_ids": valid_ids,
        "drifted": drifted,
        "entries": entries,
    }


def _summarize_drifted(eval_res: dict, extra_rows: list[dict] | None = None) -> tuple[list[dict], dict[str, int]]:
    entries_by_id = {e["id"]: e for e in eval_res["entries"]}
    newly_stale: list[dict] = []
    counts_by_reason: dict[str, int] = {}
    seen_ids: set[str] = set()
    for eid, reason in eval_res["drifted"].items():
        ent = entries_by_id[eid]
        seen_ids.add(eid)
        newly_stale.append(
            {
                "id": eid,
                "stale_reason": reason,
                "kind": ent["kind"],
                "project": ent["project"],
                "text": ent["text"],
            }
        )
        counts_by_reason[reason] = counts_by_reason.get(reason, 0) + 1
    for ent in extra_rows or ():
        eid = ent["id"]
        if eid in seen_ids:
            continue
        seen_ids.add(eid)
        reason = ent["stale_reason"]
        newly_stale.append(
            {
                "id": eid,
                "stale_reason": reason,
                "kind": ent["kind"],
                "project": ent["project"],
                "text": ent["text"],
            }
        )
        counts_by_reason[reason] = counts_by_reason.get(reason, 0) + 1
    return newly_stale, counts_by_reason


def scan_and_mark_stale_tx(
    con: sqlite3.Connection,
    *,
    project: str | None = None,
    now_ts: str | None = None,
) -> dict:
    """Persist tri-axis `stale` marks inside an active writer transaction."""
    eff_now = ES.normalize_utc(now_ts) if now_ts else ES.now_utc()
    eval_res = evaluate_active_entries_ro(
        con,
        project=project,
        include_global_preferences=(project is None),
        now=eff_now,
    )
    drifted_ids = list(eval_res["drifted"].keys())
    for eid, reason in eval_res["drifted"].items():
        con.execute(
            "UPDATE entries SET state = 'stale', stale_reason = ? "
            "WHERE id = ? AND state = 'confirmed'",
            (reason, eid),
        )
    extra_cascaded = cascade_dependents_tx(con, drifted_ids) if drifted_ids else []
    extra_rows: list[dict] = []
    for batch in _chunks(extra_cascaded):
        ph = ", ".join("?" for _ in batch)
        for row in con.execute(
            f"SELECT id, stale_reason, kind, project, text FROM entries WHERE id IN ({ph})",
            batch,
        ).fetchall():
            extra_rows.append(dict(row))
    newly_stale, counts_by_reason = _summarize_drifted(eval_res, extra_rows=extra_rows)
    return {
        "dry_run": False,
        "db_exists": True,
        "now": eff_now,
        "checked": len(eval_res["entries"]),
        "newly_stale": newly_stale,
        "counts_by_reason": counts_by_reason,
    }


def scan_and_mark_stale(
    root: Path | str | None,
    *,
    project: str | None = None,
    now: str | None = None,
    run: bool = False,
) -> dict:
    """Scan active `confirmed` entries for tri-axis drift; persist `stale` only when `run=True`."""
    data_root = Path(root or store.default_data_root())
    db = store.db_path(data_root)
    now_ts = ES.normalize_utc(now) if now else ES.now_utc()

    if not db.is_file():
        return {
            "dry_run": not run,
            "db_exists": False,
            "now": now_ts,
            "checked": 0,
            "newly_stale": [],
            "counts_by_reason": {},
        }

    if not run:
        con = store._connect_ro(db)
        try:
            with store._ro_snapshot(con):
                eval_res = evaluate_active_entries_ro(
                    con,
                    project=project,
                    include_global_preferences=(project is None),
                    now=now_ts,
                )
        finally:
            con.close()
        newly_stale, counts_by_reason = _summarize_drifted(eval_res)
        return {
            "dry_run": True,
            "db_exists": True,
            "now": now_ts,
            "checked": len(eval_res["entries"]),
            "newly_stale": newly_stale,
            "counts_by_reason": counts_by_reason,
        }

    with store.write_lock(data_root):
        con = store._connect_rw(db)
        try:
            store._ensure_schema(con)
            con.execute("BEGIN IMMEDIATE")
            res = scan_and_mark_stale_tx(con, project=project, now_ts=now_ts)
            con.execute("COMMIT")
            return res
        except Exception:
            try:
                con.execute("ROLLBACK")
            except sqlite3.DatabaseError:
                pass
            raise
        finally:
            con.close()
