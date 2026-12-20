# -*- coding: utf-8 -*-
"""Low-burden owner review workflow (`lyd review`): triage drafts & drifted stale entries (P2.2)."""

from __future__ import annotations

import hashlib
import json
import os
import shlex
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from collections import Counter, deque
from pathlib import Path, PureWindowsPath

from lydite import entry_schema as ES
from lydite import anchors as ANC
from lydite import invalidation, redact, store


class ReviewError(ValueError):
    """Raised when a review target, state transition, or editor payload is invalid."""


class ReviewSafetyError(ReviewError):
    """Raised on safety refusals (bare --confirm-all or snapshot drift -> exit code 2)."""


class SnapshotDriftError(ReviewSafetyError):
    """Raised when the live review queue changed after the user's listing snapshot."""


def _compute_snapshot(rows: list[dict]) -> str:
    payload = "\n".join(
        f"{r['id']}:{r['state']}:{r['recorded_at']}:{r.get('reviewed_at', '')}:"
        f"{r['origin']}:{r.get('active_grounding_rev', 0)}:{r.get('why', '')}:{r.get('text', '')}"
        for r in rows
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:12]


def _query_queue_rows(
    con: sqlite3.Connection,
    *,
    project: str | None = None,
    kind: str | None = None,
) -> list[sqlite3.Row]:
    clauses = ["state IN ('draft', 'stale')"]
    params: list = []
    if project is not None:
        clauses.append("project = ?")
        params.append(project)
    if kind is not None:
        if kind not in ES.KINDS:
            raise ES.EntryValidationError(f"invalid kind: {kind!r}")
        clauses.append("kind = ?")
        params.append(kind)
    where_sql = " AND ".join(clauses)
    return con.execute(
        f"SELECT * FROM entries WHERE {where_sql} "
        "ORDER BY CASE state WHEN 'draft' THEN 0 ELSE 1 END, recorded_at ASC, id ASC",
        params,
    ).fetchall()


def list_review_queue(
    root: Path | str | None,
    *,
    project: str | None = None,
    kind: str | None = None,
) -> dict:
    """Read-only snapshot of pending `draft` and drifted `stale` entries."""
    data_root = Path(root or store.default_data_root())
    db = store.db_path(data_root)
    if kind is not None and kind not in ES.KINDS:
        raise ES.EntryValidationError(f"invalid kind: {kind!r}")
    if not db.is_file():
        return {
            "db_exists": False,
            "project": project,
            "kind": kind,
            "snapshot": _compute_snapshot([]),
            "total": 0,
            "draft": 0,
            "stale": 0,
            "items": [],
        }

    con = store._connect_ro(db)
    try:
        with store._ro_snapshot(con):
            rows = _query_queue_rows(con, project=project, kind=kind)
            items: list[dict] = []
            for idx, r in enumerate(rows, start=1):
                ent = store._row_to_entry(con, r)
                ent["handle"] = f"#{idx}"
                items.append(ent)
    finally:
        con.close()

    draft_count = sum(1 for item in items if item["state"] == "draft")
    stale_count = sum(1 for item in items if item["state"] == "stale")
    return {
        "db_exists": True,
        "project": project,
        "kind": kind,
        "snapshot": _compute_snapshot(items),
        "total": len(items),
        "draft": draft_count,
        "stale": stale_count,
        "items": items,
    }


def format_review_list(queue: dict, *, verbose: bool = False) -> str:
    """Format the review queue cleanly; hide technical metadata unless `verbose=True`."""
    if not queue["items"]:
        return f"Review queue is empty (snapshot {queue['snapshot']}).\n"

    lines = [
        f"Review queue (total={queue['total']}, draft={queue['draft']}, "
        f"stale={queue['stale']}, snapshot={queue['snapshot']}):"
    ]
    for item in queue["items"]:
        proj = item["project"] or "global"
        scope = f"{proj}/{item['kind']}"
        if item.get("name"):
            scope = f"{scope}:{item['name']}"
        badges: list[str] = []
        if item["state"] == "stale":
            badges.append(f"[stale:{item.get('stale_reason') or 'drifted'}]")
        if item["origin"] == "external_doc":
            badges.append("[external]")
        retract_targets = [
            lk["to_id"]
            for lk in item.get("links", ())
            if lk["from_id"] == item["id"] and lk["rel_type"] == "retracts"
        ]
        if retract_targets:
            badges.append(f"[retract -> {', '.join(retract_targets)}]")
        badge_str = (" " + " ".join(badges)) if badges else ""
        lines.append(f"{item['handle']} [{item['id']}] ({scope}){badge_str} {item['text']}")
        if item.get("why"):
            lines.append(f"   why: {item['why']}")
        if verbose:
            valid_win = item["valid_from"]
            if item.get("valid_until"):
                valid_win = f"{valid_win} .. {item['valid_until']}"
            lines.append(
                f"   origin={item['origin']} | state={item['state']} | recorded={item['recorded_at']} | valid={valid_win}"
            )
            if item.get("tags"):
                lines.append(f"   tags={', '.join(item['tags'])}")
            if item.get("payload"):
                lines.append(f"   payload={json.dumps(item['payload'], ensure_ascii=False)}")
            if item.get("sources"):
                srcs = ", ".join(f"{s['agent']}[{s['session'] or '-'}]" for s in item["sources"])
                lines.append(f"   sources={srcs}")
            if item.get("links"):
                lks = ", ".join(f"{lk['from_id']}--{lk['rel_type']}->{lk['to_id']}" for lk in item["links"])
                lines.append(f"   links={lks}")
            if item.get("anchors"):
                from lydite import anchors as ANC

                def _fmt_rev_anc(a: dict) -> str:
                    sel_d = ANC.format_selector_display(a.get("selector") or ())
                    loc = f"{a['rel_path']}#{sel_d}" if sel_d else a["rel_path"]
                    rev = int(a.get("grounding_rev") or 1)
                    rtag = f"@r{rev}" if rev > 1 else ""
                    return f"{a['anchor_kind']}:{loc}{rtag}"

                ancs = ", ".join(_fmt_rev_anc(a) for a in item["anchors"])
                lines.append(f"   anchors={ancs}")

    lines.append(
        f"Act with: prov review --snapshot {queue['snapshot']} --confirm #1 | --reject e_... | --revalidate e_..."
    )
    return "\n".join(lines) + "\n"


def _split_windows_cmd(raw: str) -> list[str]:
    tokens: list[str] = []
    cur: list[str] = []
    quote: str | None = None
    has_token = False
    for ch in raw:
        if quote is not None:
            if ch == quote:
                quote = None
            else:
                cur.append(ch)
        elif ch in ('"', "'"):
            quote = ch
            has_token = True
        elif ch.isspace():
            if has_token or cur:
                tokens.append("".join(cur))
                cur.clear()
                has_token = False
        else:
            cur.append(ch)
            has_token = True
    if has_token or cur:
        tokens.append("".join(cur))
    return tokens


