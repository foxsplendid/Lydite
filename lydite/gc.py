# -*- coding: utf-8 -*-
"""Trust-gated cold archival & guarded transcript pruning (`lyd gc`, P3.3)."""

from __future__ import annotations

import gzip
import json
import os
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path

from lydite import entry_schema as ES
from lydite import invalidation, store, transcripts

_ARCHIVABLE_STATES = ("rejected", "superseded", "stale")


def _parse_utc(ts: str) -> datetime:
    norm = ES.normalize_utc(ts)
    return datetime.fromisoformat(norm[:-1] + "+00:00")


def _candidate_ref_ts(
    row: dict,
    *,
    now_ts: str,
    override_state: str | None = None,
    override_reason: str | None = None,
    newly_marked_stale: bool = False,
) -> str:
    state = override_state or row["state"]
    reason = override_reason if override_reason is not None else (row.get("stale_reason") or "")
    if state == "rejected":
        return row.get("reviewed_at") or row["recorded_at"]
    if state == "superseded":
        return row.get("superseded_at") or row.get("reviewed_at") or row["recorded_at"]
    # state == 'stale' (covers all stale_reasons cleanly)
    if reason == "expired" and row.get("valid_until"):
        return row["valid_until"]
    if newly_marked_stale:
        # Newly drifted non-expired entries transition into stale at now_ts so the
        # owner gets a review/revalidate window before cold archival ages them out.
        return now_ts
    return max(
        row.get("last_used_at") or "",
        row.get("reviewed_at") or "",
        row["recorded_at"],
    )


def _is_aged(ref_ts: str, cutoff_ts: str, *, age_days: int) -> bool:
    if age_days == 0:
        return ref_ts <= cutoff_ts
    return ref_ts < cutoff_ts


def _archive_record_for_row(con: sqlite3.Connection, row: sqlite3.Row, archived_at: str) -> dict:
    full = store._row_to_entry(con, row, include_quarantined_excerpts=True)
    outcomes = [
        dict(r)
        for r in con.execute(
            "SELECT entry_id, session, outcome, recorded_at FROM outcome_events "
            "WHERE entry_id = ? ORDER BY session ASC",
            (full["id"],),
        ).fetchall()
    ]
    full["outcome_events"] = outcomes
    if store._has_table_ro(con, "skill_receipts"):
        receipts = [
            dict(r)
            for r in con.execute(
                "SELECT receipt_id, entry_id, project, candidate_sha256, task_id, episode_root, "
                "grounding_rev, workspace_tree_hash, verify_cmd_json, exit_code, taint_mask, "
                f"verifier_kind, recorded_at{store._receipt_attestation_columns(con)} FROM skill_receipts "
                "WHERE entry_id = ? ORDER BY receipt_id ASC",
                (full["id"],),
            ).fetchall()
        ]
        if receipts:
            full["skill_receipts"] = receipts
    return {
        "archive_version": "lydite-archive/1.0",
        "archived_at": archived_at,
        "entry": full,
    }


def _append_archive_gz(archive_path: Path, lines: list[str]) -> None:
    archive_path.parent.mkdir(parents=True, exist_ok=True)
    payload = ("\n".join(lines) + "\n").encode("utf-8")
    with archive_path.open("ab") as raw_f:
        with gzip.GzipFile(fileobj=raw_f, mode="wb") as gz:
            gz.write(payload)
        raw_f.flush()
        os.fsync(raw_f.fileno())


