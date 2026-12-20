# -*- coding: utf-8 -*-
"""Tri-axis grounded invalidation & 4-valued structural reconsolidation engine (P2.1 + M1)."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import unicodedata
from collections import deque
from pathlib import Path, PurePosixPath

from lydite import anchors as ANC
from lydite import entry_schema as ES
from lydite import store

_SQLITE_IN_CHUNK = 450


def _chunks(items: list[str], size: int = _SQLITE_IN_CHUNK):
    for i in range(0, len(items), size):
        yield items[i : i + size]


def _resolve_safe_anchor_target(
    anchor: dict,
    registered_roots: list[str],
) -> tuple[str, str, Path | None]:
    """Validate repo membership, symlink/reparse boundaries, and traversal safety before touching bytes."""
    try:
        clean_rel = ES.validate_rel_path(anchor.get("rel_path"))
    except ES.EntryValidationError:
        return "anchor_changed", "invalid_rel_path", None

    kind = anchor.get("anchor_kind")
    if kind not in ES.ANCHOR_KINDS:
        return "anchor_changed", "invalid_anchor_kind", None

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
        return "anchor_changed", "invalid_repo_root", None

    cand_repo = Path(raw_repo)
    if not cand_repo.is_absolute():
        return "anchor_changed", "invalid_repo_root", None

    matched = store._match_root_prefix(cand_repo, registered_roots)
    if matched is None:
        return "anchor_changed", "unregistered_repo_root", None
    matched_base, rem_parts = matched

    if store._is_reparse_or_symlink(matched_base):
        return "anchor_changed", "symlink_or_escape", None
    if not matched_base.exists():
        return "anchor_missing", "missing", None
    if not matched_base.is_dir():
        return "anchor_changed", "unregistered_repo_root", None

    sub_cur = matched_base
    for part in rem_parts:
        sub_cur = sub_cur / part
        if store._is_reparse_or_symlink(sub_cur):
            return "anchor_changed", "symlink_or_escape", None
        if not sub_cur.exists():
            return "anchor_missing", "missing", None

    if store._is_reparse_or_symlink(cand_repo):
        return "anchor_changed", "symlink_or_escape", None
    if not cand_repo.exists():
        return "anchor_missing", "missing", None

    try:
        repo_path = cand_repo.resolve(strict=True)
    except OSError:
        return "anchor_missing", "missing", None

    if not repo_path.is_dir() or store._is_reparse_or_symlink(repo_path):
        return "anchor_changed", "symlink_or_escape", None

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
        return "anchor_changed", "symlink_or_escape", None

    cur = cand_repo
    resolved_cur = repo_path
    for part in PurePosixPath(clean_rel).parts:
        cur = cur / part
        resolved_cur = resolved_cur / part
        if store._is_reparse_or_symlink(cur) or store._is_reparse_or_symlink(resolved_cur):
            return "anchor_changed", "symlink_or_escape", None
        if not cur.exists():
            return "anchor_missing", "missing", None

    try:
        target = cur.resolve(strict=True)
        target.relative_to(repo_path)
    except (OSError, ValueError):
        return "anchor_changed", "symlink_or_escape", None

    if store._is_reparse_or_symlink(target):
        return "anchor_changed", "symlink_or_escape", None

    return "ok", "", target


def verify_anchor_detailed(
    anchor: dict,
    registered_roots: list[str],
    *,
    cache: ANC.VerificationCache | None = None,
) -> dict:
    """Verify one `entry_anchors` record and return a 4-valued structured verdict (`VALID`/`BODY_DRIFT`/`CONTRACT_BROKEN`/`UNKNOWN`)."""
    path_status, path_reason, target = _resolve_safe_anchor_target(anchor, registered_roots)
    if path_status != "ok" or target is None:
        return {
            "verdict": "CONTRACT_BROKEN",
            "status": path_status,
            "reason": path_reason,
            "delta": {},
        }

    kind = anchor.get("anchor_kind")
    if kind == "path_exists":
        return {
            "verdict": "VALID",
            "status": "ok",
            "reason": "",
            "delta": {},
        }

    if not target.is_file():
        return {
            "verdict": "CONTRACT_BROKEN",
            "status": "anchor_changed",
            "reason": "not_regular_file",
            "delta": {},
        }

    eff_cache = cache if cache is not None else ANC.VerificationCache()
    if kind == "file_blob":
        st, actual_hash, live_fsha = eff_cache.hash_file_blob(target)
        if st != "ok":
            return {
                "verdict": "CONTRACT_BROKEN",
                "status": "anchor_changed",
                "reason": "unreadable",
                "delta": {},
            }
        rec_fsha = anchor.get("file_sha256") or ""
        if actual_hash != anchor.get("anchor_hash", "") or (rec_fsha and rec_fsha != live_fsha):
            return {
                "verdict": "CONTRACT_BROKEN",
                "status": "anchor_changed",
                "reason": "hash_mismatch",
                "delta": {},
            }
        return {
            "verdict": "VALID",
            "status": "ok",
            "reason": "",
            "delta": {},
        }

    return ANC.compare_structural_anchor(anchor, target, cache=eff_cache)


def verify_anchor(
    anchor: dict,
    registered_roots: list[str],
    *,
    cache: ANC.VerificationCache | None = None,
) -> tuple[str, str]:
    """Verify one `entry_anchors` record safely without following symlinks or spawning `git`."""
    res = verify_anchor_detailed(anchor, registered_roots, cache=cache)
    return res["status"], res["reason"]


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


def _evaluate_entry_anchors(
    anchors: list[dict],
    project_roots: dict[str, list[str]],
    project: str,
    *,
    cache: ANC.VerificationCache | None = None,
) -> tuple[str | None, str | None, list[dict]]:
    """Evaluate all latest-revision anchors (conjunction semantics).

    Returns `(persistent_drift_reason, live_withhold_reason, non_valid_diagnostics)`.
    """
    if not anchors:
        return None, None, []
    roots = project_roots.get(project, [])
    eff_cache = cache if cache is not None else ANC.VerificationCache()
    persistent_reason: str | None = None
    withhold_reason: str | None = None
    diags: list[dict] = []
    for anc in anchors:
        det = verify_anchor_detailed(anc, roots, cache=eff_cache)
        if det["verdict"] == "VALID":
            continue
        sel = anc.get("selector")
        if sel is None:
            try:
                sel = ANC.decode_selector_json(anc.get("selector_json") or "[]")
            except ValueError:
                sel = []
        diags.append(
            {
                "grounding_rev": int(anc.get("grounding_rev") or 1),
                "rel_path": anc.get("rel_path") or "",
                "anchor_kind": anc.get("anchor_kind") or "",
                "selector": sel,
                "verdict": det["verdict"],
                "status": det["status"],
                "reason": det["reason"],
                "delta": det.get("delta") or {},
            }
        )
        if det["status"] in ("anchor_missing", "anchor_changed"):
            if persistent_reason is None:
                persistent_reason = det["status"]
        elif det["status"] == "anchor_unknown":
            if withhold_reason is None:
                withhold_reason = "anchor_unknown"
    return persistent_reason, withhold_reason, diags


def _first_anchor_drift(
    anchors: list[dict],
    project_roots: dict[str, list[str]],
    project: str,
    *,
    cache: ANC.VerificationCache | None = None,
) -> str | None:
    """Return the first non-VALID anchor status (including `anchor_unknown` for strict confirm/auto-verify)."""
    pers, withh, _ = _evaluate_entry_anchors(anchors, project_roots, project, cache=cache)
    return pers or withh


def _fetch_anchors_by_entry(con: sqlite3.Connection, entry_ids: list[str]) -> dict[str, list[dict]]:
    """Fetch only the active `grounding_rev` anchor set per entry (compatible with v2.0 & v2.1 DBs)."""
    if not entry_ids:
        return {}
    has_v21 = store._has_column_ro(con, "entry_anchors", "grounding_rev")
    has_active_rev_col = store._has_column_ro(con, "entries", "active_grounding_rev")
    active_rev_by_entry: dict[str, int] = {}
    raw_by_entry: dict[str, list[dict]] = {}
    for batch in _chunks(entry_ids):
        ph = ", ".join("?" for _ in batch)
        if has_active_rev_col:
            for erow in con.execute(
                f"SELECT id, active_grounding_rev FROM entries WHERE id IN ({ph})",
                batch,
            ).fetchall():
                active_rev_by_entry[erow["id"]] = int(erow["active_grounding_rev"] or 0)
        if has_v21:
            rows = con.execute(
                f"SELECT entry_id, grounding_rev, repo_root, rel_path, anchor_kind, selector_json, "
                f"anchor_hash, commit_sha, verified_at, analyzer_id, analyzer_version, "
                f"file_sha256, sig_hash, body_hash, signature_json, evidence_ref "
                f"FROM entry_anchors WHERE entry_id IN ({ph}) "
                f"ORDER BY grounding_rev ASC, repo_root ASC, rel_path ASC, anchor_kind ASC, selector_json ASC",
                batch,
            ).fetchall()
        else:
            rows = con.execute(
                f"SELECT entry_id, 1 AS grounding_rev, repo_root, rel_path, anchor_kind, '[]' AS selector_json, "
                f"anchor_hash, commit_sha, verified_at, '' AS analyzer_id, '' AS analyzer_version, "
                f"'' AS file_sha256, '' AS sig_hash, '' AS body_hash, '' AS signature_json, '' AS evidence_ref "
                f"FROM entry_anchors WHERE entry_id IN ({ph}) ORDER BY repo_root ASC, rel_path ASC",
                batch,
            ).fetchall()
        for arow in rows:
            norm = store._normalize_anchor_row_dict(dict(arow))
            raw_by_entry.setdefault(arow["entry_id"], []).append(norm)

    latest_by_entry: dict[str, list[dict]] = {}
    for eid, alist in raw_by_entry.items():
        if has_active_rev_col and eid in active_rev_by_entry:
            target_rev = active_rev_by_entry[eid]
            if target_rev <= 0:
                latest_by_entry[eid] = []
            else:
                latest_by_entry[eid] = [a for a in alist if a["grounding_rev"] == target_rev]
        else:
            max_rev = max(a["grounding_rev"] for a in alist)
            latest_by_entry[eid] = [a for a in alist if a["grounding_rev"] == max_rev]
    return latest_by_entry


def _requirement_targets(text: str) -> set[str] | None:
    """Even a malformed change can call an earlier decision into question."""
    header = text.partition("\n")[0].split()
    if header and header[0].startswith("lydite-requirement/"):
        return {part for part in header if ES._ENTRY_ID_RE.fullmatch(part)}
    return None


def _open_task_holds_ro(con: sqlite3.Connection, project: str | None) -> set[str]:
    """Withhold disputed task records from live project context, without changing their state."""
    if not store._has_table_ro(con, "fold_checkpoints"):
        return set()
    # Binding a confirmed target requires its original episode. An unverified proposal
    # can block a decision in that same task, but can never authorize its replacement.
    sources = store._episode_sources_ro(con, project)
    if not sources:
        return set()
    rows = con.execute(
        "SELECT f.project, f.task_id, f.agent, f.session_id, f.episode_id, f.proposed_entry_ids_json, "
        "p.value AS proposal, e.id, e.kind, e.name, e.state, e.text, l.to_id "
        "FROM fold_checkpoints f LEFT JOIN json_each("
        "CASE WHEN json_valid(f.proposed_entry_ids_json) THEN f.proposed_entry_ids_json END) p "
        "LEFT JOIN entries e ON e.id=p.value AND e.project=f.project "
        "LEFT JOIN entry_links l ON l.from_id=e.id AND l.rel_type='supersedes' "
        "WHERE f.status='ACTIVE' " + ("AND f.project=?" if project is not None else ""),
        (project,) if project is not None else (),
    )
    confirmed = {}
    targets = set()
    drafts = {}
    gaps = set()
    omitted = set()
    for row in rows:
        scope = row["project"], row["task_id"]
        bound = store._checkpoint_source_ids(sources, row)
        try:
            ids = json.loads(row["proposed_entry_ids_json"])
        except ValueError:
            ids = None
        if (not isinstance(ids, list) or not all(isinstance(i, str) for i in ids)
                or not bound.issubset(ids)):
            gaps.add(scope)
            omitted.update(bound)
        eid, kind, name = row["id"], row["kind"], row["name"]
        if eid is None:
            if row["proposal"] is not None:
                gaps.add(scope)
            continue
        # A change can be misfiled under another kind. Use the same rule as task recovery.
        if row["to_id"]:
            targets.add((scope, row["to_id"]))
        for target in _requirement_targets(row["text"]) or ():
            targets.add((scope, target))
        if kind not in ("fact", "state", "decision"):
            continue
        slot = (scope, kind, name)
        if row["state"] == "confirmed" and eid in bound:
            confirmed[scope, eid] = slot
        elif row["state"] == "draft" and (kind == "state" or (kind == "fact" and name)):
            drafts[scope, eid] = slot
    # A reviewed head can have earlier drafts that remain unconfirmed.
    conflicts = {slot for key, slot in drafts.items() if key not in targets}
    return omitted | {eid for (scope, eid), slot in confirmed.items()
                      if scope in gaps or (scope, eid) in targets or slot in conflicts}


def evaluate_active_entries_ro(
    con: sqlite3.Connection,
    *,
    project: str | None = None,
    include_global_preferences: bool = False,
    now: str | None = None,
    for_persistence: bool = False,
) -> dict:
    """Lock-free tri-axis check over active `confirmed` entries (caller holds `_ro_snapshot`).

    When `for_persistence=False` (default live read in `briefing`/`search`/`recall`/`export-skill`),
    entries with future `valid_from > now`, `UNKNOWN` structural anchors, or missing/unverified
    `depends_on` targets are withheld from `valid_ids` (`suppressed`) without being scheduled
    for permanent `stale` overwrite in `drifted`.
    """
    now_ts = ES.normalize_utc(now) if now else ES.now_utc()
    cache = ANC.VerificationCache()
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
    withheld: dict[str, str] = {}
    diagnostics: dict[str, list[dict]] = {}

    for ent in entries:
        eid = ent["id"]
        if ent["valid_until"] is not None and ent["valid_until"] < now_ts:
            drifted[eid] = "expired"
            continue
        if not for_persistence and ent.get("valid_from") and ent["valid_from"] > now_ts:
            withheld[eid] = "not_yet_valid"
        pers_drift, live_withhold, diags = _evaluate_entry_anchors(
            ent["anchors"], project_roots, ent["project"], cache=cache
        )
        if diags:
            diagnostics[eid] = diags
        if pers_drift is not None:
            drifted[eid] = pers_drift
            withheld.pop(eid, None)
        elif live_withhold is not None and not for_persistence:
            withheld.setdefault(eid, live_withhold)

    if not for_persistence and entries:
        for eid in _open_task_holds_ro(con, project):
            if eid not in drifted:
                withheld.setdefault(eid, "task_override")

    # Axis 3: evaluate transitive depends_on cascade cleanly without leaking draft->rejected paths into stale persistence.
    edge_rows = con.execute(
        "SELECT from_id, to_id FROM entry_links WHERE rel_type = 'depends_on' ORDER BY from_id ASC, to_id ASC"
    ).fetchall()
    reverse_deps: dict[str, list[str]] = {}
    candidate_dep_targets: set[str] = set()
    for er in edge_rows:
        reverse_deps.setdefault(er["to_id"], []).append(er["from_id"])
        candidate_dep_targets.add(er["to_id"])

    seed_broken: set[str] = set(drifted.keys())
    seed_withheld: set[str] = set(withheld.keys())
    dep_target_list = sorted(candidate_dep_targets)
    if dep_target_list:
        extra_confirmed: list[dict] = []
        seen_in_entries: set[str] = set()
        for batch in _chunks(dep_target_list):
            ph_dep = ", ".join("?" for _ in batch)
            for dr in con.execute(
                f"SELECT id, project, state, valid_from, valid_until, recorded_at FROM entries WHERE id IN ({ph_dep})",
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
                elif not for_persistence and dr["state"] != "confirmed":
                    seed_withheld.add(did)

        missing_from_entries = [did for did in dep_target_list if did not in seen_in_entries]
        seen_in_tombs: set[str] = set()
        for batch in _chunks(missing_from_entries):
            ph_tomb = ", ".join("?" for _ in batch)
            for tr in con.execute(
                f"SELECT id, final_state FROM tombstones WHERE id IN ({ph_tomb})",
                batch,
            ).fetchall():
                seen_in_tombs.add(tr["id"])
                if tr["final_state"] in ("stale", "superseded"):
                    seed_broken.add(tr["id"])
                elif not for_persistence:
                    seed_withheld.add(tr["id"])

        if not for_persistence:
            for did in missing_from_entries:
                if did not in seen_in_tombs:
                    seed_withheld.add(did)

        if extra_confirmed:
            extra_ids = [x["id"] for x in extra_confirmed]
            extra_anchors = _fetch_anchors_by_entry(con, extra_ids)
            for ext in extra_confirmed:
                xid = ext["id"]
                if ext["valid_until"] is not None and ext["valid_until"] < now_ts:
                    seed_broken.add(xid)
                    continue
                if not for_persistence and ext.get("valid_from") and ext["valid_from"] > now_ts:
                    seed_withheld.add(xid)
                p_dr, l_wh, _ = _evaluate_entry_anchors(
                    extra_anchors.get(xid, []), project_roots, ext["project"], cache=cache
                )
                if p_dr is not None:
                    seed_broken.add(xid)
                elif l_wh is not None and not for_persistence:
                    seed_withheld.add(xid)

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
                    withheld.pop(child_id, None)
                if child_id not in visited:
                    bfs.append(child_id)
            else:
                row = con.execute("SELECT state FROM entries WHERE id = ?", (child_id,)).fetchone()
                if row is not None and row["state"] == "confirmed" and child_id not in visited:
                    bfs.append(child_id)

    if not for_persistence and seed_withheld:
        w_bfs: deque[str] = deque(sorted(seed_withheld - set(drifted.keys())))
        w_vis: set[str] = set()
        while w_bfs:
            parent_id = w_bfs.popleft()
            if parent_id in w_vis:
                continue
            w_vis.add(parent_id)
            for child_id in reverse_deps.get(parent_id, ()):
                if child_id in scoped_by_id:
                    if child_id not in drifted and child_id not in withheld:
                        withheld[child_id] = "dependency_unverified"
                    if child_id not in w_vis:
                        w_bfs.append(child_id)
                else:
                    row = con.execute("SELECT state FROM entries WHERE id = ?", (child_id,)).fetchone()
                    if row is not None and row["state"] == "confirmed" and child_id not in w_vis:
                        w_bfs.append(child_id)

    suppressed: dict[str, str] = {**withheld, **drifted}
    valid_ids = {e["id"] for e in entries if e["id"] not in suppressed}
    return {
        "now": now_ts,
        "valid_ids": valid_ids,
        "drifted": drifted,
        "withheld": withheld,
        "suppressed": suppressed,
        "diagnostics": diagnostics,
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
    """Persist tri-axis `stale` marks inside an active writer transaction (`UNKNOWN` stays pending check)."""
    eff_now = ES.normalize_utc(now_ts) if now_ts else ES.now_utc()
    eval_res = evaluate_active_entries_ro(
        con,
        project=project,
        include_global_preferences=(project is None),
        now=eff_now,
        for_persistence=True,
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
                    for_persistence=True,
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