def resolve_editor(env: dict[str, str] | None = None) -> list[str]:
    """Resolve user editor command, defaulting to `notepad` on Windows and `vi` elsewhere."""
    mapping = env if env is not None else os.environ
    raw = (mapping.get("VISUAL") or mapping.get("EDITOR") or "").strip()
    if not raw:
        return ["notepad"] if os.name == "nt" else ["vi"]
    if os.name == "nt":
        tokens = _split_windows_cmd(raw)
        if tokens:
            exe = tokens[0]
            if not PureWindowsPath(exe).suffix and "\\" not in exe and "/" not in exe:
                found = shutil.which(exe)
                if found:
                    tokens[0] = found
        return tokens or ["notepad"]
    tokens = shlex.split(raw, posix=True)
    return [t for t in tokens if t] or ["vi"]


def _parse_targets(raw_targets: list[str] | tuple[str, ...] | None) -> list[str]:
    out: list[str] = []
    for chunk in raw_targets or ():
        for part in str(chunk).replace(",", " ").split():
            tok = part.strip()
            if tok and tok not in out:
                out.append(tok)
    return out


def _resolve_target_id(
    con: sqlite3.Connection,
    token: str,
    queue_rows: list[dict],
    *,
    snapshot: str | None,
) -> str:
    if token.startswith("#"):
        if not snapshot:
            raise ReviewError(f"handle target {token!r} requires --snapshot <hash>")
        num_str = token[1:]
        if not num_str.isdigit():
            raise ReviewError(f"invalid queue handle: {token!r}")
        idx = int(num_str)
        if idx < 1 or idx > len(queue_rows):
            raise ReviewError(f"queue handle out of range: {token!r} (queue has {len(queue_rows)} items)")
        return queue_rows[idx - 1]["id"]

    clean = token.strip()
    if ES._ENTRY_ID_RE.match(clean):
        row = con.execute("SELECT id FROM entries WHERE id = ?", (clean,)).fetchone()
        if row is None:
            raise ReviewError(f"unknown entry id: {clean!r}")
        return row["id"]

    if clean.startswith("e_") and len(clean) >= 8 and all(c in "0123456789abcdef" for c in clean[2:]):
        matches = con.execute(
            "SELECT id FROM entries WHERE id LIKE ? ESCAPE '\\' ORDER BY id ASC",
            (store._escape_like(clean) + "%",),
        ).fetchall()
        if not matches:
            raise ReviewError(f"no entry matches prefix {clean!r}")
        if len(matches) > 1:
            raise ReviewError(f"ambiguous entry prefix {clean!r} ({len(matches)} matches)")
        return matches[0]["id"]

    raise ReviewError(f"invalid entry identifier or handle: {token!r}")


def _confirm_entry_tx(
    con: sqlite3.Connection,
    eid: str,
    *,
    reviewer: str,
    ts: str,
) -> dict:
    row = con.execute("SELECT * FROM entries WHERE id = ?", (eid,)).fetchone()
    if row is None:
        raise ReviewError(f"unknown entry: {eid!r}")
    if row["state"] != "draft":
        raise ReviewError(f"cannot confirm entry {eid} in state {row['state']!r} (expected 'draft')")
    latest_ancs, _, _ = store._fetch_entry_anchors_ro(con, eid)
    if latest_ancs:
        project_roots = {
            r["project_id"]: json.loads(r["repo_roots_json"])
            for r in con.execute("SELECT project_id, repo_roots_json FROM projects").fetchall()
        }
        drift = invalidation._first_anchor_drift(latest_ancs, project_roots, row["project"])
        if drift is not None:
            raise ReviewError(f"cannot confirm entry {eid}: anchor verification failed ({drift})")
    return store.confirm_entry_tx(con, eid, reviewer=reviewer, ts=ts)


def _reject_entry_tx(
    con: sqlite3.Connection,
    eid: str,
    *,
    reviewer: str,
    ts: str,
) -> dict:
    row = con.execute("SELECT state FROM entries WHERE id = ?", (eid,)).fetchone()
    if row is None:
        raise ReviewError(f"unknown entry: {eid!r}")
    old_state = row["state"]
    if old_state not in ("draft", "confirmed", "stale"):
        raise ReviewError(f"cannot reject entry {eid} in state {old_state!r}")

    con.execute(
        "UPDATE entries SET state = 'rejected', reviewed_at = ?, reviewed_by = ?, "
        "stale_reason = '' WHERE id = ?",
        (ts, reviewer, eid),
    )
    cascaded = invalidation.cascade_dependents_tx(con, [eid]) if old_state == "confirmed" else []
    store._delete_embeddings_tx(con, [eid, *cascaded])
    return {
        "id": eid,
        "from_state": old_state,
        "state": "rejected",
        "superseded_ids": [],
        "cascaded_ids": cascaded,
    }


def _check_dependencies_valid_tx(
    con: sqlite3.Connection,
    eid: str,
    *,
    ts: str,
    action_label: str,
) -> None:
    """Verify full transitive `depends_on` closure of `eid` is `confirmed` and undrifted."""
    project_roots = {
        r["project_id"]: json.loads(r["repo_roots_json"])
        for r in con.execute("SELECT project_id, repo_roots_json FROM projects").fetchall()
    }
    queue: deque[str] = deque(
        lk["to_id"]
        for lk in con.execute(
            "SELECT to_id FROM entry_links WHERE from_id = ? AND rel_type = 'depends_on' ORDER BY to_id ASC",
            (eid,),
        ).fetchall()
    )
    visited: set[str] = {eid}
    while queue:
        pid = queue.popleft()
        if pid in visited:
            continue
        visited.add(pid)
        prow = con.execute("SELECT * FROM entries WHERE id = ?", (pid,)).fetchone()
        if prow is None:
            tomb = con.execute("SELECT final_state FROM tombstones WHERE id = ?", (pid,)).fetchone()
            detail = f"archived tombstone ({tomb['final_state']})" if tomb is not None else "missing"
            raise ReviewError(f"cannot {action_label} {eid}: dependency {pid} is {detail}")
        if prow["state"] != "confirmed":
            raise ReviewError(
                f"cannot {action_label} {eid}: dependency {pid} is {prow['state']!r}, not 'confirmed'"
            )
        if prow["valid_until"] is not None and prow["valid_until"] < ts:
            raise ReviewError(f"cannot {action_label} {eid}: dependency {pid} is expired")
        if prow["valid_from"] and prow["valid_from"] > ts:
            raise ReviewError(f"cannot {action_label} {eid}: dependency {pid} is not yet valid")
        dep_anchors, _, _ = store._fetch_entry_anchors_ro(con, pid)
        if invalidation._first_anchor_drift(dep_anchors, project_roots, prow["project"]) is not None:
            raise ReviewError(f"cannot {action_label} {eid}: dependency {pid} has drifted anchors")
        for nxt in con.execute(
            "SELECT to_id FROM entry_links WHERE from_id = ? AND rel_type = 'depends_on' ORDER BY to_id ASC",
            (pid,),
        ).fetchall():
            if nxt["to_id"] not in visited:
                queue.append(nxt["to_id"])