def run_gc(
    root: Path | str | None,
    *,
    age_days: int = 90,
    prune_transcripts: bool = False,
    transcript_days: int = 30,
    now: str | None = None,
    run: bool = False,
) -> dict:
    """Preview (default) or execute (`--run`) cold archival of aged non-active entries."""
    if isinstance(age_days, bool) or not isinstance(age_days, int) or age_days < 0:
        raise ES.EntryValidationError("age_days must be a non-negative integer")
    if isinstance(transcript_days, bool) or not isinstance(transcript_days, int) or transcript_days < 0:
        raise ES.EntryValidationError("transcript_days must be a non-negative integer")

    data_root = Path(root or store.default_data_root())
    db = store.db_path(data_root)
    now_ts = ES.normalize_utc(now) if now else ES.now_utc()
    cutoff_ts = ES._fmt_utc(_parse_utc(now_ts) - timedelta(days=age_days))

    if not db.is_file():
        tx_res = (
            transcripts.prune_transcripts(
                data_root, transcript_days=transcript_days, now=now_ts, run=run
            )
            if prune_transcripts
            else None
        )
        return {
            "dry_run": not run,
            "db_exists": False,
            "now": now_ts,
            "cutoff": cutoff_ts,
            "age_days": age_days,
            "pre_scan_newly_stale": 0,
            "candidates": 0,
            "archived": 0,
            "by_state": {"rejected": 0, "superseded": 0, "stale": 0},
            "archive_files": [],
            "tombstones_written": 0,
            "reclaimable_bytes": 0,
            "transcripts_pruning": tx_res,
        }

    if not run:
        pre_scan = invalidation.scan_and_mark_stale(data_root, now=now_ts, run=False)
        drifted_reasons = {item["id"]: item["stale_reason"] for item in pre_scan["newly_stale"]}
        by_state = {"rejected": 0, "superseded": 0, "stale": 0}
        reclaim_bytes = 0
        cand_count = 0

        con = store._connect_ro(db)
        try:
            with store._ro_snapshot(con):
                rows = con.execute(
                    "SELECT * FROM entries WHERE state IN ('rejected', 'superseded', 'stale', 'confirmed') "
                    "ORDER BY id ASC"
                ).fetchall()
                protected = store._draft_retractions_ro(con) | store._active_task_predecessors_ro(con)
                for row in rows:
                    rdict = dict(row)
                    eid = rdict["id"]
                    if rdict["state"] == "superseded" and eid in protected:
                        continue
                    if rdict["state"] == "confirmed":
                        if eid not in drifted_reasons:
                            continue
                        eff_state = "stale"
                        ref_ts = _candidate_ref_ts(
                            rdict,
                            now_ts=now_ts,
                            override_state="stale",
                            override_reason=drifted_reasons[eid],
                            newly_marked_stale=True,
                        )
                    else:
                        eff_state = rdict["state"]
                        ref_ts = _candidate_ref_ts(rdict, now_ts=now_ts)
                    if not _is_aged(ref_ts, cutoff_ts, age_days=age_days):
                        continue
                    cand_count += 1
                    by_state[eff_state] += 1
                    rec = _archive_record_for_row(con, row, now_ts)
                    reclaim_bytes += len(json.dumps(rec, ensure_ascii=False, separators=(",", ":")).encode("utf-8")) + 1
        finally:
            con.close()

        archive_target = data_root / "archives" / f"entries-{now_ts[:4]}.jsonl.gz"
        tx_res = (
            transcripts.prune_transcripts(
                data_root, transcript_days=transcript_days, now=now_ts, run=False
            )
            if prune_transcripts
            else None
        )
        return {
            "dry_run": True,
            "db_exists": True,
            "now": now_ts,
            "cutoff": cutoff_ts,
            "age_days": age_days,
            "pre_scan_newly_stale": len(pre_scan["newly_stale"]),
            "candidates": cand_count,
            "archived": 0,
            "by_state": by_state,
            "archive_files": [str(archive_target)] if cand_count else [],
            "tombstones_written": 0,
            "reclaimable_bytes": reclaim_bytes,
            "transcripts_pruning": tx_res,
        }

    # Live execution (--run) under single C1 writer lock
    with store.write_lock(data_root):
        con = store._connect_rw(db)
        try:
            store._ensure_schema(con)
            # 1. Pre-scan active confirmed entries -> persist newly stale before pruning
            con.execute("BEGIN IMMEDIATE")
            pre_scan = invalidation.scan_and_mark_stale_tx(con, now_ts=now_ts)
            con.execute("COMMIT")
            newly_stale_ids = {item["id"] for item in pre_scan["newly_stale"]}

            # 2. Collect aged non-active candidates & serialize complete records FIRST
            con.execute("BEGIN")
            try:
                rows = con.execute(
                    "SELECT * FROM entries WHERE state IN ('rejected', 'superseded', 'stale') ORDER BY id ASC"
                ).fetchall()
                to_archive: list[tuple[dict, str]] = []
                by_state = {"rejected": 0, "superseded": 0, "stale": 0}
                protected = store._draft_retractions_ro(con) | store._active_task_predecessors_ro(con)
                for row in rows:
                    rdict = dict(row)
                    if rdict["state"] == "superseded" and rdict["id"] in protected:
                        continue
                    ref_ts = _candidate_ref_ts(
                        rdict,
                        now_ts=now_ts,
                        newly_marked_stale=(rdict["id"] in newly_stale_ids),
                    )
                    if not _is_aged(ref_ts, cutoff_ts, age_days=age_days):
                        continue
                    rec = _archive_record_for_row(con, row, now_ts)
                    line = json.dumps(rec, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
                    to_archive.append((rdict, line))
                    by_state[rdict["state"]] += 1
            finally:
                if con.in_transaction:
                    con.execute("ROLLBACK")

            archive_files: list[str] = []
            tombstones_written = 0
            reclaim_bytes = sum(len(line.encode("utf-8")) + 1 for _, line in to_archive)

            if to_archive:
                archive_path = data_root / "archives" / f"entries-{now_ts[:4]}.jsonl.gz"
                _append_archive_gz(archive_path, [line for _, line in to_archive])
                archive_files.append(str(archive_path))

                # 3. Precompute full transitive IFC taint BEFORE deleting any rows/links, then write tombstones + delete atomically
                con.execute("BEGIN IMMEDIATE")
                pre_delete_taints = {
                    rdict["id"]: int(store.evaluate_entry_ifc_ro(con, rdict["id"])["effective_taint_mask"])
                    for rdict, _ in to_archive
                }
                for rdict, _ in to_archive:
                    eff_tomb_tm = pre_delete_taints[rdict["id"]] | store.taint_for_origin(rdict["origin"])
                    # Keep only the guard keys before entry_sources is cascade-deleted.
                    for src in con.execute(
                        "SELECT agent, session, origin, taint_mask FROM entry_sources "
                        "WHERE entry_id = ? AND session != ''", (rdict["id"],),
                    ):
                        if transcripts._requires_quarantine(
                            rdict["state"], rdict["origin"], src["origin"], src["taint_mask"]
                        ):
                            con.execute(
                                "INSERT OR IGNORE INTO session_quarantine(agent, session) VALUES (?, ?)",
                                (src["agent"], src["session"]),
                            )
                    con.execute(
                        "INSERT INTO tombstones(id, kind, origin, final_state, archived_at, taint_mask) "
                        "VALUES (?, ?, ?, ?, ?, ?) "
                        "ON CONFLICT(id) DO UPDATE SET "
                        "kind = excluded.kind, "
                        "origin = excluded.origin, "
                        "final_state = CASE WHEN tombstones.final_state = 'rejected' THEN 'rejected' ELSE excluded.final_state END, "
                        "archived_at = excluded.archived_at, "
                        "taint_mask = (tombstones.taint_mask | excluded.taint_mask)",
                        (rdict["id"], rdict["kind"], rdict["origin"], rdict["state"], now_ts, eff_tomb_tm),
                    )
                    tombstones_written += 1
                    cur = con.execute(
                        "DELETE FROM entries WHERE id = ? AND state IN ('rejected', 'superseded', 'stale')",
                        (rdict["id"],),
                    )
                    if cur.rowcount != 1:
                        raise store.StoreError(f"failed deleting archived entry {rdict['id']}")
                con.execute("COMMIT")

            tx_res = (
                transcripts.prune_transcripts(
                    data_root,
                    transcript_days=transcript_days,
                    now=now_ts,
                    run=True,
                    _locked=True,
                )
                if prune_transcripts
                else None
            )

            return {
                "dry_run": False,
                "db_exists": True,
                "now": now_ts,
                "cutoff": cutoff_ts,
                "age_days": age_days,
                "pre_scan_newly_stale": len(pre_scan["newly_stale"]),
                "candidates": len(to_archive),
                "archived": len(to_archive),
                "by_state": by_state,
                "archive_files": archive_files,
                "tombstones_written": tombstones_written,
                "reclaimable_bytes": reclaim_bytes,
                "transcripts_pruning": tx_res,
            }
        except Exception:
            if con.in_transaction:
                try:
                    con.execute("ROLLBACK")
                except sqlite3.DatabaseError:
                    pass
            raise
        finally:
            con.close()