def _revalidate_entry_tx(
    con: sqlite3.Connection,
    eid: str,
    *,
    reviewer: str,
    ts: str,
) -> dict:
    row = con.execute("SELECT * FROM entries WHERE id = ?", (eid,)).fetchone()
    if row is None:
        raise ReviewError(f"unknown entry: {eid!r}")
    if row["state"] != "stale":
        raise ReviewError(f"cannot revalidate entry {eid} in state {row['state']!r} (expected 'stale')")

    if row["valid_until"] is not None and row["valid_until"] < ts:
        raise ReviewError(
            f"cannot revalidate expired entry {eid} (valid_until {row['valid_until']} < {ts})"
        )

    _check_dependencies_valid_tx(con, eid, ts=ts, action_label="revalidate")

    latest_anchors, _, cur_rev = store._fetch_entry_anchors_ro(con, eid)
    if latest_anchors:
        cur_ifc_taint = store.evaluate_entry_ifc_ro(con, eid)["effective_taint_mask"]
        resolved_rev: list[dict] = []
        for arow in latest_anchors:
            resolved = store._resolve_and_hash_anchor(
                con,
                row["project"],
                {
                    "repo_root": arow["repo_root"],
                    "rel_path": arow["rel_path"],
                    "anchor_kind": arow["anchor_kind"],
                    "selector": arow.get("selector", []),
                    "commit_sha": arow["commit_sha"],
                },
            )
            resolved_rev.append(resolved)
        store._insert_anchor_revision_tx(
            con,
            eid,
            resolved_rev,
            grounding_rev=cur_rev + 1,
            verified_at=ts,
            evidence_ref=f"revalidated_by:{reviewer}",
            taint_mask=cur_ifc_taint,
        )

    superseded_ids: list[str] = []
    prior_confirmed: list[str] = []
    slot_sup, slot_conf = store._find_active_named_slot_priors(
        con,
        project=row["project"],
        kind=row["kind"],
        name=row["name"],
        exclude_id=eid,
    )
    superseded_ids.extend(slot_sup)
    prior_confirmed.extend(slot_conf)
    for sid in dict.fromkeys(superseded_ids):
        con.execute("UPDATE entries SET state = 'superseded', superseded_at = ? WHERE id = ?", (ts, sid))

    con.execute(
        "UPDATE entries SET state = 'confirmed', stale_reason = '', reviewed_at = ?, "
        "reviewed_by = ?, superseded_at = NULL WHERE id = ?",
        (ts, reviewer, eid),
    )
    cascaded = invalidation.cascade_dependents_tx(con, prior_confirmed) if prior_confirmed else []
    uniq_sup = list(dict.fromkeys(superseded_ids))
    store._delete_embeddings_tx(con, [*uniq_sup, *cascaded])
    return {
        "id": eid,
        "from_state": "stale",
        "state": "confirmed",
        "superseded_ids": uniq_sup,
        "cascaded_ids": cascaded,
    }


def _task_targets(root, con, project, task, ids, *, compact=False):
    """Recheck the same complete chains as the reader, inside the review transaction."""
    from lydite import fold_plan, folding

    row = con.execute("SELECT repo_roots_json FROM projects WHERE project_id=?", (project,)).fetchone()
    if not row or folding._is_task_closed_ro(con, project, task):
        raise ReviewSafetyError("Task approval requires an open task in the specified project")
    reasons = Counter()
    candidates = fold_plan._resume_candidates(
        root, con, project, task, json.loads(row[0]), reasons, mode="review", compact=compact,
    )
    if reasons["history_limit"]:
        raise ReviewSafetyError("Task history limit exceeded. Review the project before starting a new task.")
    chosen = {item["id"]: item for item in candidates if item["id"] in ids}
    if len(chosen) != len(ids):
        raise ReviewSafetyError("Select distinct, current entries with complete evidence for this task")
    return chosen


def _record_task_approvals(con, targets, task, reviewer, ts):
    # Deliberately local. Neither the normal export nor the import format carries task authority.
    con.execute(
        "CREATE TABLE IF NOT EXISTS task_approvals ("
        "entry_id TEXT PRIMARY KEY REFERENCES entries(id) ON DELETE CASCADE, "
        "project TEXT NOT NULL, task_id TEXT NOT NULL, "
        "fold_key TEXT NOT NULL REFERENCES fold_checkpoints(fold_key) ON DELETE CASCADE, "
        "payload_sha256 TEXT NOT NULL, content_sha256 TEXT NOT NULL, reviewed_at TEXT NOT NULL, "
        "approved_at TEXT NOT NULL, approved_by TEXT NOT NULL)"
    )
    for eid, target in targets.items():
        current = con.execute(
            "SELECT reviewed_at FROM entries WHERE id=? AND state='confirmed'", (eid,),
        ).fetchone()
        earliest = max(target["recorded_at"], target["checkpoint_at"])
        if not current or not current[0] or not earliest <= current[0] <= ts:
            raise ReviewSafetyError("Entry is no longer confirmed at the time of task approval")
        con.execute(
            "INSERT OR REPLACE INTO task_approvals "
            "(entry_id, project, task_id, fold_key, payload_sha256, content_sha256, reviewed_at, approved_at, approved_by) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (eid, target["project"], task, target["fold_key"], target["payload_sha256"],
             target["content_sha256"], current[0], ts, reviewer),
        )


def apply_review_actions(
    root: Path | str | None,
    *,
    confirm: list[str] | tuple[str, ...] = (),
    reject: list[str] | tuple[str, ...] = (),
    revalidate: list[str] | tuple[str, ...] = (),
    confirm_all: bool = False,
    project: str | None = None,
    kind: str | None = None,
    snapshot: str | None = None,
    reviewer: str = "owner",
    for_task: str | None = None,
    compact: bool = False,
) -> dict:
    """Apply batch confirm/reject/revalidate actions atomically inside one SQLite transaction."""
    if type(compact) is not bool or (compact and for_task is None):
        raise ReviewSafetyError("--compact requires --for-task and explicit --confirm targets")
    if confirm_all and (not project or not kind):
        raise ReviewSafetyError(
            "--confirm-all requires explicit --project and --kind (bare --confirm-all is refused)"
        )
    if kind is not None and kind not in ES.KINDS:
        raise ES.EntryValidationError(f"invalid kind: {kind!r}")

    confirm_specs = _parse_targets(confirm)
    reject_specs = _parse_targets(reject)
    reval_specs = _parse_targets(revalidate)
    if for_task is not None:
        from lydite import folding

        if not project or not confirm_specs or confirm_all or reject_specs or reval_specs:
            raise ReviewSafetyError("--for-task requires --project and explicit --confirm targets only")
        if any(not (ES._ENTRY_ID_RE.fullmatch(tok) or (snapshot and tok.startswith("#"))) for tok in confirm_specs):
            raise ReviewSafetyError("Task approval requires full entry IDs or snapshot-bound queue handles")
        for_task = folding._clean_id_token(for_task, field="task_id")
    if not (confirm_specs or reject_specs or reval_specs or confirm_all):
        raise ReviewError("no review action specified")

    data_root = Path(root or store.default_data_root())
    db = store.db_path(data_root)
    if not db.is_file():
        raise ReviewError(f"entries.db is not initialized under {data_root}")

    res = None
    with store.write_lock(data_root):
        con = store._connect_rw(db)
        try:
            store._ensure_schema(con)
            con.execute("BEGIN IMMEDIATE")
            ts = ES.now_utc()
            live_rows = [dict(r) for r in _query_queue_rows(con, project=project, kind=kind)]
            live_snapshot = _compute_snapshot(live_rows)
            if snapshot is not None and live_snapshot != snapshot:
                raise SnapshotDriftError(
                    f"review queue snapshot drifted (expected {snapshot}, got {live_snapshot}); "
                    "re-run 'lyd review' or specify explicit entry IDs"
                )

            confirm_ids = [
                _resolve_target_id(con, tok, live_rows, snapshot=snapshot) for tok in confirm_specs
            ]
            if confirm_all:
                for item in live_rows:
                    if item["state"] == "draft" and item["id"] not in confirm_ids:
                        confirm_ids.append(item["id"])

            reject_ids = [
                _resolve_target_id(con, tok, live_rows, snapshot=snapshot) for tok in reject_specs
            ]
            reval_ids = [
                _resolve_target_id(con, tok, live_rows, snapshot=snapshot) for tok in reval_specs
            ]

            c_set, r_set, v_set = set(confirm_ids), set(reject_ids), set(reval_ids)
            if (c_set & r_set) or (c_set & v_set) or (r_set & v_set):
                raise ReviewError("conflicting review actions requested for the same entry")

            results: list[dict] = []
            targets = {}
            if for_task is not None:
                targets = _task_targets(data_root, con, project, for_task, confirm_ids, compact=compact)
                if kind and any(target["kind"] != kind for target in targets.values()):
                    raise ReviewSafetyError("Approval target does not match the specified kind")
                confirm_ids = [eid for eid in confirm_ids if targets[eid]["state"] == "draft"]
            for eid in confirm_ids:
                results.append(_confirm_entry_tx(con, eid, reviewer=reviewer, ts=ts))
            if targets:
                _record_task_approvals(con, targets, for_task, reviewer, ts)
            for eid in reject_ids:
                results.append(_reject_entry_tx(con, eid, reviewer=reviewer, ts=ts))
            for eid in reval_ids:
                results.append(_revalidate_entry_tx(con, eid, reviewer=reviewer, ts=ts))

            con.execute("COMMIT")
            retracted_ids = list(
                dict.fromkeys(tid for r in results for tid in r.get("retracted_ids", ()))
            )
            res = {
                "snapshot_before": live_snapshot,
                **({"approved_for_task": for_task, "approved": list(targets)} if targets else {}),
                "confirmed": confirm_ids,
                "retracted": retracted_ids,
                "rejected": reject_ids,
                "revalidated": reval_ids,
                "results": results,
                "timestamp": ts,
            }
        except Exception:
            try:
                con.execute("ROLLBACK")
            except sqlite3.DatabaseError:
                pass
            raise
        finally:
            con.close()

    if res is not None and (confirm_ids or reval_ids):
        from lydite import vector_plugin

        if vector_plugin.should_auto_sync(data_root):
            try:
                emb_sync = vector_plugin.sync_embeddings(data_root, project=project)
                if emb_sync.get("errors"):
                    sys.stderr.write(
                        f"[lydite] embedding sync error ({emb_sync.get('error_message', 'unknown')}); "
                        "continuing with FTS5\n"
                    )
            except Exception as exc:
                sys.stderr.write(
                    f"[lydite] embedding sync error ({exc}); continuing with FTS5\n"
                )
    return res


def edit_entry_interactive(
    root: Path | str | None,
    target: str,
    *,
    project: str | None = None,
    kind: str | None = None,
    snapshot: str | None = None,
    reviewer: str = "owner",
    editor_override: list[str] | None = None,
) -> dict:
    """Open an entry in `$VISUAL`/`$EDITOR` (`notepad` fallback on Windows) and supersede + confirm on change."""
    data_root = Path(root or store.default_data_root())
    db = store.db_path(data_root)
    if not db.is_file():
        raise ReviewError(f"entries.db is not initialized under {data_root}")

    con_ro = store._connect_ro(db)
    try:
        with store._ro_snapshot(con_ro):
            live_rows = [dict(r) for r in _query_queue_rows(con_ro, project=project, kind=kind)]
            live_snapshot = _compute_snapshot(live_rows)
            if snapshot is not None and live_snapshot != snapshot:
                raise SnapshotDriftError(
                    f"review queue snapshot drifted (expected {snapshot}, got {live_snapshot})"
                )
            eid = _resolve_target_id(con_ro, target, live_rows, snapshot=snapshot)
            row = con_ro.execute("SELECT * FROM entries WHERE id = ?", (eid,)).fetchone()
            if row is None or row["state"] not in ("draft", "confirmed", "stale"):
                raise ReviewError(
                    f"cannot edit entry {eid} in state {row['state'] if row else 'missing'!r}"
                )
            old_entry = store._row_to_entry(con_ro, row)
    finally:
        con_ro.close()

    editable = {
        "text": old_entry["text"],
        "why": old_entry["why"],
        "valid_until": old_entry["valid_until"],
    }
    if old_entry["kind"] == "procedure":
        editable["payload"] = old_entry["payload"]

    original_text = json.dumps(editable, ensure_ascii=False, indent=2) + "\n"
    cmd = list(editor_override) if editor_override is not None else resolve_editor()

    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="\n",
            prefix=f"lyd-edit-{eid}-",
            suffix=".json",
            delete=False,
        ) as fh:
            tmp_path = Path(fh.name)
            fh.write(original_text)

        proc = subprocess.run([*cmd, str(tmp_path)], check=False)
        if proc.returncode != 0:
            raise ReviewError(f"editor exited with code {proc.returncode}")

        edited_raw_text = tmp_path.read_text(encoding="utf-8")
        try:
            edited_obj = json.loads(edited_raw_text)
        except json.JSONDecodeError as exc:
            raise ReviewError(f"edited JSON is invalid: {exc}") from exc
        if not isinstance(edited_obj, dict):
            raise ReviewError("edited file must contain a JSON object")
    finally:
        if tmp_path is not None and tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass

    if (
        edited_obj.get("text") == editable["text"]
        and (edited_obj.get("why") or "") == editable["why"]
        and edited_obj.get("valid_until") == editable["valid_until"]
        and (old_entry["kind"] != "procedure" or edited_obj.get("payload") == editable.get("payload"))
    ):
        return {"status": "unchanged", "id": eid, "state": old_entry["state"]}

    proposal = {
        "kind": old_entry["kind"],
        "name": old_entry["name"],
        "project": old_entry["project"],
        "text": edited_obj.get("text"),
        "why": edited_obj.get("why") or "",
        "origin": old_entry["origin"],
        "valid_from": old_entry["valid_from"],
        "valid_until": edited_obj.get("valid_until"),
        "event_time": old_entry.get("event_time") or "",
        "payload": edited_obj.get("payload") if old_entry["kind"] == "procedure" else None,
        "anchors": [
            {
                "repo_root": a["repo_root"],
                "rel_path": a["rel_path"],
                "anchor_kind": a["anchor_kind"],
                "selector": a.get("selector", []),
                "commit_sha": a["commit_sha"],
            }
            for a in old_entry["anchors"]
        ],
    }
    validated = ES.validate_entry_input(proposal, via_mcp=False, redact_fn=redact.redact)
    new_id = validated["id"]
    ts = ES.now_utc()

    with store.write_lock(data_root):
        con = store._connect_rw(db)
        try:
            store._ensure_schema(con)
            con.execute("BEGIN IMMEDIATE")
            if snapshot is not None:
                cur_rows = [dict(r) for r in _query_queue_rows(con, project=project, kind=kind)]
                cur_snap = _compute_snapshot(cur_rows)
                if cur_snap != snapshot:
                    raise SnapshotDriftError(
                        f"review queue snapshot drifted during edit (expected {snapshot}, got {cur_snap})"
                    )

            old_row = con.execute("SELECT * FROM entries WHERE id = ?", (eid,)).fetchone()
            _, _, cur_live_rev = store._fetch_entry_anchors_ro(con, eid)
            if (
                old_row is None
                or old_row["state"] != old_entry["state"]
                or old_row["recorded_at"] != old_entry["recorded_at"]
                or old_row["reviewed_at"] != old_entry.get("reviewed_at", "")
                or old_row["origin"] != old_entry["origin"]
                or old_row["text"] != old_entry["text"]
                or old_row["why"] != old_entry["why"]
                or old_row["payload_json"] != old_entry.get("payload_json")
                or old_row["valid_until"] != old_entry.get("valid_until")
                or cur_live_rev != int(old_entry.get("grounding_rev", 0))
            ):
                raise ReviewError(f"entry {eid} changed while editing")

            if validated["valid_until"] is not None and validated["valid_until"] < ts:
                raise ReviewError(
                    f"cannot confirm edited entry {new_id} with expired valid_until ({validated['valid_until']} < {ts})"
                )

            existing_derived = [
                {"from_id": new_id, "to_id": lk["to_id"], "rel_type": "derived_from"}
                for lk in con.execute(
                    "SELECT to_id FROM entry_links WHERE from_id = ? AND rel_type = 'derived_from'",
                    (eid,),
                ).fetchall()
                if lk["to_id"] != new_id
            ]
            existing_depends = [
                lk["to_id"]
                for lk in con.execute(
                    "SELECT to_id FROM entry_links WHERE from_id = ? AND rel_type = 'depends_on'",
                    (eid,),
                ).fetchall()
                if lk["to_id"] != new_id
            ]
            clamped_origin, _ = store._clamp_derived_origin(con, eid, validated["origin"], existing_derived)
            prior_ifc_taint = store.evaluate_entry_ifc_ro(con, eid)["effective_taint_mask"]
            eff_edit_taint = int(prior_ifc_taint) | store.taint_for_origin(clamped_origin)
            resolved_anchors = store._dedup_resolved_anchors(
                [
                    store._resolve_and_hash_anchor(con, validated["project"], a)
                    for a in validated["anchors"]
                ]
            )

            outgoing_supersedes = [
                lk["to_id"]
                for lk in con.execute(
                    "SELECT to_id FROM entry_links WHERE from_id = ? AND rel_type = 'supersedes'",
                    (eid,),
                ).fetchall()
            ]

            _check_dependencies_valid_tx(con, eid, ts=ts, action_label="confirm edited entry")

            if new_id == eid:
                sup_ids: list[str] = []
                prior_conf: list[str] = []
                slot_sup, slot_conf = store._find_active_named_slot_priors(
                    con,
                    project=validated["project"],
                    kind=validated["kind"],
                    name=validated["name"],
                    exclude_id=eid,
                )
                sup_ids.extend(slot_sup)
                prior_conf.extend(slot_conf)
                for tid in outgoing_supersedes:
                    trow = con.execute("SELECT state FROM entries WHERE id = ?", (tid,)).fetchone()
                    if trow is not None and trow["state"] in ("confirmed", "stale"):
                        sup_ids.append(tid)
                        if trow["state"] == "confirmed":
                            prior_conf.append(tid)
                for sid in dict.fromkeys(sup_ids):
                    con.execute(
                        "UPDATE entries SET state = 'superseded', superseded_at = ? WHERE id = ?",
                        (ts, sid),
                    )
                con.execute(
                    "UPDATE entries SET text = ?, why = ?, payload_json = ?, origin = ?, valid_until = ?, "
                    "state = 'confirmed', stale_reason = '', reviewed_at = ?, reviewed_by = ?, "
                    "superseded_at = NULL, intrinsic_taint_mask = (intrinsic_taint_mask | ?) WHERE id = ?",
                    (
                        validated["text"],
                        validated["why"],
                        validated["payload_json"],
                        clamped_origin,
                        validated["valid_until"],
                        ts,
                        reviewer,
                        eff_edit_taint,
                        eid,
                    ),
                )
                prev_max = store._current_max_grounding_rev_tx(con, eid)
                if resolved_anchors:
                    store._insert_anchor_revision_tx(
                        con,
                        eid,
                        resolved_anchors,
                        grounding_rev=prev_max + 1,
                        verified_at=ts,
                        evidence_ref=f"edited_by:{reviewer}",
                        taint_mask=eff_edit_taint,
                    )
                elif prev_max > 0:
                    con.execute("UPDATE entries SET active_grounding_rev = ? WHERE id = ?", (prev_max + 1, eid))
                store._insert_source(
                    con,
                    entry_id=eid,
                    agent="review-edit",
                    session="",
                    ref=f"edited:{eid}",
                    origin=clamped_origin,
                    proposed_at=ts,
                    content_hash=store._content_sha(validated["text"], validated["payload_json"]),
                    excerpt="",
                    taint_mask=eff_edit_taint,
                )
                cascaded = invalidation.cascade_dependents_tx(con, prior_conf) if prior_conf else []
                con.execute("COMMIT")
                return {
                    "status": "updated_confirmed",
                    "id": eid,
                    "superseded_id": None,
                    "superseded_ids": list(dict.fromkeys(sup_ids)),
                    "cascaded_ids": cascaded,
                    "state": "confirmed",
                }

            tomb = con.execute(
                "SELECT final_state, origin, taint_mask FROM tombstones WHERE id = ?",
                (new_id,),
            ).fetchone()
            if tomb is not None and tomb["final_state"] == "rejected":
                raise ReviewError(f"edited entry {new_id} matches a rejected tombstone")
            coll = con.execute("SELECT state FROM entries WHERE id = ?", (new_id,)).fetchone()
            if coll is not None:
                if coll["state"] == "rejected":
                    raise ReviewError(f"edited entry {new_id} matches a rejected entry")
                raise ReviewError(f"edited entry {new_id} already exists in state {coll['state']!r}")
            if tomb is not None:
                tomb_rank = ES.ORIGIN_RANK.get(tomb["origin"], 1)
                if tomb_rank < ES.ORIGIN_RANK[clamped_origin]:
                    clamped_origin = store._origin_for_rank(tomb_rank)
                eff_edit_taint |= int(tomb["taint_mask"] or 0) | store.taint_for_origin(tomb["origin"])
                con.execute("DELETE FROM tombstones WHERE id = ? AND final_state != 'rejected'", (new_id,))

            superseded_ids = [eid]
            prior_confirmed = [eid] if old_row["state"] == "confirmed" else []
            for tid in outgoing_supersedes:
                trow = con.execute("SELECT state FROM entries WHERE id = ?", (tid,)).fetchone()
                if trow is not None and trow["state"] in ("confirmed", "stale"):
                    superseded_ids.append(tid)
                    if trow["state"] == "confirmed":
                        prior_confirmed.append(tid)
            slot_sup, slot_conf = store._find_active_named_slot_priors(
                con,
                project=validated["project"],
                kind=validated["kind"],
                name=validated["name"],
                exclude_id=eid,
            )
            superseded_ids.extend(slot_sup)
            prior_confirmed.extend(slot_conf)

            # Supersede the old entry first so idx_entries_active_state allows inserting the replacement state.
            for sid in dict.fromkeys(superseded_ids):
                if sid == eid and not old_row["reviewed_at"]:
                    con.execute(
                        "UPDATE entries SET state = 'superseded', superseded_at = ?, "
                        "reviewed_at = ?, reviewed_by = ?, stale_reason = '' WHERE id = ?",
                        (ts, ts, reviewer, sid),
                    )
                else:
                    con.execute(
                        "UPDATE entries SET state = 'superseded', superseded_at = ?, stale_reason = '' "
                        "WHERE id = ?",
                        (ts, sid),
                    )

            con.execute(
                "INSERT INTO entries("
                "id, kind, name, text, why, project, state, origin, "
                "valid_from, valid_until, recorded_at, event_time, reviewed_at, reviewed_by, payload_json, intrinsic_taint_mask"
                ") VALUES (?, ?, ?, ?, ?, ?, 'confirmed', ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    new_id,
                    validated["kind"],
                    validated["name"],
                    validated["text"],
                    validated["why"],
                    validated["project"],
                    clamped_origin,
                    validated["valid_from"],
                    validated["valid_until"],
                    ts,
                    validated.get("event_time", ""),
                    ts,
                    reviewer,
                    validated["payload_json"],
                    eff_edit_taint,
                ),
            )
            store._insert_source(
                con,
                entry_id=new_id,
                agent="review-edit",
                session="",
                ref=f"supersedes:{eid}",
                origin=clamped_origin,
                proposed_at=ts,
                content_hash=store._content_sha(validated["text"], validated["payload_json"]),
                excerpt="",
                taint_mask=eff_edit_taint,
            )
            con.execute(
                "INSERT OR IGNORE INTO entry_links(from_id, to_id, rel_type, created_at) "
                "VALUES (?, ?, 'supersedes', ?)",
                (new_id, eid, ts),
            )
            for lk in existing_derived:
                con.execute(
                    "INSERT OR IGNORE INTO entry_links(from_id, to_id, rel_type, created_at) "
                    "VALUES (?, ?, 'derived_from', ?)",
                    (new_id, lk["to_id"], ts),
                )
            for dep_to_id in existing_depends:
                con.execute(
                    "INSERT OR IGNORE INTO entry_links(from_id, to_id, rel_type, created_at) "
                    "VALUES (?, ?, 'depends_on', ?)",
                    (new_id, dep_to_id, ts),
                )
            if resolved_anchors:
                store._insert_anchor_revision_tx(
                    con,
                    new_id,
                    resolved_anchors,
                    grounding_rev=1,
                    verified_at=ts,
                    evidence_ref=f"supersedes:{eid}",
                    taint_mask=eff_edit_taint,
                )
            for tg in old_entry.get("tags", ()):
                con.execute(
                    "INSERT OR IGNORE INTO entry_tags(entry_id, tag) VALUES (?, ?)",
                    (new_id, tg),
                )
            cascaded = invalidation.cascade_dependents_tx(con, prior_confirmed) if prior_confirmed else []
            store._delete_embeddings_tx(con, [*superseded_ids, *cascaded])
            con.execute("COMMIT")
            return {
                "status": "edited_confirmed",
                "id": new_id,
                "superseded_id": eid,
                "superseded_ids": list(dict.fromkeys(superseded_ids)),
                "cascaded_ids": cascaded,
                "state": "confirmed",
            }
        except Exception:
            try:
                con.execute("ROLLBACK")
            except sqlite3.DatabaseError:
                pass
            raise
        finally:
            con.close()


def _parse_check_cmd(raw_cmd: str) -> list[str]:
    clean = (raw_cmd or "").strip()
    if not clean:
        raise ReviewError("check_cmd cannot be empty")
    tokens = _split_windows_cmd(clean) if os.name == "nt" else shlex.split(clean, posix=True)
    argv = [t for t in tokens if t]
    if not argv:
        raise ReviewError("check_cmd cannot be empty")
    return argv


def _matches_config_fact(row: sqlite3.Row, anchors: list[dict], roots: list[str]) -> bool:
    """Reconstruct an exact, non-string scalar fact from the live file without executing code."""
    if row["kind"] != "fact" or row["why"] or len(anchors) != 1:
        return False
    anchor = anchors[0]
    if anchor["anchor_kind"] != "config_key" or not anchor["selector"]:
        return False
    status, _, target = invalidation._resolve_safe_anchor_target(anchor, roots)
    if status != "ok" or target is None:
        return False
    rel = anchor["rel_path"]
    selector = anchor["selector"]
    analyzer = ANC.ConfigKeyAnalyzer()
    parsed = ANC.VerificationCache().parse_file(target, rel, analyzer)
    snapshot = analyzer.extract(parsed, tuple(selector))
    if snapshot.status != "ok" or snapshot.sig_hash != anchor["sig_hash"]:
        return False
    value = parsed.payload
    for segment in selector:
        value = value[segment]
    if value is not None and not isinstance(value, (bool, int, float)):
        return False
    return row["text"] == f"{rel}#{ANC.format_selector_display(selector)} = {json.dumps(value)}"


def _evaluate_auto_verify_draft(
    con: sqlite3.Connection,
    row: sqlite3.Row,
    *,
    project_roots: dict[str, list[str]],
    ts: str,
) -> tuple[bool, str]:
    """Check the provenance gates and the claim itself before promotion."""
    eid = row["id"]
    proj = row["project"]

    # Gate 1: strict origin & IFC whitelist (never auto-promote agent_inferred, external_doc, or preferences).
    if row["origin"] != "tool_verified":
        return False, "origin_not_tool_verified"
    if row["kind"] == "preference":
        return False, "preference_requires_owner"
    if row["valid_until"] is not None and row["valid_until"] < ts:
        return False, "expired"
    if row["valid_from"] and row["valid_from"] > ts:
        return False, "not_yet_valid"
    untrusted_src = con.execute(
        "SELECT 1 FROM entry_sources WHERE entry_id = ? AND origin NOT IN ('tool_verified', 'user_stated') LIMIT 1",
        (eid,),
    ).fetchone()
    if untrusted_src is not None:
        return False, "untrusted_source_origin"
    if store.evaluate_entry_ifc_ro(con, eid)["effective_taint_mask"] != store.TAINT_CLEAN:
        return False, "ifc_tainted"

    # Gate 2: >=1 live-verified non-drifted anchor + valid confirmed depends_on closure.
    anchors, _, _ = store._fetch_entry_anchors_ro(con, eid)
    if not anchors:
        return False, "no_anchors"
    drift_reason = invalidation._first_anchor_drift(anchors, project_roots, proj)
    if drift_reason is not None:
        return False, f"anchor_drift:{drift_reason}"
    try:
        _check_dependencies_valid_tx(con, eid, ts=ts, action_label="auto-verify")
    except ReviewError:
        return False, "dependency_invalid"

    # Gate 3: exclude retractions, outgoing contradictions, and contested drafts.
    conflict_out = con.execute(
        "SELECT 1 FROM entry_links WHERE from_id = ? AND rel_type IN ('retracts', 'contradicts') LIMIT 1",
        (eid,),
    ).fetchone()
    if conflict_out is not None:
        return False, "conflict_or_retract_link"
    conflict_in = con.execute(
        "SELECT 1 FROM entry_links l "
        "JOIN entries c ON c.id = l.from_id "
        "WHERE l.to_id = ? AND l.rel_type IN ('retracts', 'contradicts') "
        "AND c.state IN ('draft', 'confirmed') "
        "AND NOT (c.state = 'draft' AND c.origin = 'external_doc') LIMIT 1",
        (eid,),
    ).fetchone()
    if conflict_in is not None:
        return False, "contested_by_other"

    # Gate 4: never auto-supersede a user_stated belief (via named slot or explicit supersedes).
    target_ids: list[str] = []
    slot_sup, _ = store._find_active_named_slot_priors(
        con,
        project=proj,
        kind=row["kind"],
        name=row["name"],
        exclude_id=eid,
    )
    target_ids.extend(slot_sup)
    for lk in con.execute(
        "SELECT to_id FROM entry_links WHERE from_id = ? AND rel_type = 'supersedes'",
        (eid,),
    ).fetchall():
        target_ids.append(lk["to_id"])
    for tid in dict.fromkeys(target_ids):
        trow = con.execute("SELECT state, origin FROM entries WHERE id = ?", (tid,)).fetchone()
        if trow is not None and trow["state"] in ("confirmed", "stale") and trow["origin"] == "user_stated":
            return False, "would_supersede_user_stated"

    # A current anchor or a successful project-wide check alone cannot establish a claim.
    if target_ids:
        return False, "replacement_requires_owner"
    if not _matches_config_fact(row, anchors, project_roots.get(proj, [])):
        return False, "claim_requires_owner"
    if con.execute(
        "SELECT 1 FROM entry_sources WHERE entry_id = ? AND excerpt != '' AND excerpt != ? LIMIT 1",
        (eid, row["text"]),
    ).fetchone():
        return False, "excerpt_requires_owner"
    return True, "ok"


def auto_verify_drafts(
    root: Path | str | None,
    *,
    project: str | None,
    check_cmd: str | None = None,
    run: bool = False,
    timeout_sec: int = 60,
) -> dict:
    """Deterministic whitelist pre-review for strictly anchored `tool_verified` drafts.

    Dry-run by default (`run=False`). Requires all of the following:
      1. `origin == 'tool_verified'` and unexpired;
      2. >= 1 live-verified non-drifted anchor and valid `depends_on` closure;
      3. No `retracts`/`contradicts` links or non-`external_doc` challenges;
      4. No replacement of existing entries.
      5. The claim and any excerpts exactly match a live numeric, boolean or null configuration fact.
    Confirmed entries are audited with `reviewed_by = 'verifier'`.
    Optional `--check-cmd` is parsed with `shell=False` strictly from the explicit CLI argument.
    """
    if not isinstance(project, str) or not project.strip():
        raise ReviewSafetyError("--auto-verify requires explicit --project <id>")
    proj = project.strip()

    data_root = Path(root or store.default_data_root())
    db = store.db_path(data_root)
    if not db.is_file():
        raise ReviewError(f"entries.db is not initialized under {data_root}")

    ts = ES.now_utc()
    con_ro = store._connect_ro(db)
    try:
        with store._ro_snapshot(con_ro):
            proj_row = con_ro.execute(
                "SELECT repo_roots_json FROM projects WHERE project_id = ?",
                (proj,),
            ).fetchone()
            if proj_row is None:
                raise ReviewError(f"unknown project: {proj!r}")
            proj_roots_list = json.loads(proj_row["repo_roots_json"])
    finally:
        con_ro.close()

    check_cmd_passed: bool | None = None
    check_cmd_result: dict | None = None
    if check_cmd is not None:
        argv = _parse_check_cmd(check_cmd)
        if not proj_roots_list:
            raise ReviewError(f"project {proj!r} has no registered repository root for --check-cmd")
        repo_dir = Path(proj_roots_list[0])
        if not repo_dir.is_dir():
            raise ReviewError(f"project repository root does not exist: {repo_dir}")
        try:
            proc = subprocess.run(
                argv,
                cwd=str(repo_dir),
                shell=False,
                capture_output=True,
                text=True,
                timeout=max(1, int(timeout_sec)),
            )
            rc = proc.returncode
            stderr_tail = (proc.stderr or "").strip()[-400:]
            stdout_tail = (proc.stdout or "").strip()[-400:]
            check_cmd_passed = rc == 0
            check_cmd_result = {
                "command": argv,
                "cwd": str(repo_dir),
                "returncode": rc,
                "passed": check_cmd_passed,
                "stdout_tail": stdout_tail,
                "stderr_tail": stderr_tail,
            }
        except (OSError, subprocess.TimeoutExpired) as exc:
            check_cmd_passed = False
            check_cmd_result = {
                "command": argv,
                "cwd": str(repo_dir),
                "returncode": -1,
                "passed": False,
                "error": str(exc),
            }

    if check_cmd_passed is False:
        return {
            "dry_run": not run,
            "project": proj,
            "check_cmd_passed": False,
            "check_cmd_result": check_cmd_result,
            "scanned": 0,
            "eligible": [],
            "verified": [],
            "skipped": [],
            "results": [],
            "timestamp": ts,
        }

    eligible_ids: list[str] = []
    verified_ids: list[str] = []
    skipped_items: list[dict] = []
    results: list[dict] = []
    scanned = 0

    if not run:
        con_ro = store._connect_ro(db)
        try:
            with store._ro_snapshot(con_ro):
                project_roots = {
                    r["project_id"]: json.loads(r["repo_roots_json"])
                    for r in con_ro.execute("SELECT project_id, repo_roots_json FROM projects").fetchall()
                }
                draft_rows = con_ro.execute(
                    "SELECT * FROM entries WHERE state = 'draft' AND project = ? "
                    "ORDER BY recorded_at ASC, id ASC",
                    (proj,),
                ).fetchall()
                scanned = len(draft_rows)
                for row in draft_rows:
                    ok, reason = _evaluate_auto_verify_draft(
                        con_ro, row, project_roots=project_roots, ts=ts
                    )
                    if ok:
                        eligible_ids.append(row["id"])
                    else:
                        skipped_items.append({"id": row["id"], "reason": reason})
        finally:
            con_ro.close()
        return {
            "dry_run": True,
            "project": proj,
            "check_cmd_passed": check_cmd_passed,
            "check_cmd_result": check_cmd_result,
            "scanned": scanned,
            "eligible": eligible_ids,
            "verified": [],
            "skipped": skipped_items,
            "results": [],
            "timestamp": ts,
        }

    with store.write_lock(data_root):
        con = store._connect_rw(db)
        try:
            store._ensure_schema(con)
            con.execute("BEGIN IMMEDIATE")
            project_roots = {
                r["project_id"]: json.loads(r["repo_roots_json"])
                for r in con.execute("SELECT project_id, repo_roots_json FROM projects").fetchall()
            }
            draft_rows = con.execute(
                "SELECT * FROM entries WHERE state = 'draft' AND project = ? "
                "ORDER BY recorded_at ASC, id ASC",
                (proj,),
            ).fetchall()
            scanned = len(draft_rows)
            for row in draft_rows:
                ok, reason = _evaluate_auto_verify_draft(
                    con, row, project_roots=project_roots, ts=ts
                )
                if ok:
                    eligible_ids.append(row["id"])
                    res_item = store.confirm_entry_tx(con, row["id"], reviewer="verifier", ts=ts)
                    verified_ids.append(row["id"])
                    results.append(res_item)
                else:
                    skipped_items.append({"id": row["id"], "reason": reason})
            con.execute("COMMIT")
        except Exception:
            try:
                con.execute("ROLLBACK")
            except sqlite3.DatabaseError:
                pass
            raise
        finally:
            con.close()

    if verified_ids:
        from lydite import vector_plugin

        if vector_plugin.should_auto_sync(data_root):
            try:
                emb_sync = vector_plugin.sync_embeddings(data_root, project=proj)
                if emb_sync.get("errors"):
                    sys.stderr.write(
                        f"[lydite] embedding sync error ({emb_sync.get('error_message', 'unknown')}); "
                        "continuing with FTS5\n"
                    )
            except Exception as exc:
                sys.stderr.write(
                    f"[lydite] embedding sync error ({exc}); continuing with FTS5\n"
                )

    return {
        "dry_run": False,
        "project": proj,
        "check_cmd_passed": check_cmd_passed,
        "check_cmd_result": check_cmd_result,
        "scanned": scanned,
        "eligible": eligible_ids,
        "verified": verified_ids,
        "skipped": skipped_items,
        "results": results,
        "timestamp": ts,
    }


def _read_single_choice(prompt: str, *, input_fn=None, output=None) -> str:
    out = output or sys.stdout
    if input_fn is not None:
        out.write(prompt)
        out.flush()
        try:
            raw = input_fn()
        except EOFError:
            return "q"
        return str(raw or "").strip().lower()[:1]

    if not sys.stdin.isatty():
        out.write(prompt)
        out.flush()
        line = sys.stdin.readline()
        if not line:
            return "q"
        return line.strip().lower()[:1]

    out.write(prompt)
    out.flush()
    try:
        if os.name == "nt":
            import msvcrt

            ch = msvcrt.getwch()
        else:
            import termios
            import tty

            fd = sys.stdin.fileno()
            old_settings = termios.tcgetattr(fd)
            try:
                tty.setraw(fd)
                ch = sys.stdin.read(1)
            finally:
                termios.tcsetattr(fd, termios.TCSADRAIN, old_settings)
    except Exception:
        line = sys.stdin.readline()
        return (line or "q").strip().lower()[:1]

    if ch in ("\x03", "\x04"):  # Ctrl+C / Ctrl+D
        out.write("\n")
        out.flush()
        return "q"
    disp = ch if ch.isprintable() else ""
    out.write(f"{disp}\n")
    out.flush()
    return ch.strip().lower()[:1]


def interactive_review(
    root: Path | str | None,
    *,
    project: str | None = None,
    kind: str | None = None,
    reviewer: str = "owner",
    input_fn=None,
    output=None,
) -> dict:
    """Single-keypress interactive terminal triage for pending `draft` and `stale` entries."""
    out = output or sys.stdout
    queue_info = list_review_queue(root, project=project, kind=kind)
    items = queue_info["items"]
    summary = {
        "total": len(items),
        "confirmed": [],
        "revalidated": [],
        "rejected": [],
        "skipped": [],
        "errors": [],
        "quit_early": False,
    }
    if not items:
        out.write("Review queue is empty.\n")
        return summary

    out.write(f"Interactive review ({len(items)} pending: draft={queue_info['draft']}, stale={queue_info['stale']})\n")
    for idx, item in enumerate(items, start=1):
        eid = item["id"]
        state = item["state"]
        ekind = item["kind"]
        origin = item["origin"]
        proj = item["project"]
        name_part = f" [{item['name']}]" if item.get("name") else ""
        stale_part = f" stale_reason={item['stale_reason']}" if state == "stale" and item.get("stale_reason") else ""
        out.write(f"\n[{idx}/{len(items)}] {eid} ({state} | {ekind} | {origin} | project={proj}{stale_part}){name_part}\n")
        out.write(f"  {item['text']}\n")
        if item.get("why"):
            out.write(f"  why: {item['why']}\n")
        anchors = item.get("anchors") or []
        if anchors:
            anc_str = ", ".join(f"{a['rel_path']} ({a['anchor_kind']})" for a in anchors)
            out.write(f"  anchors: {anc_str}\n")

        while True:
            if state == "draft":
                prompt = "  Action [y=confirm / n=reject / s=skip / q=quit]: "
                valid = ("y", "n", "s", "q", "")
            else:
                prompt = "  Action [v=revalidate / n=reject / s=skip / q=quit]: "
                valid = ("v", "n", "s", "q", "")
            choice = _read_single_choice(prompt, input_fn=input_fn, output=out)
            if choice in valid:
                break
            out.write("  Unrecognized key; please choose a listed option.\n")

        if choice == "q":
            summary["quit_early"] = True
            summary["skipped"].extend(rest["id"] for rest in items[idx - 1 :])
            break
        if choice in ("s", ""):
            summary["skipped"].append(eid)
            continue

        try:
            if choice == "y":
                apply_review_actions(root, confirm=[eid], reviewer=reviewer)
                summary["confirmed"].append(eid)
                out.write(f"  -> confirmed {eid}\n")
            elif choice == "v":
                apply_review_actions(root, revalidate=[eid], reviewer=reviewer)
                summary["revalidated"].append(eid)
                out.write(f"  -> revalidated {eid}\n")
            elif choice == "n":
                apply_review_actions(root, reject=[eid], reviewer=reviewer)
                summary["rejected"].append(eid)
                out.write(f"  -> rejected {eid}\n")
        except (ReviewError, ES.EntryValidationError, store.StoreError) as exc:
            summary["errors"].append({"id": eid, "error": str(exc)})
            out.write(f"  ! could not apply action on {eid}: {exc}\n")

    out.write(
        f"\nDone: confirmed={len(summary['confirmed'])}, "
        f"revalidated={len(summary['revalidated'])}, "
        f"rejected={len(summary['rejected'])}, "
        f"skipped={len(summary['skipped'])}\n"
    )
    return summary
