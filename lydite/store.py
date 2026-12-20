# -*- coding: utf-8 -*-
"""Lydite SQLite memory kernel (`entries.db`) and C1 writer lock."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import random
import re
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
import unicodedata
from collections import deque
from datetime import date
from pathlib import Path, PurePosixPath

from lydite import entry_schema as ES
from lydite import redact
from lydite import lockfile, queue

_FILE_ATTRIBUTE_REPARSE_POINT = 0x0400

# Monotonic Information-Flow Control (IFC) bitmask lattice (M3)
TAINT_CLEAN = 0
TAINT_UNVERIFIED_INFERRED = 1
TAINT_EXTERNAL_UNTRUSTED = 2
TAINT_LEGACY_UNATTESTED = 4
ALL_TAINT_BITS = TAINT_UNVERIFIED_INFERRED | TAINT_EXTERNAL_UNTRUSTED | TAINT_LEGACY_UNATTESTED


def taint_for_origin(origin: str) -> int:
    """Map an entry or source `origin` label onto its baseline IFC taint bitmask."""
    if origin in ("user_stated", "tool_verified"):
        return TAINT_CLEAN
    if origin == "agent_inferred":
        return TAINT_UNVERIFIED_INFERRED
    if origin == "external_doc":
        return TAINT_EXTERNAL_UNTRUSTED
    return TAINT_EXTERNAL_UNTRUSTED | TAINT_LEGACY_UNATTESTED


def format_taint_labels(mask: int) -> list[str]:
    """Render an integer IFC taint bitmask into deterministic human-readable labels."""
    val = int(mask or 0)
    if val == TAINT_CLEAN:
        return ["CLEAN"]
    labels: list[str] = []
    if val & TAINT_UNVERIFIED_INFERRED:
        labels.append("UNVERIFIED_INFERRED")
    if val & TAINT_EXTERNAL_UNTRUSTED:
        labels.append("EXTERNAL_UNTRUSTED")
    if val & TAINT_LEGACY_UNATTESTED:
        labels.append("LEGACY_UNATTESTED")
    return labels or [f"TAINT_{val}"]


_SESSION_QUARANTINE_SQL = """
CREATE TABLE IF NOT EXISTS session_quarantine (
    agent TEXT NOT NULL,
    session TEXT NOT NULL,
    PRIMARY KEY (agent, session)
)
"""

_SCHEMA_SQL = _SESSION_QUARANTINE_SQL + """;
CREATE TABLE IF NOT EXISTS meta (
    k TEXT PRIMARY KEY,
    v TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS projects (
    project_id TEXT PRIMARY KEY,
    title TEXT NOT NULL DEFAULT '',
    repo_roots_json TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS entries (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    name TEXT NOT NULL DEFAULT '',
    text TEXT NOT NULL,
    why TEXT NOT NULL DEFAULT '',
    project TEXT NOT NULL DEFAULT '',
    state TEXT NOT NULL,
    origin TEXT NOT NULL,
    valid_from TEXT NOT NULL,
    valid_until TEXT,
    recorded_at TEXT NOT NULL,
    event_time TEXT NOT NULL DEFAULT '',
    superseded_at TEXT,
    reviewed_at TEXT NOT NULL DEFAULT '',
    reviewed_by TEXT NOT NULL DEFAULT '',
    stale_reason TEXT NOT NULL DEFAULT '',
    payload_json TEXT,
    used_count INTEGER NOT NULL DEFAULT 0,
    helped_count INTEGER NOT NULL DEFAULT 0,
    failed_count INTEGER NOT NULL DEFAULT 0,
    last_used_at TEXT,
    active_grounding_rev INTEGER NOT NULL DEFAULT 0,
    intrinsic_taint_mask INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_entries_project_state ON entries(project, state);
CREATE INDEX IF NOT EXISTS idx_entries_state_kind ON entries(state, kind);
CREATE INDEX IF NOT EXISTS idx_entries_event_time ON entries(project, state, event_time);
CREATE UNIQUE INDEX IF NOT EXISTS idx_entries_active_state
    ON entries(project, name) WHERE kind = 'state' AND state IN ('confirmed', 'stale');
CREATE UNIQUE INDEX IF NOT EXISTS idx_entries_active_named_slot
    ON entries(project, kind, name)
    WHERE kind IN ('state', 'fact', 'preference') AND name != '' AND state IN ('confirmed', 'stale');
CREATE TABLE IF NOT EXISTS entry_sources (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    entry_id TEXT NOT NULL REFERENCES entries(id) ON DELETE CASCADE,
    agent TEXT NOT NULL,
    session TEXT NOT NULL,
    ref TEXT NOT NULL DEFAULT '',
    origin TEXT NOT NULL,
    proposed_at TEXT NOT NULL,
    content_sha256 TEXT NOT NULL,
    excerpt TEXT NOT NULL DEFAULT '',
    taint_mask INTEGER NOT NULL DEFAULT 0,
    UNIQUE(entry_id, agent, session, ref, origin, content_sha256)
);
CREATE TABLE IF NOT EXISTS entry_links (
    from_id TEXT NOT NULL REFERENCES entries(id) ON DELETE CASCADE,
    to_id TEXT NOT NULL,
    rel_type TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (from_id, to_id, rel_type)
);
CREATE INDEX IF NOT EXISTS idx_entry_links_to ON entry_links(to_id, rel_type);
CREATE TABLE IF NOT EXISTS entry_anchors (
    entry_id TEXT NOT NULL REFERENCES entries(id) ON DELETE CASCADE,
    grounding_rev INTEGER NOT NULL DEFAULT 1,
    repo_root TEXT NOT NULL,
    rel_path TEXT NOT NULL,
    anchor_kind TEXT NOT NULL,
    selector_json TEXT NOT NULL DEFAULT '[]',
    anchor_hash TEXT NOT NULL DEFAULT '',
    commit_sha TEXT NOT NULL DEFAULT '',
    verified_at TEXT NOT NULL,
    analyzer_id TEXT NOT NULL DEFAULT '',
    analyzer_version TEXT NOT NULL DEFAULT '',
    file_sha256 TEXT NOT NULL DEFAULT '',
    sig_hash TEXT NOT NULL DEFAULT '',
    body_hash TEXT NOT NULL DEFAULT '',
    signature_json TEXT NOT NULL DEFAULT '',
    evidence_ref TEXT NOT NULL DEFAULT '',
    taint_mask INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (entry_id, grounding_rev, repo_root, rel_path, anchor_kind, selector_json)
);
CREATE INDEX IF NOT EXISTS idx_entry_anchors_entry_rev ON entry_anchors(entry_id, grounding_rev DESC);
CREATE TABLE IF NOT EXISTS tombstones (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    origin TEXT NOT NULL,
    final_state TEXT NOT NULL,
    archived_at TEXT NOT NULL,
    taint_mask INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS outcome_events (
    entry_id TEXT NOT NULL REFERENCES entries(id) ON DELETE CASCADE,
    session TEXT NOT NULL,
    outcome TEXT NOT NULL,
    recorded_at TEXT NOT NULL,
    PRIMARY KEY (entry_id, session)
);
CREATE TABLE IF NOT EXISTS entry_embeddings (
    entry_id TEXT NOT NULL REFERENCES entries(id) ON DELETE CASCADE,
    model TEXT NOT NULL,
    dim INTEGER NOT NULL,
    content_sha256 TEXT NOT NULL,
    vector_blob BLOB NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (entry_id, model)
);
CREATE INDEX IF NOT EXISTS idx_entry_embeddings_model ON entry_embeddings(model);
CREATE TABLE IF NOT EXISTS entry_tags (
    entry_id TEXT NOT NULL REFERENCES entries(id) ON DELETE CASCADE,
    tag TEXT NOT NULL,
    PRIMARY KEY (entry_id, tag)
);
CREATE INDEX IF NOT EXISTS idx_entry_tags_tag ON entry_tags(tag);
CREATE TABLE IF NOT EXISTS fold_checkpoints (
    fold_key TEXT PRIMARY KEY,
    project TEXT NOT NULL,
    task_id TEXT NOT NULL,
    boundary_kind TEXT NOT NULL,
    payload_sha256 TEXT NOT NULL,
    episode_id TEXT NOT NULL,
    agent TEXT NOT NULL DEFAULT '',
    session_id TEXT NOT NULL DEFAULT '',
    summary TEXT NOT NULL DEFAULT '',
    active_frontier_json TEXT NOT NULL DEFAULT '[]',
    proposed_entry_ids_json TEXT NOT NULL DEFAULT '[]',
    dead_end_ids_json TEXT NOT NULL DEFAULT '[]',
    status TEXT NOT NULL DEFAULT 'ACTIVE',
    created_at TEXT NOT NULL,
    resolved_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_fold_checkpoints_proj_task
    ON fold_checkpoints(project, task_id, status, created_at DESC);
CREATE TABLE IF NOT EXISTS dead_ends (
    dead_end_id TEXT PRIMARY KEY,
    project TEXT NOT NULL,
    task_id TEXT NOT NULL,
    hypothesis_key TEXT NOT NULL,
    hypothesis TEXT NOT NULL,
    failure_evidence TEXT NOT NULL,
    episode_id TEXT NOT NULL DEFAULT '',
    agent TEXT NOT NULL DEFAULT '',
    session_id TEXT NOT NULL DEFAULT '',
    origin TEXT NOT NULL DEFAULT 'tool_verified',
    status TEXT NOT NULL DEFAULT 'ACTIVE',
    anchors_json TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(project, task_id, hypothesis_key)
);
CREATE INDEX IF NOT EXISTS idx_dead_ends_proj_status
    ON dead_ends(project, status, task_id, updated_at DESC);
CREATE TABLE IF NOT EXISTS skill_receipts (
    receipt_id TEXT PRIMARY KEY,
    entry_id TEXT NOT NULL REFERENCES entries(id) ON DELETE CASCADE,
    project TEXT NOT NULL,
    candidate_sha256 TEXT NOT NULL,
    task_id TEXT NOT NULL,
    episode_root TEXT NOT NULL,
    grounding_rev INTEGER NOT NULL DEFAULT 1,
    workspace_tree_hash TEXT NOT NULL,
    verify_cmd_json TEXT NOT NULL,
    exit_code INTEGER NOT NULL,
    taint_mask INTEGER NOT NULL DEFAULT 0,
    verifier_kind TEXT NOT NULL DEFAULT 'cli_runner',
    recorded_at TEXT NOT NULL,
    attestation_mac TEXT NOT NULL DEFAULT '',
    witness_sha256 TEXT NOT NULL DEFAULT '',
    UNIQUE(entry_id, candidate_sha256, task_id, episode_root)
);
CREATE INDEX IF NOT EXISTS idx_skill_receipts_entry_sha
    ON skill_receipts(entry_id, candidate_sha256, grounding_rev);
"""

_TRIGGER_STATEMENTS = (
    """
    CREATE TRIGGER IF NOT EXISTS entries_ai AFTER INSERT ON entries
    WHEN NEW.state IN ('draft', 'confirmed', 'stale')
    BEGIN
        INSERT INTO entries_fts(entry_id, name, text, why, payload_text)
        VALUES (
            NEW.id,
            NEW.name,
            NEW.text,
            NEW.why,
            CASE WHEN NEW.payload_json IS NULL THEN ''
                 ELSE COALESCE(json_extract(NEW.payload_json, '$.trigger'), '') || char(10) ||
                      COALESCE((SELECT group_concat(value, char(10)) FROM json_each(NEW.payload_json, '$.steps')), '')
            END
        );
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS entries_ad AFTER DELETE ON entries
    BEGIN
        DELETE FROM entries_fts WHERE entry_id = OLD.id;
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS entries_au AFTER UPDATE OF name, text, why, payload_json, state ON entries
    BEGIN
        DELETE FROM entries_fts WHERE entry_id = OLD.id;
        INSERT INTO entries_fts(entry_id, name, text, why, payload_text)
        SELECT
            NEW.id,
            NEW.name,
            NEW.text,
            NEW.why,
            CASE WHEN NEW.payload_json IS NULL THEN ''
                 ELSE COALESCE(json_extract(NEW.payload_json, '$.trigger'), '') || char(10) ||
                      COALESCE((SELECT group_concat(value, char(10)) FROM json_each(NEW.payload_json, '$.steps')), '')
            END
        WHERE NEW.state IN ('draft', 'confirmed', 'stale');
    END
    """,
)


class StoreError(RuntimeError):
    """Raised when store initialization, locking, or invariant checks fail."""


class write_lock:
    """Context manager wrapping KernelLock with bounded jittered retry."""

    def __init__(self, root: Path | str, timeout: float = 5.0):
        self.root = Path(root)
        self.timeout = timeout
        self._inner = None

    def __enter__(self):
        lock_path = queue.lock_file(self.root)
        deadline = time.monotonic() + self.timeout
        empty_race_deadline = None
        while True:
            lock = lockfile.KernelLock(lock_path)
            try:
                lock.__enter__()
                self._inner = lock
                return self
            except lockfile.LockBusy as exc:
                if "unrecognized lock file header" in str(exc):
                    try:
                        is_empty = lock_path.exists() and lock_path.stat().st_size == 0
                    except OSError:
                        is_empty = False
                    if is_empty:
                        now = time.monotonic()
                        if empty_race_deadline is None:
                            empty_race_deadline = min(deadline, now + 0.3)
                        if now < empty_race_deadline:
                            time.sleep(random.uniform(0.01, 0.03))
                            continue
                    raise StoreError(str(exc)) from exc
                if time.monotonic() >= deadline:
                    raise StoreError(str(exc)) from exc
                time.sleep(random.uniform(0.015, 0.045))
            except lockfile.LockStateError as exc:
                raise StoreError(str(exc)) from exc

    def __exit__(self, *exc_info):
        if self._inner is not None:
            return self._inner.__exit__(*exc_info)
        return False


def default_data_root() -> Path:
    """Resolve `$LYDITE_HOME` or platform-standard user data root."""
    env = os.environ.get("LYDITE_HOME", "").strip()
    if env:
        return Path(env)
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA", "").strip()
        if base:
            return Path(base) / "Lydite"
        return Path.home() / "AppData" / "Local" / "Lydite"
    xdg = os.environ.get("XDG_DATA_HOME", "").strip()
    if xdg:
        return Path(xdg) / "lydite"
    return Path.home() / ".local" / "share" / "lydite"


def db_path(root: Path | str | None = None) -> Path:
    return Path(root or default_data_root()) / "entries.db"


def normalize_path(path: Path | str) -> str:
    """Platform-independent path key: forward slashes, casefold, preserve drive/root slash."""
    raw = str(path).strip().replace("\\", "/")
    if not raw:
        raise ES.EntryValidationError("path cannot be empty")
    posix = PurePosixPath(raw).as_posix()
    norm = posix.casefold().rstrip("/") or "/"
    if len(norm) == 2 and norm[0].isalpha() and norm[1] == ":":
        norm += "/"
    return norm


def canonical_repo_root(path: Path | str) -> Path:
    """Resolve canonical repository root across linked git worktrees."""
    resolved = Path(path).resolve()
    try:
        proc = subprocess.run(
            ["git", "-C", str(resolved), "rev-parse", "--path-format=absolute", "--git-common-dir"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=2.0,
        )
        if proc.returncode == 0:
            common = Path(proc.stdout.strip())
            if not common.is_absolute():
                common = (resolved / common).resolve()
            if common.name == ".git":
                return common.parent.resolve()
            top = subprocess.run(
                ["git", "-C", str(resolved), "rev-parse", "--show-toplevel"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=2.0,
            )
            if top.returncode == 0 and top.stdout.strip():
                return Path(top.stdout.strip()).resolve()
    except (OSError, subprocess.SubprocessError):
        pass
    return resolved


def _connect_rw(db: Path) -> sqlite3.Connection:
    con = sqlite3.connect(db, isolation_level=None)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA busy_timeout = 5000")
    con.execute("PRAGMA journal_mode = WAL")
    con.execute("PRAGMA foreign_keys = ON")
    con.create_function("LOWER", 1, lambda s: s.casefold() if isinstance(s, str) else s)
    return con


def _connect_ro(db: Path) -> sqlite3.Connection:
    uri = Path(db).resolve().as_uri() + "?mode=ro"
    con = sqlite3.connect(uri, uri=True)
    con.row_factory = sqlite3.Row
    try:
        con.execute("PRAGMA busy_timeout = 5000")
        con.execute("PRAGMA query_only = ON")
        con.create_function("LOWER", 1, lambda s: s.casefold() if isinstance(s, str) else s)
    except Exception:
        con.close()
        raise
    return con


@contextlib.contextmanager
def _ro_snapshot(con: sqlite3.Connection):
    """Hold a lock-free deferred read snapshot across multi-SELECT queries."""
    con.execute("BEGIN")
    try:
        yield con
    finally:
        if con.in_transaction:
            try:
                con.execute("ROLLBACK")
            except sqlite3.DatabaseError:
                pass


def _entry_sources_unique_includes_origin_ro(con: sqlite3.Connection) -> bool:
    for idx_row in con.execute("PRAGMA index_list(entry_sources)").fetchall():
        if not int(idx_row["unique"]):
            continue
        idx_name = idx_row["name"]
        cols = [r["name"] for r in con.execute(f"PRAGMA index_info({idx_name})").fetchall()]
        if cols == ["entry_id", "agent", "session", "ref", "origin", "content_sha256"]:
            return True
    return False


def _migrate_entry_anchors_v21_tx(con: sqlite3.Connection) -> None:
    """Idempotently migrate v0.1.0/M1/M2 tables to v2.1+M3 IFC inside a transaction."""
    cols = {r[1] for r in con.execute("PRAGMA table_info(entry_anchors)").fetchall()}
    recreated_v21_anchors = False
    if cols and not ("grounding_rev" in cols and "selector_json" in cols and "file_sha256" in cols):
        recreated_v21_anchors = True
        con.execute(
            """
            CREATE TABLE entry_anchors_v21 (
                entry_id TEXT NOT NULL REFERENCES entries(id) ON DELETE CASCADE,
                grounding_rev INTEGER NOT NULL DEFAULT 1,
                repo_root TEXT NOT NULL,
                rel_path TEXT NOT NULL,
                anchor_kind TEXT NOT NULL,
                selector_json TEXT NOT NULL DEFAULT '[]',
                anchor_hash TEXT NOT NULL DEFAULT '',
                commit_sha TEXT NOT NULL DEFAULT '',
                verified_at TEXT NOT NULL,
                analyzer_id TEXT NOT NULL DEFAULT '',
                analyzer_version TEXT NOT NULL DEFAULT '',
                file_sha256 TEXT NOT NULL DEFAULT '',
                sig_hash TEXT NOT NULL DEFAULT '',
                body_hash TEXT NOT NULL DEFAULT '',
                signature_json TEXT NOT NULL DEFAULT '',
                evidence_ref TEXT NOT NULL DEFAULT '',
                taint_mask INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (entry_id, grounding_rev, repo_root, rel_path, anchor_kind, selector_json)
            )
            """
        )
        con.execute(
            """
            INSERT INTO entry_anchors_v21(
                entry_id, grounding_rev, repo_root, rel_path, anchor_kind, selector_json,
                anchor_hash, commit_sha, verified_at
            )
            SELECT
                entry_id, 1, repo_root, rel_path, anchor_kind, '[]',
                anchor_hash, commit_sha, verified_at
            FROM entry_anchors
            """
        )
        con.execute("DROP TABLE entry_anchors")
        con.execute("ALTER TABLE entry_anchors_v21 RENAME TO entry_anchors")
        con.execute("CREATE INDEX IF NOT EXISTS idx_entry_anchors_entry_rev ON entry_anchors(entry_id, grounding_rev DESC)")
        cols = {r[1] for r in con.execute("PRAGMA table_info(entry_anchors)").fetchall()}

    entry_cols = {r[1] for r in con.execute("PRAGMA table_info(entries)").fetchall()}
    if entry_cols and "active_grounding_rev" not in entry_cols:
        con.execute("ALTER TABLE entries ADD COLUMN active_grounding_rev INTEGER NOT NULL DEFAULT 0")
        con.execute(
            "UPDATE entries SET active_grounding_rev = COALESCE("
            "(SELECT MAX(grounding_rev) FROM entry_anchors WHERE entry_anchors.entry_id = entries.id), 0)"
        )
    if entry_cols and "intrinsic_taint_mask" not in entry_cols:
        con.execute("ALTER TABLE entries ADD COLUMN intrinsic_taint_mask INTEGER NOT NULL DEFAULT 0")
        con.execute(
            "UPDATE entries SET intrinsic_taint_mask = CASE origin "
            "WHEN 'user_stated' THEN 0 "
            "WHEN 'tool_verified' THEN 0 "
            "WHEN 'agent_inferred' THEN 1 "
            "WHEN 'external_doc' THEN 2 "
            "ELSE 6 END"
        )

    tomb_cols = {r[1] for r in con.execute("PRAGMA table_info(tombstones)").fetchall()}
    if tomb_cols and "taint_mask" not in tomb_cols:
        con.execute("ALTER TABLE tombstones ADD COLUMN taint_mask INTEGER NOT NULL DEFAULT 0")
        con.execute(
            "UPDATE tombstones SET taint_mask = CASE origin "
            "WHEN 'user_stated' THEN 0 "
            "WHEN 'tool_verified' THEN 0 "
            "WHEN 'agent_inferred' THEN 1 "
            "WHEN 'external_doc' THEN 2 "
            "ELSE 6 END"
        )

    src_cols = {r[1] for r in con.execute("PRAGMA table_info(entry_sources)").fetchall()}
    if src_cols and ("taint_mask" not in src_cols or not _entry_sources_unique_includes_origin_ro(con)):
        has_src_tm = "taint_mask" in src_cols
        tm_expr = (
            "taint_mask"
            if has_src_tm
            else (
                "CASE origin WHEN 'user_stated' THEN 0 WHEN 'tool_verified' THEN 0 "
                "WHEN 'agent_inferred' THEN 1 WHEN 'external_doc' THEN 2 ELSE 6 END"
            )
        )
        con.execute(
            """
            CREATE TABLE entry_sources_v22 (
                seq INTEGER PRIMARY KEY AUTOINCREMENT,
                entry_id TEXT NOT NULL REFERENCES entries(id) ON DELETE CASCADE,
                agent TEXT NOT NULL,
                session TEXT NOT NULL,
                ref TEXT NOT NULL DEFAULT '',
                origin TEXT NOT NULL,
                proposed_at TEXT NOT NULL,
                content_sha256 TEXT NOT NULL,
                excerpt TEXT NOT NULL DEFAULT '',
                taint_mask INTEGER NOT NULL DEFAULT 0,
                UNIQUE(entry_id, agent, session, ref, origin, content_sha256)
            )
            """
        )
        con.execute(
            f"""
            INSERT INTO entry_sources_v22(
                seq, entry_id, agent, session, ref, origin, proposed_at, content_sha256, excerpt, taint_mask
            )
            SELECT
                seq, entry_id, agent, session, ref, origin, proposed_at, content_sha256, excerpt, {tm_expr}
            FROM entry_sources
            ORDER BY seq ASC
            """
        )
        con.execute("DROP TABLE entry_sources")
        con.execute("ALTER TABLE entry_sources_v22 RENAME TO entry_sources")

    need_anchor_taint_backfill = recreated_v21_anchors
    if cols and "taint_mask" not in cols:
        con.execute("ALTER TABLE entry_anchors ADD COLUMN taint_mask INTEGER NOT NULL DEFAULT 0")
        need_anchor_taint_backfill = True
    if need_anchor_taint_backfill:
        anchored_eids = [
            r["entry_id"]
            for r in con.execute("SELECT DISTINCT entry_id FROM entry_anchors").fetchall()
        ]
        for eid in anchored_eids:
            eff_mask = evaluate_entry_ifc_ro(con, eid)["effective_taint_mask"]
            if eff_mask != 0:
                con.execute(
                    "UPDATE entry_anchors SET taint_mask = ? WHERE entry_id = ?",
                    (eff_mask, eid),
                )

    con.execute(
        """
        CREATE TABLE IF NOT EXISTS fold_checkpoints (
            fold_key TEXT PRIMARY KEY,
            project TEXT NOT NULL,
            task_id TEXT NOT NULL,
            boundary_kind TEXT NOT NULL,
            payload_sha256 TEXT NOT NULL,
            episode_id TEXT NOT NULL,
            agent TEXT NOT NULL DEFAULT '',
            session_id TEXT NOT NULL DEFAULT '',
            summary TEXT NOT NULL DEFAULT '',
            active_frontier_json TEXT NOT NULL DEFAULT '[]',
            proposed_entry_ids_json TEXT NOT NULL DEFAULT '[]',
            dead_end_ids_json TEXT NOT NULL DEFAULT '[]',
            status TEXT NOT NULL DEFAULT 'ACTIVE',
            created_at TEXT NOT NULL,
            resolved_at TEXT
        )
        """
    )
    con.execute(
        "CREATE INDEX IF NOT EXISTS idx_fold_checkpoints_proj_task "
        "ON fold_checkpoints(project, task_id, status, created_at DESC)"
    )
    con.execute(
        """
        CREATE TABLE IF NOT EXISTS dead_ends (
            dead_end_id TEXT PRIMARY KEY,
            project TEXT NOT NULL,
            task_id TEXT NOT NULL,
            hypothesis_key TEXT NOT NULL,
            hypothesis TEXT NOT NULL,
            failure_evidence TEXT NOT NULL,
            episode_id TEXT NOT NULL DEFAULT '',
            agent TEXT NOT NULL DEFAULT '',
            session_id TEXT NOT NULL DEFAULT '',
            origin TEXT NOT NULL DEFAULT 'tool_verified',
            status TEXT NOT NULL DEFAULT 'ACTIVE',
            anchors_json TEXT NOT NULL DEFAULT '[]',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            UNIQUE(project, task_id, hypothesis_key)
        )
        """
    )
    con.execute(
        "CREATE INDEX IF NOT EXISTS idx_dead_ends_proj_status "
        "ON dead_ends(project, status, task_id, updated_at DESC)"
    )
    con.execute(
        """
        CREATE TABLE IF NOT EXISTS skill_receipts (
            receipt_id TEXT PRIMARY KEY,
            entry_id TEXT NOT NULL REFERENCES entries(id) ON DELETE CASCADE,
            project TEXT NOT NULL,
            candidate_sha256 TEXT NOT NULL,
            task_id TEXT NOT NULL,
            episode_root TEXT NOT NULL,
            grounding_rev INTEGER NOT NULL DEFAULT 1,
            workspace_tree_hash TEXT NOT NULL,
            verify_cmd_json TEXT NOT NULL,
            exit_code INTEGER NOT NULL,
            taint_mask INTEGER NOT NULL DEFAULT 0,
            verifier_kind TEXT NOT NULL DEFAULT 'cli_runner',
            recorded_at TEXT NOT NULL,
            attestation_mac TEXT NOT NULL DEFAULT '',
            witness_sha256 TEXT NOT NULL DEFAULT '',
            UNIQUE(entry_id, candidate_sha256, task_id, episode_root)
        )
        """
    )
    rcpt_cols = {r[1] for r in con.execute("PRAGMA table_info(skill_receipts)").fetchall()}
    if rcpt_cols and "attestation_mac" not in rcpt_cols:
        con.execute("ALTER TABLE skill_receipts ADD COLUMN attestation_mac TEXT NOT NULL DEFAULT ''")
    if rcpt_cols and "witness_sha256" not in rcpt_cols:
        con.execute("ALTER TABLE skill_receipts ADD COLUMN witness_sha256 TEXT NOT NULL DEFAULT ''")
    con.execute(
        "CREATE INDEX IF NOT EXISTS idx_skill_receipts_entry_sha "
        "ON skill_receipts(entry_id, candidate_sha256, grounding_rev)"
    )
    con.execute("INSERT OR REPLACE INTO meta(k, v) VALUES ('schema_version', ?)", (ES.SCHEMA_VERSION,))


def _ensure_schema(con: sqlite3.Connection) -> None:
    has_fts = (
        con.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='entries_fts'"
        ).fetchone()
        is not None
    )
    if has_fts:
        anc_cols = {r[1] for r in con.execute("PRAGMA table_info(entry_anchors)").fetchall()}
        entry_cols = {r[1] for r in con.execute("PRAGMA table_info(entries)").fetchall()}
        src_cols = {r[1] for r in con.execute("PRAGMA table_info(entry_sources)").fetchall()}
        tomb_cols = {r[1] for r in con.execute("PRAGMA table_info(tombstones)").fetchall()}
        has_fold = _has_table_ro(con, "fold_checkpoints") and _has_table_ro(con, "dead_ends")
        has_receipts = _has_table_ro(con, "skill_receipts")
        rcpt_cols = (
            {r[1] for r in con.execute("PRAGMA table_info(skill_receipts)").fetchall()}
            if has_receipts
            else set()
        )
        if (
            "grounding_rev" in anc_cols
            and "selector_json" in anc_cols
            and "file_sha256" in anc_cols
            and "taint_mask" in anc_cols
            and "active_grounding_rev" in entry_cols
            and "intrinsic_taint_mask" in entry_cols
            and "taint_mask" in src_cols
            and _entry_sources_unique_includes_origin_ro(con)
            and "taint_mask" in tomb_cols
            and has_fold
            and has_receipts
            and "attestation_mac" in rcpt_cols
            and "witness_sha256" in rcpt_cols
            and _has_table_ro(con, "session_quarantine")
        ):
            return
        con.execute("BEGIN IMMEDIATE")
        try:
            _migrate_entry_anchors_v21_tx(con)
            con.execute(_SESSION_QUARANTINE_SQL)
            con.execute("COMMIT")
        except Exception:
            try:
                con.execute("ROLLBACK")
            except sqlite3.DatabaseError:
                pass
            raise
        return

    con.execute("BEGIN IMMEDIATE")
    try:
        for stmt in _SCHEMA_SQL.split(";"):
            stmt = stmt.strip()
            if stmt:
                con.execute(stmt)
        try:
            con.execute(
                "CREATE VIRTUAL TABLE IF NOT EXISTS entries_fts USING fts5("
                "entry_id UNINDEXED, name, text, why, payload_text, tokenize='trigram')"
            )
        except sqlite3.OperationalError as exc:
            raise StoreError(
                "SQLite FTS5 'trigram' tokenizer is unavailable (requires SQLite >= 3.34)"
            ) from exc
        for trig in _TRIGGER_STATEMENTS:
            con.execute(trig)
        con.execute("INSERT OR IGNORE INTO meta(k, v) VALUES ('schema_version', ?)", (ES.SCHEMA_VERSION,))
        con.execute("INSERT OR IGNORE INTO meta(k, v) VALUES ('created_at', ?)", (ES.now_utc(),))
        con.execute("COMMIT")
    except Exception:
        try:
            con.execute("ROLLBACK")
        except sqlite3.DatabaseError:
            pass
        raise


def init_store(root: Path | str | None = None) -> Path:
    """Create `$LYDITE_HOME/entries.db` in WAL mode if needed and verify FTS5 trigram."""
    data_root = Path(root or default_data_root())
    data_root.mkdir(parents=True, exist_ok=True)
    db = db_path(data_root)
    with write_lock(data_root):
        con = _connect_rw(db)
        try:
            _ensure_schema(con)
        finally:
            con.close()
    return db


def _is_reparse_or_symlink(path: Path) -> bool:
    try:
        st = os.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError:
        return True
    if stat.S_ISLNK(st.st_mode):
        return True
    if os.name == "nt":
        return bool(getattr(st, "st_file_attributes", 0) & _FILE_ATTRIBUTE_REPARSE_POINT)
    return False


def compute_anchor_hash(path: Path, anchor_kind: str) -> str | None:
    """Pure-Python deterministic hash (LF-normalized git blob SHA-1 for text files)."""
    if not path.exists():
        return None
    if anchor_kind == "path_exists":
        return ""
    if not path.is_file():
        return None
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        return None
    if b"\x00" not in data:
        data = data.replace(b"\r\n", b"\n")
    header = f"blob {len(data)}\0".encode("ascii")
    return hashlib.sha1(header + data).hexdigest()


def _part_key(part: str) -> str:
    return part.casefold() if os.name == "nt" else part


_MACOS_SYSTEM_SYMLINKS = {
    "/var": ("private/var", "/private/var"),
    "/tmp": ("private/tmp", "/private/tmp"),
    "/etc": ("private/etc", "/private/etc"),
}


def _is_macos_system_symlink(path: Path) -> bool:
    """Return True only for macOS root-level OS aliases (/var, /tmp, /etc -> private/*)."""
    if sys.platform != "darwin":
        return False
    raw = os.fspath(path)
    expected = _MACOS_SYSTEM_SYMLINKS.get(raw)
    if expected is None:
        return False
    try:
        return os.readlink(raw) in expected
    except OSError:
        return False


def _normalize_macos_system_prefix(path: Path) -> Path:
    """Rewrite only a leading macOS system alias (/var, /tmp, /etc) to /private/*."""
    if sys.platform != "darwin":
        return path
    parts = path.parts
    if len(parts) >= 2 and parts[0] == "/" and f"/{parts[1]}" in _MACOS_SYSTEM_SYMLINKS:
        if _is_macos_system_symlink(Path("/") / parts[1]):
            return Path("/private", *parts[1:])
    return path


def _expand_windows_8dot3_no_reparse(path: Path) -> Path:
    """Expand Windows 8.3 short path segments (e.g. RUNNER~1) when no symlinks/reparse points exist."""
    if os.name != "nt" or "~" not in str(path):
        return path
    parts = path.parts
    if not parts:
        return path
    cur = Path(parts[0])
    idx = 1
    while idx < len(parts):
        nxt = cur / parts[idx]
        if _is_reparse_or_symlink(nxt):
            return path
        if not nxt.exists():
            break
        cur = nxt
        idx += 1
    try:
        resolved_prefix = cur.resolve(strict=True)
    except OSError:
        return path
    if idx < len(parts):
        return Path(resolved_prefix, *parts[idx:])
    return resolved_prefix


def _match_root_prefix(cand_path: Path, registered_roots: list[str]) -> tuple[Path, tuple[str, ...]] | None:
    """Return `(matched_root_base_in_cand, remaining_parts)` using path-part counts without string slicing."""
    cand_path = _expand_windows_8dot3_no_reparse(_normalize_macos_system_prefix(cand_path))
    cand_parts = cand_path.parts
    cand_keys = [_part_key(p) for p in cand_parts]
    best: tuple[int, Path, tuple[str, ...]] | None = None

    for raw_root in registered_roots:
        r_path = _normalize_macos_system_prefix(Path(raw_root))
        bases: list[Path] = [r_path]
        if r_path.exists():
            try:
                bases.append(r_path.resolve(strict=True))
            except OSError:
                pass
        for base in bases:
            base_parts = base.parts
            n = len(base_parts)
            if not base_parts or len(cand_parts) < n:
                continue
            if cand_keys[:n] == [_part_key(p) for p in base_parts]:
                matched_base = Path(*cand_parts[:n])
                rem = cand_parts[n:]
                if best is None or n > best[0]:
                    best = (n, matched_base, rem)
    if best is None:
        return None
    return best[1], best[2]


def _resolve_and_hash_anchor(con: sqlite3.Connection, project: str, anchor: dict) -> dict:
    if not project:
        raise ES.EntryValidationError("anchored entries require a non-empty project")
    row = con.execute("SELECT repo_roots_json FROM projects WHERE project_id = ?", (project,)).fetchone()
    if row is None:
        raise ES.EntryValidationError(f"unknown project for anchor: {project!r}")
    roots = json.loads(row["repo_roots_json"])
    if not roots:
        raise ES.EntryValidationError(f"project {project!r} has no registered repo_roots")

    raw_repo = anchor.get("repo_root") or ""
    if raw_repo:
        cand_repo = Path(raw_repo)
    elif len(roots) == 1:
        cand_repo = Path(roots[0])
    else:
        raise ES.EntryValidationError("anchor repo_root is required when project has multiple roots")

    if not cand_repo.is_absolute() or _is_unc_or_traversal_path(str(cand_repo)):
        raise ES.EntryValidationError("anchor repo_root must be a clean absolute path inside the project")

    matched = _match_root_prefix(cand_repo, roots)
    if matched is None:
        raise ES.EntryValidationError("anchor repo_root does not belong to the entry's project")
    matched_base, rem_parts = matched

    if _is_reparse_or_symlink(matched_base):
        raise ES.EntryValidationError("anchor repo_root must be a real non-symlink directory on disk")
    sub_cur = matched_base
    for part in rem_parts:
        sub_cur = sub_cur / part
        if _is_reparse_or_symlink(sub_cur):
            raise ES.EntryValidationError("anchor repo_root must not cross symlinks")

    try:
        repo_path = cand_repo.resolve(strict=True)
    except OSError as exc:
        raise ES.EntryValidationError("anchor repo_root must exist on disk") from exc

    norm_resolved = normalize_path(repo_path)
    if not any(
        norm_resolved == normalize_path(r)
        or norm_resolved.startswith(normalize_path(r).rstrip("/") + "/")
        or (Path(r).exists() and (
            norm_resolved == normalize_path(Path(r).resolve(strict=False))
            or norm_resolved.startswith(normalize_path(Path(r).resolve(strict=False)).rstrip("/") + "/")
        ))
        for r in roots
    ):
        raise ES.EntryValidationError("anchor repo_root escaped registered project root")

    if not repo_path.is_dir() or _is_reparse_or_symlink(cand_repo) or _is_reparse_or_symlink(repo_path):
        raise ES.EntryValidationError("anchor repo_root must be a real non-symlink directory on disk")

    rel_posix = ES.validate_rel_path(anchor["rel_path"])
    cur = repo_path
    for part in rel_posix.split("/"):
        cur = cur / part
        if _is_reparse_or_symlink(cur):
            raise ES.EntryValidationError(f"anchor path must not cross symlinks: {rel_posix!r}")
    resolved_target = cur.resolve()
    if not resolved_target.is_relative_to(repo_path):
        raise ES.EntryValidationError(f"anchor path escaped repo_root: {rel_posix!r}")

    if not cur.exists():
        raise ES.EntryValidationError(f"anchor target does not exist: {rel_posix!r}")
    kind = anchor["anchor_kind"]
    from lydite import anchors as ANC

    sel_tuple, selector_json = ANC.normalize_selector(
        anchor.get("selector") if "selector" in anchor else ANC.decode_selector_json(anchor.get("selector_json")),
        anchor_kind=kind,
    )
    if kind in ("file_blob", *ES.STRUCTURAL_ANCHOR_KINDS) and not cur.is_file():
        raise ES.EntryValidationError(f"{kind} anchor must point to a regular file: {rel_posix!r}")

    if kind in ES.STRUCTURAL_ANCHOR_KINDS:
        snap = ANC.extract_live_structural_snapshot(cur, rel_posix, kind, sel_tuple)
        if snap.status == "missing":
            raise ES.EntryValidationError(
                f"structural anchor target not found ({snap.reason}): {rel_posix}#{ANC.format_selector_display(sel_tuple)}"
            )
        if snap.status != "ok":
            raise ES.EntryValidationError(
                f"structural anchor cannot be uniquely resolved ({snap.reason}): "
                f"{rel_posix}#{ANC.format_selector_display(sel_tuple)}"
            )
        digest = hashlib.sha1(f"{snap.sig_hash}:{snap.body_hash}".encode("ascii")).hexdigest()
        return {
            "repo_root": repo_path.as_posix(),
            "rel_path": rel_posix,
            "anchor_kind": kind,
            "selector": list(sel_tuple),
            "selector_json": selector_json,
            "anchor_hash": digest,
            "commit_sha": anchor.get("commit_sha") or "",
            "verified_at": ES.now_utc(),
            "analyzer_id": snap.analyzer_id,
            "analyzer_version": snap.analyzer_version,
            "file_sha256": snap.file_sha256,
            "sig_hash": snap.sig_hash,
            "body_hash": snap.body_hash,
            "signature_json": snap.signature_json,
            "evidence_ref": anchor.get("evidence_ref") or "",
        }

    if kind == "file_blob":
        if not cur.is_file():
            raise ES.EntryValidationError(f"anchor target cannot be read: {rel_posix!r}")
        st, digest, file_sha = ANC.hash_file_blob_stream(cur)
        if st != "ok":
            raise ES.EntryValidationError(f"anchor target cannot be read: {rel_posix!r}")
    else:
        digest = compute_anchor_hash(cur, kind)
        if digest is None:
            raise ES.EntryValidationError(f"anchor target cannot be read: {rel_posix!r}")
        file_sha = ""

    return {
        "repo_root": repo_path.as_posix(),
        "rel_path": rel_posix,
        "anchor_kind": kind,
        "selector": [],
        "selector_json": "[]",
        "anchor_hash": digest,
        "commit_sha": anchor.get("commit_sha") or "",
        "verified_at": ES.now_utc(),
        "analyzer_id": "",
        "analyzer_version": "",
        "file_sha256": file_sha,
        "sig_hash": "",
        "body_hash": "",
        "signature_json": "",
        "evidence_ref": anchor.get("evidence_ref") or "",
    }


def _clean_project_id(project_id: object) -> str:
    if not isinstance(project_id, str):
        raise ES.EntryValidationError("project_id must be a string")
    if "\x00" in project_id or any(unicodedata.category(c) in ("Cc", "Cf") for c in project_id):
        raise ES.EntryValidationError("project_id contains control characters")
    pid = unicodedata.normalize("NFKC", project_id).strip()
    if not pid or len(pid) > 128:
        raise ES.EntryValidationError("project_id must be 1..128 characters")
    return pid


def _clean_project_title(title: object) -> str:
    if title is None:
        return ""
    if not isinstance(title, str):
        raise ES.EntryValidationError("title must be a string")
    if "\x00" in title or "\n" in title or "\r" in title or any(
        unicodedata.category(c) in ("Cc", "Cf") for c in title
    ):
        raise ES.EntryValidationError("title contains invalid control or newline characters")
    cleaned = unicodedata.normalize("NFKC", title).strip()
    if len(cleaned) > 200:
        raise ES.EntryValidationError("title exceeds 200 characters")
    return cleaned


def register_project(
    root: Path | str,
    project_id: str,
    repo_root: Path | str,
    *,
    title: str = "",
) -> dict:
    """Register or update a project's canonical repository root in `entries.db`."""
    data_root = Path(root)
    data_root.mkdir(parents=True, exist_ok=True)
    pid = _clean_project_id(project_id)
    explicit_title = _clean_project_title(title)
    canonical = canonical_repo_root(repo_root)
    default_title = _clean_project_title((canonical.name or pid)[:200]) if canonical.name else pid
    stored_root = canonical.as_posix()
    norm_root = normalize_path(canonical)
    ts = ES.now_utc()
    with write_lock(data_root):
        con = _connect_rw(db_path(data_root))
        try:
            _ensure_schema(con)
            con.execute("BEGIN IMMEDIATE")
            row = con.execute(
                "SELECT title, repo_roots_json FROM projects WHERE project_id = ?",
                (pid,),
            ).fetchone()
            if row is None:
                roots = [stored_root]
                eff_title = explicit_title or default_title or pid
                con.execute(
                    "INSERT INTO projects(project_id, title, repo_roots_json, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (pid, eff_title, json.dumps(roots), ts, ts),
                )
            else:
                roots = json.loads(row["repo_roots_json"])
                if not any(normalize_path(r) == norm_root for r in roots):
                    roots.append(stored_root)
                eff_title = explicit_title or row["title"] or default_title or pid
                con.execute(
                    "UPDATE projects SET title = ?, repo_roots_json = ?, updated_at = ? WHERE project_id = ?",
                    (eff_title, json.dumps(roots), ts, pid),
                )
            con.execute("COMMIT")
            return {"project_id": pid, "title": eff_title, "repo_roots": roots}
        except Exception:
            try:
                con.execute("ROLLBACK")
            except sqlite3.DatabaseError:
                pass
            raise
        finally:
            con.close()


def _has_linked_worktree_git_file(path: Path) -> bool:
    for cand in (path, *path.parents):
        git_entry = cand / ".git"
        if git_entry.is_file():
            return True
        if git_entry.is_dir():
            return False
    return False


def resolve_project(root: Path | str, cwd: Path | str) -> str | None:
    """Longest-prefix match from resolved `cwd` (and linked worktrees) to `projects.repo_roots_json`."""
    db = db_path(root)
    if not db.is_file() or not cwd or not str(cwd).strip():
        return None
    resolved_cwd = Path(cwd).resolve(strict=False)
    target = normalize_path(resolved_cwd)
    candidates = [target] + [normalize_path(p) for p in PurePosixPath(target).parents]
    con = None
    try:
        con = _connect_ro(db)
        with _ro_snapshot(con):
            rows = con.execute("SELECT project_id, repo_roots_json FROM projects").fetchall()
    except sqlite3.DatabaseError:
        return None
    finally:
        if con is not None:
            con.close()

    by_root: dict[str, object] = {}
    ambiguous = object()
    for r in rows:
        pid = r["project_id"]
        for root_key in json.loads(r["repo_roots_json"]):
            norm = normalize_path(root_key)
            if norm not in by_root:
                by_root[norm] = pid
            elif by_root[norm] != pid:
                by_root[norm] = ambiguous

    def _match_candidates(cands: list[str]) -> str | None:
        for cand in cands:
            if cand in by_root:
                val = by_root[cand]
                return None if val is ambiguous else str(val)
        return None

    direct = _match_candidates(candidates)
    if direct is not None:
        return direct
    if resolved_cwd.exists() and _has_linked_worktree_git_file(resolved_cwd):
        canon = normalize_path(canonical_repo_root(resolved_cwd))
        if canon != target:
            canon_cands = [canon] + [normalize_path(p) for p in PurePosixPath(canon).parents]
            return _match_candidates(canon_cands)
    return None


def _origin_for_rank(rank: int) -> str:
    for name, r in ES.ORIGIN_RANK.items():
        if r == rank:
            return name
    return "external_doc"


def _clamp_derived_origin(
    con: sqlite3.Connection,
    entry_id: str,
    origin: str,
    links: list[dict],
) -> tuple[str, bool]:
    parent_ids = [lk["to_id"] for lk in links if lk["rel_type"] == "derived_from"]
    existing_parents = [
        r["to_id"]
        for r in con.execute(
            "SELECT to_id FROM entry_links WHERE from_id = ? AND rel_type = 'derived_from'",
            (entry_id,),
        ).fetchall()
    ]
    all_parents = list(dict.fromkeys([*parent_ids, *existing_parents]))
    if not all_parents:
        return origin, False
    min_rank = ES.ORIGIN_RANK[origin]
    clamped = False
    for pid in all_parents:
        row = con.execute("SELECT origin FROM entries WHERE id = ?", (pid,)).fetchone()
        if row is None:
            row = con.execute("SELECT origin FROM tombstones WHERE id = ?", (pid,)).fetchone()
        parent_rank = ES.ORIGIN_RANK.get(row["origin"], 1) if row is not None else 1
        if parent_rank < min_rank:
            min_rank = parent_rank
            clamped = True
    if not clamped:
        return origin, False
    return _origin_for_rank(min_rank), True


def _intrinsic_node_ifc_ro(con: sqlite3.Connection, entry_id: str) -> dict:
    """Compute single-node IFC taint without traversing outgoing lineage links."""
    has_arev = _has_column_ro(con, "entries", "active_grounding_rev")
    has_itm = _has_column_ro(con, "entries", "intrinsic_taint_mask")
    arev_sel = ", active_grounding_rev" if has_arev else ", 0 AS active_grounding_rev"
    itm_sel = ", intrinsic_taint_mask" if has_itm else ", 0 AS intrinsic_taint_mask"
    row = con.execute(
        f"SELECT id, state, origin{arev_sel}{itm_sel} FROM entries WHERE id = ?",
        (entry_id,),
    ).fetchone()
    if row is None:
        has_tomb_tm = _has_column_ro(con, "tombstones", "taint_mask")
        tomb_tm_sel = ", taint_mask" if has_tomb_tm else ", 0 AS taint_mask"
        tomb = con.execute(
            f"SELECT id, origin, final_state{tomb_tm_sel} FROM tombstones WHERE id = ?",
            (entry_id,),
        ).fetchone()
        if tomb is None:
            mask = TAINT_EXTERNAL_UNTRUSTED | TAINT_LEGACY_UNATTESTED
            return {
                "exists": False,
                "is_tombstone": False,
                "origin": "missing",
                "intrinsic_taint_mask": mask,
                "has_clean_witness": False,
                "source_count": 0,
                "quarantined_source_count": 0,
            }
        mask = taint_for_origin(tomb["origin"]) | int(tomb["taint_mask"] or 0)
        return {
            "exists": False,
            "is_tombstone": True,
            "origin": tomb["origin"],
            "intrinsic_taint_mask": mask,
            "has_clean_witness": (mask == TAINT_CLEAN),
            "source_count": 0,
            "quarantined_source_count": 0,
        }

    row_origin = row["origin"]
    row_taint = taint_for_origin(row_origin) | int(row["intrinsic_taint_mask"] or 0)

    has_src_tm = _has_column_ro(con, "entry_sources", "taint_mask")
    if has_src_tm:
        src_rows = con.execute(
            "SELECT origin, taint_mask FROM entry_sources WHERE entry_id = ? ORDER BY seq ASC",
            (entry_id,),
        ).fetchall()
    else:
        src_rows = con.execute(
            "SELECT origin, 0 AS taint_mask FROM entry_sources WHERE entry_id = ? ORDER BY seq ASC",
            (entry_id,),
        ).fetchall()

    eff_src_taints = [
        (int(sr["taint_mask"] or 0) | taint_for_origin(sr["origin"]))
        for sr in src_rows
    ]
    has_clean_src = any(t == TAINT_CLEAN for t in eff_src_taints)
    if not eff_src_taints:
        witness_taint = TAINT_CLEAN
    elif has_clean_src:
        witness_taint = TAINT_CLEAN
    elif any((t & (TAINT_EXTERNAL_UNTRUSTED | TAINT_LEGACY_UNATTESTED)) == 0 for t in eff_src_taints):
        witness_taint = TAINT_UNVERIFIED_INFERRED
    else:
        witness_taint = TAINT_EXTERNAL_UNTRUSTED

    active_anc_taint = 0
    if _has_column_ro(con, "entry_anchors", "taint_mask"):
        active_rev = int(row["active_grounding_rev"] or 0) if "active_grounding_rev" in row.keys() else 0
        if active_rev > 0:
            arows = con.execute(
                "SELECT taint_mask FROM entry_anchors WHERE entry_id = ? AND grounding_rev = ?",
                (entry_id, active_rev),
            ).fetchall()
            for ar in arows:
                active_anc_taint |= int(ar["taint_mask"] or 0)

    intrinsic = row_taint | active_anc_taint | witness_taint
    quarantined_cnt = (
        sum(1 for t in eff_src_taints if (t & (TAINT_EXTERNAL_UNTRUSTED | TAINT_LEGACY_UNATTESTED)) != 0)
        if (intrinsic & (TAINT_EXTERNAL_UNTRUSTED | TAINT_LEGACY_UNATTESTED)) == 0
        else 0
    )
    return {
        "exists": True,
        "is_tombstone": False,
        "origin": row_origin,
        "intrinsic_taint_mask": intrinsic,
        "has_clean_witness": has_clean_src and (intrinsic == TAINT_CLEAN),
        "source_count": len(eff_src_taints),
        "quarantined_source_count": quarantined_cnt,
    }


def _compute_lineage_taint_ro(
    con: sqlite3.Connection,
    entry_id: str,
    *,
    extra_links: list[dict] | tuple[dict, ...] = (),
) -> tuple[int, list[str]]:
    """Cycle-safe BFS over transitive `derived_from` and `depends_on` ancestors."""
    seeds: list[str] = []
    for lk in extra_links:
        if lk.get("rel_type") in ("derived_from", "depends_on"):
            tid = lk.get("to_id")
            if isinstance(tid, str) and tid and tid != entry_id and tid not in seeds:
                seeds.append(tid)
    if _has_table_ro(con, "entry_links"):
        for r in con.execute(
            "SELECT to_id FROM entry_links WHERE from_id = ? AND rel_type IN ('derived_from', 'depends_on') "
            "ORDER BY to_id ASC",
            (entry_id,),
        ).fetchall():
            tid = r["to_id"]
            if tid != entry_id and tid not in seeds:
                seeds.append(tid)

    q: deque[str] = deque(seeds)
    visited: set[str] = {entry_id}
    lineage_mask = TAINT_CLEAN
    tainted_ancestors: list[str] = []
    while q:
        anc_id = q.popleft()
        if anc_id in visited:
            continue
        visited.add(anc_id)
        node_info = _intrinsic_node_ifc_ro(con, anc_id)
        n_mask = int(node_info["intrinsic_taint_mask"])
        if n_mask != TAINT_CLEAN:
            lineage_mask |= n_mask
            tainted_ancestors.append(anc_id)
        if _has_table_ro(con, "entry_links"):
            for nxt in con.execute(
                "SELECT to_id FROM entry_links WHERE from_id = ? AND rel_type IN ('derived_from', 'depends_on') "
                "ORDER BY to_id ASC",
                (anc_id,),
            ).fetchall():
                if nxt["to_id"] not in visited:
                    q.append(nxt["to_id"])
    return lineage_mask, tainted_ancestors


def evaluate_entry_ifc_ro(
    con: sqlite3.Connection,
    entry_id: str,
    *,
    extra_links: list[dict] | tuple[dict, ...] = (),
) -> dict:
    """Evaluate full source-level + revision-level + transitive lineage IFC taint for `entry_id`."""
    own = _intrinsic_node_ifc_ro(con, entry_id)
    lineage_mask, tainted_ancestors = _compute_lineage_taint_ro(con, entry_id, extra_links=extra_links)
    eff_mask = int(own["intrinsic_taint_mask"]) | lineage_mask
    return {
        "entry_id": entry_id,
        "exists": own["exists"],
        "is_tombstone": own["is_tombstone"],
        "intrinsic_taint_mask": int(own["intrinsic_taint_mask"]),
        "lineage_taint_mask": lineage_mask,
        "effective_taint_mask": eff_mask,
        "taint_labels": format_taint_labels(eff_mask),
        "is_clean": eff_mask == TAINT_CLEAN,
        "has_external_taint": (eff_mask & (TAINT_EXTERNAL_UNTRUSTED | TAINT_LEGACY_UNATTESTED)) != 0,
        "has_clean_witness": bool(own["has_clean_witness"]) and (lineage_mask == TAINT_CLEAN),
        "source_count": int(own["source_count"]),
        "quarantined_source_count": int(own["quarantined_source_count"]),
        "tainted_ancestors": tainted_ancestors,
    }


def _cascade_clamp_descendants(con: sqlite3.Connection, root_parent_id: str, parent_rank: int) -> None:
    has_anc_tm = _has_column_ro(con, "entry_anchors", "taint_mask")
    has_ent_itm = _has_column_ro(con, "entries", "intrinsic_taint_mask")
    parent_taint = taint_for_origin(_origin_for_rank(parent_rank))
    q: deque[tuple[str, int]] = deque([(root_parent_id, parent_rank)])
    visited: set[str] = set()
    while q:
        pid, p_rank = q.popleft()
        if pid in visited:
            continue
        visited.add(pid)
        children = con.execute(
            "SELECT e.id, e.origin FROM entry_links l JOIN entries e ON e.id = l.from_id "
            "WHERE l.to_id = ? AND l.rel_type = 'derived_from'",
            (pid,),
        ).fetchall()
        for ch in children:
            cid = ch["id"]
            c_rank = ES.ORIGIN_RANK[ch["origin"]]
            if p_rank < c_rank:
                new_origin = _origin_for_rank(p_rank)
                if has_ent_itm:
                    con.execute(
                        "UPDATE entries SET origin = ?, intrinsic_taint_mask = (intrinsic_taint_mask | ?) WHERE id = ?",
                        (new_origin, parent_taint, cid),
                    )
                else:
                    con.execute("UPDATE entries SET origin = ? WHERE id = ?", (new_origin, cid))
                if has_anc_tm and parent_taint != 0:
                    con.execute(
                        "UPDATE entry_anchors SET taint_mask = (taint_mask | ?) WHERE entry_id = ?",
                        (parent_taint, cid),
                    )
                q.append((cid, p_rank))
            elif parent_taint != 0:
                if has_ent_itm:
                    con.execute(
                        "UPDATE entries SET intrinsic_taint_mask = (intrinsic_taint_mask | ?) WHERE id = ?",
                        (parent_taint, cid),
                    )
                if has_anc_tm:
                    con.execute(
                        "UPDATE entry_anchors SET taint_mask = (taint_mask | ?) WHERE entry_id = ?",
                        (parent_taint, cid),
                    )


def _content_sha(text: str, payload_json: str | None) -> str:
    raw = text if payload_json is None else f"{text}\0{payload_json}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _insert_source(
    con: sqlite3.Connection,
    *,
    entry_id: str,
    agent: str,
    session: str,
    ref: str,
    origin: str,
    proposed_at: str,
    content_hash: str,
    excerpt: str,
    taint_mask: int | None = None,
) -> None:
    eff_taint = (
        (int(taint_mask) | taint_for_origin(origin))
        if taint_mask is not None
        else taint_for_origin(origin)
    )
    if _has_column_ro(con, "entry_sources", "taint_mask"):
        if _entry_sources_unique_includes_origin_ro(con):
            con.execute(
                "INSERT INTO entry_sources("
                "entry_id, agent, session, ref, origin, proposed_at, content_sha256, excerpt, taint_mask) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(entry_id, agent, session, ref, origin, content_sha256) DO UPDATE SET "
                "taint_mask = (entry_sources.taint_mask | excluded.taint_mask)",
                (entry_id, agent, session, ref, origin, proposed_at, content_hash, excerpt, eff_taint),
            )
        else:
            con.execute(
                "INSERT OR IGNORE INTO entry_sources("
                "entry_id, agent, session, ref, origin, proposed_at, content_sha256, excerpt, taint_mask) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (entry_id, agent, session, ref, origin, proposed_at, content_hash, excerpt, eff_taint),
            )
    else:
        con.execute(
            "INSERT OR IGNORE INTO entry_sources("
            "entry_id, agent, session, ref, origin, proposed_at, content_sha256, excerpt) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (entry_id, agent, session, ref, origin, proposed_at, content_hash, excerpt),
        )


def _clean_source_agent(agent: object, default: str = "cli") -> str:
    if agent is None:
        return default
    if not isinstance(agent, str):
        raise ES.EntryValidationError("agent must be a string")
    if "\x00" in agent or any(unicodedata.category(c) in ("Cf", "Cc") for c in agent):
        raise ES.EntryValidationError("agent contains invalid control characters")
    cleaned = agent.strip()
    if not cleaned:
        return default
    if len(cleaned) > 64:
        raise ES.EntryValidationError("agent exceeds 64 characters")
    return cleaned


def _clean_source_session(session: object, default: str = "") -> str:
    if session is None:
        return default
    if not isinstance(session, str):
        raise ES.EntryValidationError("session must be a string")
    if "\x00" in session or any(unicodedata.category(c) in ("Cf", "Cc") for c in session):
        raise ES.EntryValidationError("session contains invalid control characters")
    cleaned = session.strip()
    if len(cleaned) > 128:
        raise ES.EntryValidationError("session exceeds 128 characters")
    return cleaned


_SQLITE_MAX_INT64 = 9_223_372_036_854_775_807


def _clean_evidence_ref(raw_ref: object) -> str:
    if raw_ref is None:
        return ""
    if not isinstance(raw_ref, str):
        raise ES.EntryValidationError("evidence_ref must be a string")
    cleaned = redact.redact(raw_ref).replace("\x00", "").replace("\r", " ").replace("\n", " ").replace("\t", " ")
    cleaned = "".join(ch for ch in cleaned if unicodedata.category(ch) not in ("Cc", "Cf")).strip()
    return cleaned[:200]


def _dedup_resolved_anchors(resolved_anchors: list[dict]) -> list[dict]:
    seen: set[tuple[str, str, str, str]] = set()
    for anc in resolved_anchors:
        pk = (
            normalize_path(anc["repo_root"]),
            anc["rel_path"].casefold(),
            anc["anchor_kind"],
            anc.get("selector_json") or "[]",
        )
        if pk in seen:
            raise ES.EntryValidationError(
                f"duplicate resolved anchor target in proposal: {anc['rel_path']!r} ({anc['anchor_kind']} {pk[3]})"
            )
        seen.add(pk)
    return resolved_anchors


def _current_max_grounding_rev_tx(con: sqlite3.Connection, entry_id: str) -> int:
    row = con.execute(
        "SELECT COALESCE(MAX(grounding_rev), 0) AS max_rev FROM entry_anchors WHERE entry_id = ?",
        (entry_id,),
    ).fetchone()
    max_anc = int(row["max_rev"] if row is not None else 0)
    cur_active = 0
    if _has_column_ro(con, "entries", "active_grounding_rev"):
        erow = con.execute(
            "SELECT active_grounding_rev FROM entries WHERE id = ?",
            (entry_id,),
        ).fetchone()
        if erow is not None:
            cur_active = int(erow["active_grounding_rev"] or 0)
    return max(max_anc, cur_active)


def _next_grounding_rev_tx(con: sqlite3.Connection, entry_id: str) -> int:
    return _current_max_grounding_rev_tx(con, entry_id) + 1


def _insert_anchor_revision_tx(
    con: sqlite3.Connection,
    entry_id: str,
    resolved_anchors: list[dict],
    *,
    grounding_rev: int = 1,
    verified_at: str | None = None,
    evidence_ref: str | None = None,
    taint_mask: int | None = None,
) -> None:
    if grounding_rev < 1 or grounding_rev > _SQLITE_MAX_INT64:
        raise ES.EntryValidationError(f"grounding_rev out of range: {grounding_rev}")
    _dedup_resolved_anchors(resolved_anchors)
    has_anc_tm = _has_column_ro(con, "entry_anchors", "taint_mask")
    eff_taint = int(taint_mask) if taint_mask is not None else evaluate_entry_ifc_ro(con, entry_id)["effective_taint_mask"]
    for anc in resolved_anchors:
        eff_ts = verified_at if verified_at is not None else anc["verified_at"]
        raw_ref = evidence_ref if evidence_ref is not None else (anc.get("evidence_ref") or "")
        eff_ref = _clean_evidence_ref(raw_ref)
        anc_tm = int(anc.get("taint_mask")) | eff_taint if anc.get("taint_mask") is not None else eff_taint
        if has_anc_tm:
            con.execute(
                "INSERT INTO entry_anchors("
                "entry_id, grounding_rev, repo_root, rel_path, anchor_kind, selector_json, "
                "anchor_hash, commit_sha, verified_at, analyzer_id, analyzer_version, "
                "file_sha256, sig_hash, body_hash, signature_json, evidence_ref, taint_mask"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    entry_id,
                    int(grounding_rev),
                    anc["repo_root"],
                    anc["rel_path"],
                    anc["anchor_kind"],
                    anc.get("selector_json") or "[]",
                    anc["anchor_hash"],
                    anc["commit_sha"],
                    eff_ts,
                    anc.get("analyzer_id") or "",
                    anc.get("analyzer_version") or "",
                    anc.get("file_sha256") or "",
                    anc.get("sig_hash") or "",
                    anc.get("body_hash") or "",
                    anc.get("signature_json") or "",
                    eff_ref,
                    anc_tm,
                ),
            )
        else:
            con.execute(
                "INSERT INTO entry_anchors("
                "entry_id, grounding_rev, repo_root, rel_path, anchor_kind, selector_json, "
                "anchor_hash, commit_sha, verified_at, analyzer_id, analyzer_version, "
                "file_sha256, sig_hash, body_hash, signature_json, evidence_ref"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    entry_id,
                    int(grounding_rev),
                    anc["repo_root"],
                    anc["rel_path"],
                    anc["anchor_kind"],
                    anc.get("selector_json") or "[]",
                    anc["anchor_hash"],
                    anc["commit_sha"],
                    eff_ts,
                    anc.get("analyzer_id") or "",
                    anc.get("analyzer_version") or "",
                    anc.get("file_sha256") or "",
                    anc.get("sig_hash") or "",
                    anc.get("body_hash") or "",
                    anc.get("signature_json") or "",
                    eff_ref,
                ),
            )
    if _has_column_ro(con, "entries", "active_grounding_rev"):
        con.execute(
            "UPDATE entries SET active_grounding_rev = ? WHERE id = ?",
            (int(grounding_rev), entry_id),
        )


def _normalize_anchor_row_dict(raw_row: dict) -> dict:
    from lydite import anchors as ANC

    sel_json = raw_row.get("selector_json") or "[]"
    try:
        sel = ANC.decode_selector_json(sel_json)
    except ValueError:
        sel = []
    return {
        "grounding_rev": int(raw_row.get("grounding_rev") or 1),
        "repo_root": raw_row["repo_root"],
        "rel_path": raw_row["rel_path"],
        "anchor_kind": raw_row["anchor_kind"],
        "selector": sel,
        "selector_json": sel_json,
        "anchor_hash": raw_row.get("anchor_hash") or "",
        "commit_sha": raw_row.get("commit_sha") or "",
        "verified_at": raw_row["verified_at"],
        "analyzer_id": raw_row.get("analyzer_id") or "",
        "analyzer_version": raw_row.get("analyzer_version") or "",
        "file_sha256": raw_row.get("file_sha256") or "",
        "sig_hash": raw_row.get("sig_hash") or "",
        "body_hash": raw_row.get("body_hash") or "",
        "signature_json": raw_row.get("signature_json") or "",
        "evidence_ref": raw_row.get("evidence_ref") or "",
        "taint_mask": int(raw_row.get("taint_mask") or 0),
    }


def _fetch_entry_anchors_ro(con: sqlite3.Connection, entry_id: str) -> tuple[list[dict], list[dict], int]:
    """Return `(latest_anchors, all_history_anchors, active_grounding_rev)` on both v2.0 and v2.1 DBs."""
    has_tm = _has_column_ro(con, "entry_anchors", "taint_mask")
    tm_sel = ", taint_mask" if has_tm else ", 0 AS taint_mask"
    if _has_column_ro(con, "entry_anchors", "grounding_rev"):
        rows = con.execute(
            "SELECT grounding_rev, repo_root, rel_path, anchor_kind, selector_json, "
            "anchor_hash, commit_sha, verified_at, analyzer_id, analyzer_version, "
            f"file_sha256, sig_hash, body_hash, signature_json, evidence_ref{tm_sel} "
            "FROM entry_anchors WHERE entry_id = ? "
            "ORDER BY grounding_rev ASC, repo_root ASC, rel_path ASC, anchor_kind ASC, selector_json ASC",
            (entry_id,),
        ).fetchall()
    else:
        rows = con.execute(
            "SELECT 1 AS grounding_rev, repo_root, rel_path, anchor_kind, '[]' AS selector_json, "
            "anchor_hash, commit_sha, verified_at, '' AS analyzer_id, '' AS analyzer_version, "
            "'' AS file_sha256, '' AS sig_hash, '' AS body_hash, '' AS signature_json, "
            "'' AS evidence_ref, 0 AS taint_mask "
            "FROM entry_anchors WHERE entry_id = ? ORDER BY repo_root ASC, rel_path ASC",
            (entry_id,),
        ).fetchall()
    all_ancs = [_normalize_anchor_row_dict(dict(r)) for r in rows]
    if _has_column_ro(con, "entries", "active_grounding_rev"):
        erow = con.execute(
            "SELECT active_grounding_rev FROM entries WHERE id = ?",
            (entry_id,),
        ).fetchone()
        if erow is not None:
            active_rev = int(erow["active_grounding_rev"] or 0)
            if active_rev <= 0:
                return [], all_ancs, 0
            latest = [a for a in all_ancs if a["grounding_rev"] == active_rev]
            return latest, all_ancs, active_rev
    if not all_ancs:
        return [], [], 0
    max_rev = max(a["grounding_rev"] for a in all_ancs)
    latest = [a for a in all_ancs if a["grounding_rev"] == max_rev]
    return latest, all_ancs, max_rev


def _draft_retractions_ro(con: sqlite3.Connection) -> set[str]:
    """Keep the only link blocking a withdrawn draft until that draft is reviewed."""
    return {r[0] for r in con.execute(
        "SELECT l.from_id FROM entry_links l JOIN entries e ON e.id = l.to_id "
        "WHERE l.rel_type = 'retracts' AND e.state = 'draft'"
    )}


def _active_task_predecessors_ro(con: sqlite3.Connection) -> set[str]:
    """Keep evidence required to verify a task approval until its task closes."""
    if not _has_table_ro(con, "task_approvals"):
        return set()
    return {r[0] for r in con.execute(
        "WITH RECURSIVE chain(id) AS ("
        "SELECT a.entry_id FROM task_approvals a "
        "JOIN fold_checkpoints f ON f.fold_key=a.fold_key "
        "JOIN entries e ON e.id=a.entry_id "
        "WHERE f.status='ACTIVE' AND e.state='confirmed' AND e.reviewed_at=a.reviewed_at "
        "UNION SELECT l.to_id FROM chain c JOIN entry_links l ON l.from_id=c.id "
        "WHERE l.rel_type='supersedes') "
        "SELECT e.id FROM chain c JOIN entries e ON c.id=e.id WHERE e.state='superseded'"
    )}


def _propose_validated_tx(
    con: sqlite3.Connection,
    entry: dict,
    *,
    agent: str,
    session: str,
    ts_now: str,
    from_fold: bool = False,
    pre_resolved_anchors: list[dict] | None = None,
) -> dict:
    eid = entry["id"]
    c_sha = _content_sha(entry["text"], entry["payload_json"])

    if from_fold:
        if entry.get("action") == "retract" or any(
            lk["rel_type"] in ("retracts", "contradicts") for lk in entry["links"]
        ):
            raise ES.EntryValidationError(
                "fold_context candidate_entries cannot retract or contest existing entries; use propose_entries"
            )

    has_tomb_tm = _has_column_ro(con, "tombstones", "taint_mask")
    tomb_tm_sel = ", taint_mask" if has_tomb_tm else ", 0 AS taint_mask"
    tomb = con.execute(
        f"SELECT final_state, origin{tomb_tm_sel} FROM tombstones WHERE id = ?",
        (eid,),
    ).fetchone()
    if tomb is not None and tomb["final_state"] == "rejected":
        return {"id": eid, "status": "already_rejected", "state": "rejected"}

    existing = con.execute("SELECT * FROM entries WHERE id = ?", (eid,)).fetchone()
    if existing is not None and existing["state"] == "rejected":
        return {"id": eid, "status": "already_rejected", "state": "rejected"}

    effective_links = list(entry["links"])
    if entry.get("action") == "retract" and not any(lk["rel_type"] == "retracts" for lk in effective_links):
        slot_sup, _ = _find_active_named_slot_priors(
            con,
            project=entry["project"],
            kind=entry["kind"],
            name=entry["name"],
            exclude_id=eid,
        )
        if not slot_sup:
            raise StoreError(
                f"no active entry in slot ({entry['project']!r}, {entry['kind']!r}, {entry['name']!r}) to retract"
            )
        for pid in slot_sup:
            effective_links.append({"from_id": eid, "to_id": pid, "rel_type": "retracts"})

    clamped_origin, was_clamped = _clamp_derived_origin(con, eid, entry["origin"], effective_links)
    if existing is not None and existing["state"] in ("confirmed", "stale"):
        if from_fold:
            return {
                "id": eid,
                "status": "already_active",
                "state": existing["state"],
                "origin": existing["origin"],
                "origin_clamped": False,
            }
        # Source-level IFC: record taint strictly on the new entry_sources row;
        # never taint an already-confirmed entry's clean grounding_rev or entries.origin (Taint DoS immunity).
        prop_lineage_taint, _ = _compute_lineage_taint_ro(con, eid, extra_links=effective_links)
        _insert_source(
            con,
            entry_id=eid,
            agent=agent,
            session=session,
            ref=entry["ref"],
            origin=entry["origin"],
            proposed_at=entry["recorded_at"],
            content_hash=c_sha,
            excerpt=entry["excerpt"],
            taint_mask=taint_for_origin(entry["origin"]) | prop_lineage_taint,
        )
        return {
            "id": eid,
            "status": "source_added",
            "state": existing["state"],
            "origin": existing["origin"],
            "origin_clamped": False,
        }

    prior_tomb_taint = TAINT_CLEAN
    has_ent_itm = _has_column_ro(con, "entries", "intrinsic_taint_mask")
    if existing is None:
        resolved_anchors = (
            list(pre_resolved_anchors)
            if pre_resolved_anchors is not None
            else _dedup_resolved_anchors(
                [_resolve_and_hash_anchor(con, entry["project"], a) for a in entry["anchors"]]
            )
        )
        if tomb is not None and tomb["final_state"] != "rejected":
            prior_tomb_taint = int(tomb["taint_mask"] or 0) | taint_for_origin(tomb["origin"])
            if (tomb["origin"] == "external_doc" or (prior_tomb_taint & TAINT_EXTERNAL_UNTRUSTED) != 0) and clamped_origin != "external_doc":
                clamped_origin = "external_doc"
                was_clamped = entry["origin"] != "external_doc"
            con.execute(
                "DELETE FROM tombstones WHERE id = ? AND final_state != 'rejected'",
                (eid,),
            )
        own_intrinsic = taint_for_origin(clamped_origin) | prior_tomb_taint
        if has_ent_itm:
            con.execute(
                "INSERT INTO entries("
                "id, kind, name, text, why, project, state, origin, "
                "valid_from, valid_until, recorded_at, event_time, payload_json, intrinsic_taint_mask"
                ") VALUES (?, ?, ?, ?, ?, ?, 'draft', ?, ?, ?, ?, ?, ?, ?)",
                (
                    eid,
                    entry["kind"],
                    entry["name"],
                    entry["text"],
                    entry["why"],
                    entry["project"],
                    clamped_origin,
                    entry["valid_from"],
                    entry["valid_until"],
                    entry["recorded_at"],
                    entry.get("event_time", ""),
                    entry["payload_json"],
                    own_intrinsic,
                ),
            )
        else:
            con.execute(
                "INSERT INTO entries("
                "id, kind, name, text, why, project, state, origin, "
                "valid_from, valid_until, recorded_at, event_time, payload_json"
                ") VALUES (?, ?, ?, ?, ?, ?, 'draft', ?, ?, ?, ?, ?, ?)",
                (
                    eid,
                    entry["kind"],
                    entry["name"],
                    entry["text"],
                    entry["why"],
                    entry["project"],
                    clamped_origin,
                    entry["valid_from"],
                    entry["valid_until"],
                    entry["recorded_at"],
                    entry.get("event_time", ""),
                    entry["payload_json"],
                ),
            )
        for lk in effective_links:
            con.execute(
                "INSERT OR IGNORE INTO entry_links(from_id, to_id, rel_type, created_at) "
                "VALUES (?, ?, ?, ?)",
                (lk["from_id"], lk["to_id"], lk["rel_type"], ts_now),
            )
        for tg in entry.get("tags", ()):
            con.execute(
                "INSERT OR IGNORE INTO entry_tags(entry_id, tag) VALUES (?, ?)",
                (eid, tg),
            )
        lineage_taint, _ = _compute_lineage_taint_ro(con, eid)
        eff_taint = own_intrinsic | lineage_taint
        if has_ent_itm and eff_taint != own_intrinsic:
            con.execute(
                "UPDATE entries SET intrinsic_taint_mask = (intrinsic_taint_mask | ?) WHERE id = ?",
                (eff_taint, eid),
            )
        if resolved_anchors:
            _insert_anchor_revision_tx(
                con,
                eid,
                resolved_anchors,
                grounding_rev=1,
                taint_mask=eff_taint,
            )
        src_taint = taint_for_origin(entry["origin"]) | lineage_taint | prior_tomb_taint
        status = "created"
    elif existing["state"] == "draft":
        if from_fold:
            return {
                "id": eid,
                "status": "existing_draft",
                "state": "draft",
                "origin": existing["origin"],
                "origin_clamped": False,
            }
        # Keep existing draft anchors and non-derived links untouched; allow adding
        # immutable derived_from lineage and clamping origin downward only.
        eff_rank = min(ES.ORIGIN_RANK[existing["origin"]], ES.ORIGIN_RANK[clamped_origin])
        merged_origin = _origin_for_rank(eff_rank)
        was_clamped = ES.ORIGIN_RANK[merged_origin] < ES.ORIGIN_RANK[entry["origin"]]
        for lk in effective_links:
            if lk["rel_type"] == "derived_from":
                con.execute(
                    "INSERT OR IGNORE INTO entry_links(from_id, to_id, rel_type, created_at) "
                    "VALUES (?, ?, ?, ?)",
                    (lk["from_id"], lk["to_id"], lk["rel_type"], ts_now),
                )
        if eff_rank < ES.ORIGIN_RANK[existing["origin"]]:
            con.execute("UPDATE entries SET origin = ? WHERE id = ?", (merged_origin, eid))
            _cascade_clamp_descendants(con, eid, eff_rank)
        clamped_origin = merged_origin
        lineage_taint, _ = _compute_lineage_taint_ro(con, eid)
        declared_lineage_taint, _ = _compute_lineage_taint_ro(con, eid, extra_links=effective_links)
        eff_taint = taint_for_origin(clamped_origin) | lineage_taint | declared_lineage_taint
        if has_ent_itm and eff_taint != 0:
            con.execute(
                "UPDATE entries SET intrinsic_taint_mask = (intrinsic_taint_mask | ?) WHERE id = ?",
                (eff_taint, eid),
            )
        if eff_taint != 0 and _has_column_ro(con, "entry_anchors", "taint_mask"):
            con.execute(
                "UPDATE entry_anchors SET taint_mask = (taint_mask | ?) WHERE entry_id = ?",
                (eff_taint, eid),
            )
        src_taint = taint_for_origin(entry["origin"]) | declared_lineage_taint
        status = "updated_draft"
    elif existing["state"] == "superseded":
        if eid in _active_task_predecessors_ro(con):
            raise ES.EntryValidationError("Cannot reopen evidence needed by an active task approval.")
        if eid in _draft_retractions_ro(con):
            raise ES.EntryValidationError(
                "Cannot reopen a retraction protecting a draft. Review the draft or use distinct proposal text."
            )
        # superseded -> reopen cleanly as draft; preserve full prior effective IFC taint mask
        # (including UNVERIFIED_INFERRED & EXTERNAL_UNTRUSTED) and purge outcomes + skill receipts.
        prior_ifc = evaluate_entry_ifc_ro(con, eid)
        prior_full_taint = int(prior_ifc["effective_taint_mask"])
        if existing["origin"] == "external_doc" or (prior_full_taint & TAINT_EXTERNAL_UNTRUSTED) != 0:
            clamped_origin = "external_doc"
            was_clamped = entry["origin"] != "external_doc"
        elif (prior_full_taint & TAINT_UNVERIFIED_INFERRED) != 0 and ES.ORIGIN_RANK[clamped_origin] > ES.ORIGIN_RANK["agent_inferred"]:
            clamped_origin = "agent_inferred"
            was_clamped = ES.ORIGIN_RANK[clamped_origin] < ES.ORIGIN_RANK[entry["origin"]]
        resolved_anchors = (
            list(pre_resolved_anchors)
            if pre_resolved_anchors is not None
            else _dedup_resolved_anchors(
                [_resolve_and_hash_anchor(con, entry["project"], a) for a in entry["anchors"]]
            )
        )
        own_intrinsic = taint_for_origin(clamped_origin) | prior_full_taint
        if has_ent_itm:
            con.execute(
                "UPDATE entries SET state = 'draft', why = ?, origin = ?, valid_from = ?, "
                "valid_until = ?, recorded_at = ?, event_time = ?, superseded_at = NULL, reviewed_at = '', "
                "reviewed_by = '', stale_reason = '', used_count = 0, helped_count = 0, "
                "failed_count = 0, last_used_at = NULL, intrinsic_taint_mask = ? WHERE id = ?",
                (
                    entry["why"],
                    clamped_origin,
                    entry["valid_from"],
                    entry["valid_until"],
                    entry["recorded_at"],
                    entry.get("event_time", ""),
                    own_intrinsic,
                    eid,
                ),
            )
        else:
            con.execute(
                "UPDATE entries SET state = 'draft', why = ?, origin = ?, valid_from = ?, "
                "valid_until = ?, recorded_at = ?, event_time = ?, superseded_at = NULL, reviewed_at = '', "
                "reviewed_by = '', stale_reason = '', used_count = 0, helped_count = 0, "
                "failed_count = 0, last_used_at = NULL WHERE id = ?",
                (
                    entry["why"],
                    clamped_origin,
                    entry["valid_from"],
                    entry["valid_until"],
                    entry["recorded_at"],
                    entry.get("event_time", ""),
                    eid,
                ),
            )
        con.execute("DELETE FROM outcome_events WHERE entry_id = ?", (eid,))
        if _has_table_ro(con, "skill_receipts"):
            con.execute("DELETE FROM skill_receipts WHERE entry_id = ?", (eid,))
        con.execute(
            "DELETE FROM entry_links WHERE from_id = ? AND rel_type != 'derived_from'",
            (eid,),
        )
        con.execute("DELETE FROM entry_tags WHERE entry_id = ?", (eid,))
        prev_max = _current_max_grounding_rev_tx(con, eid)
        next_rev = prev_max + 1
        for lk in effective_links:
            con.execute(
                "INSERT OR IGNORE INTO entry_links(from_id, to_id, rel_type, created_at) "
                "VALUES (?, ?, ?, ?)",
                (lk["from_id"], lk["to_id"], lk["rel_type"], ts_now),
            )
        for tg in entry.get("tags", ()):
            con.execute(
                "INSERT OR IGNORE INTO entry_tags(entry_id, tag) VALUES (?, ?)",
                (eid, tg),
            )
        lineage_taint, _ = _compute_lineage_taint_ro(con, eid)
        eff_taint = own_intrinsic | lineage_taint
        if has_ent_itm and eff_taint != own_intrinsic:
            con.execute(
                "UPDATE entries SET intrinsic_taint_mask = (intrinsic_taint_mask | ?) WHERE id = ?",
                (eff_taint, eid),
            )
        if resolved_anchors:
            _insert_anchor_revision_tx(
                con,
                eid,
                resolved_anchors,
                grounding_rev=next_rev,
                evidence_ref="reopened_draft",
                taint_mask=eff_taint,
            )
        elif prev_max > 0:
            # Preserve append-only historical revisions in entry_anchors; advance active_grounding_rev to an empty revision.
            con.execute("UPDATE entries SET active_grounding_rev = ? WHERE id = ?", (next_rev, eid))
        if ES.ORIGIN_RANK[clamped_origin] < ES.ORIGIN_RANK[existing["origin"]]:
            _cascade_clamp_descendants(con, eid, ES.ORIGIN_RANK[clamped_origin])
        src_taint = taint_for_origin(entry["origin"]) | lineage_taint | prior_full_taint
        status = "reopened_draft"
    else:
        raise StoreError(f"cannot re-propose entry in state {existing['state']!r}")

    _insert_source(
        con,
        entry_id=eid,
        agent=agent,
        session=session,
        ref=entry["ref"],
        origin=entry["origin"],
        proposed_at=entry["recorded_at"],
        content_hash=c_sha,
        excerpt=entry["excerpt"],
        taint_mask=src_taint,
    )
    return {
        "id": eid,
        "status": status,
        "state": "draft",
        "origin": clamped_origin,
        "origin_clamped": was_clamped,
    }


def propose_entry(
    root: Path | str,
    raw: dict,
    *,
    agent: str = "cli",
    session: str = "",
    via_mcp: bool = False,
) -> dict:
    """Validate, redact, guard against laundering/resurrection, and store a draft entry."""
    data_root = Path(root)
    entry = ES.validate_entry_input(raw, via_mcp=via_mcp, redact_fn=redact.redact)
    clean_agent = _clean_source_agent(agent, "cli")
    clean_session = _clean_source_session(raw.get("session") if raw.get("session") is not None else session)
    data_root.mkdir(parents=True, exist_ok=True)

    with write_lock(data_root):
        con = _connect_rw(db_path(data_root))
        try:
            _ensure_schema(con)
            con.execute("BEGIN IMMEDIATE")
            res = _propose_validated_tx(
                con,
                entry,
                agent=clean_agent,
                session=clean_session,
                ts_now=ES.now_utc(),
            )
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


def propose_entries_batch(
    root: Path | str,
    items: list[dict],
    *,
    default_agent: str = "mcp",
    default_session: str = "",
    via_mcp: bool = True,
) -> dict:
    """Validate and atomically propose 1..20 entries in a single transaction."""
    if not isinstance(items, list) or not (1 <= len(items) <= 20):
        raise ES.EntryValidationError("entries must be a list of 1..20 entry proposals")
    eff_default_agent = _clean_source_agent(default_agent, "mcp")
    eff_default_session = _clean_source_session(default_session, "")
    prepared: list[tuple[dict, str, str]] = []
    for raw in items:
        if not isinstance(raw, dict):
            raise ES.EntryValidationError("each entry proposal must be a JSON object")
        entry = ES.validate_entry_input(raw, via_mcp=via_mcp, redact_fn=redact.redact)
        raw_agent = raw.get("agent")
        item_agent = _clean_source_agent(raw_agent, eff_default_agent) if raw_agent is not None else eff_default_agent
        raw_sess = raw.get("session")
        item_session = _clean_source_session(raw_sess, eff_default_session) if raw_sess is not None else eff_default_session
        if via_mcp and eff_default_session:
            # A batch cannot move a source out of the calling host's session.
            item_agent, item_session = eff_default_agent, eff_default_session
        prepared.append((entry, item_agent, item_session))

    data_root = Path(root or default_data_root())
    data_root.mkdir(parents=True, exist_ok=True)
    ts_now = ES.now_utc()
    results: list[dict] = []
    with write_lock(data_root):
        con = _connect_rw(db_path(data_root))
        try:
            _ensure_schema(con)
            con.execute("BEGIN IMMEDIATE")
            for entry, item_agent, item_session in prepared:
                results.append(
                    _propose_validated_tx(
                        con,
                        entry,
                        agent=item_agent,
                        session=item_session,
                        ts_now=ts_now,
                    )
                )
            con.execute("COMMIT")
        except Exception:
            try:
                con.execute("ROLLBACK")
            except sqlite3.DatabaseError:
                pass
            raise
        finally:
            con.close()
    return {"count": len(results), "results": results}


def record_outcome(
    root: Path | str,
    entry_id: object,
    outcome: object,
    *,
    session: object = "",
) -> dict:
    """Update usage/helpfulness counters on a `confirmed` entry with per-session deduplication."""
    if not isinstance(entry_id, str) or not ES._ENTRY_ID_RE.match(entry_id.strip()):
        raise ES.EntryValidationError(f"invalid entry_id: {entry_id!r}")
    eid = entry_id.strip()
    if not isinstance(outcome, str) or outcome not in _VALID_OUTCOMES:
        raise ES.EntryValidationError(f"outcome must be one of {sorted(_VALID_OUTCOMES)} (got {outcome!r})")
    clean_session = _clean_source_session(session, "")

    data_root = Path(root or default_data_root())
    db = db_path(data_root)
    if not db.is_file():
        raise StoreError(f"store not initialized under {data_root}")

    ts_now = ES.now_utc()
    with write_lock(data_root):
        con = _connect_rw(db)
        try:
            _ensure_schema(con)
            con.execute("BEGIN IMMEDIATE")
            row = con.execute(
                "SELECT id, state, used_count, helped_count, failed_count, last_used_at "
                "FROM entries WHERE id = ?",
                (eid,),
            ).fetchone()
            if row is None:
                raise StoreError(f"unknown entry: {eid!r}")
            if row["state"] != "confirmed":
                raise StoreError(f"record_outcome requires state='confirmed' (entry {eid} is {row['state']!r})")

            used_c = int(row["used_count"])
            helped_c = int(row["helped_count"])
            failed_c = int(row["failed_count"])
            last_used = row["last_used_at"]
            applied = True
            upgraded = False
            deduplicated = False
            previous_outcome: str | None = None

            if not clean_session:
                used_c += 1
                if outcome == "helped":
                    helped_c += 1
                elif outcome == "failed":
                    failed_c += 1
                last_used = ts_now
                con.execute(
                    "UPDATE entries SET used_count = ?, helped_count = ?, failed_count = ?, last_used_at = ? "
                    "WHERE id = ?",
                    (used_c, helped_c, failed_c, last_used, eid),
                )
            else:
                ev = con.execute(
                    "SELECT outcome FROM outcome_events WHERE entry_id = ? AND session = ?",
                    (eid, clean_session),
                ).fetchone()
                if ev is None:
                    con.execute(
                        "INSERT INTO outcome_events(entry_id, session, outcome, recorded_at) "
                        "VALUES (?, ?, ?, ?)",
                        (eid, clean_session, outcome, ts_now),
                    )
                    used_c += 1
                    if outcome == "helped":
                        helped_c += 1
                    elif outcome == "failed":
                        failed_c += 1
                    last_used = ts_now
                    con.execute(
                        "UPDATE entries SET used_count = ?, helped_count = ?, failed_count = ?, last_used_at = ? "
                        "WHERE id = ?",
                        (used_c, helped_c, failed_c, last_used, eid),
                    )
                else:
                    previous_outcome = ev["outcome"]
                    if previous_outcome == "used" and outcome in ("helped", "failed"):
                        con.execute(
                            "UPDATE outcome_events SET outcome = ?, recorded_at = ? "
                            "WHERE entry_id = ? AND session = ?",
                            (outcome, ts_now, eid, clean_session),
                        )
                        if outcome == "helped":
                            helped_c += 1
                        else:
                            failed_c += 1
                        last_used = ts_now
                        upgraded = True
                        con.execute(
                            "UPDATE entries SET helped_count = ?, failed_count = ?, last_used_at = ? "
                            "WHERE id = ?",
                            (helped_c, failed_c, last_used, eid),
                        )
                    else:
                        applied = False
                        deduplicated = True

            con.execute("COMMIT")
            return {
                "id": eid,
                "outcome": outcome,
                "session": clean_session,
                "applied": applied,
                "upgraded": upgraded,
                "deduplicated": deduplicated,
                "previous_outcome": previous_outcome,
                "used_count": used_c,
                "helped_count": helped_c,
                "failed_count": failed_c,
                "last_used_at": last_used,
            }
        except Exception:
            try:
                con.execute("ROLLBACK")
            except sqlite3.DatabaseError:
                pass
            raise
        finally:
            con.close()


_ALLOWED_TRANSITIONS = {
    "draft": {"confirmed", "rejected"},
    "confirmed": {"stale", "superseded", "rejected"},
    "stale": {"confirmed", "superseded", "rejected"},
}


def _find_active_named_slot_priors(
    con: sqlite3.Connection,
    *,
    project: str,
    kind: str,
    name: str,
    exclude_id: str,
) -> tuple[list[str], list[str]]:
    """Return `(superseded_ids, prior_confirmed_ids)` for an active `(project, kind, name)` slot."""
    if kind not in ES.NAMED_SLOT_KINDS or (kind != "state" and not name):
        return [], []
    priors = con.execute(
        "SELECT id, state FROM entries WHERE project = ? AND kind = ? AND name = ? "
        "AND id != ? AND state IN ('confirmed', 'stale')",
        (project, kind, name, exclude_id),
    ).fetchall()
    sup_ids = [p["id"] for p in priors]
    conf_ids = [p["id"] for p in priors if p["state"] == "confirmed"]
    return sup_ids, conf_ids


def _has_table_ro(con: sqlite3.Connection, table_name: str) -> bool:
    return (
        con.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
            (table_name,),
        ).fetchone()
        is not None
    )


def _has_column_ro(con: sqlite3.Connection, table_name: str, col_name: str) -> bool:
    return any(r[1] == col_name for r in con.execute(f"PRAGMA table_info({table_name})").fetchall())


def _delete_embeddings_tx(con: sqlite3.Connection, entry_ids: list[str] | tuple[str, ...]) -> None:
    ids = list(dict.fromkeys(eid for eid in entry_ids if eid))
    if not ids or not _has_table_ro(con, "entry_embeddings"):
        return
    ph = ", ".join("?" for _ in ids)
    con.execute(f"DELETE FROM entry_embeddings WHERE entry_id IN ({ph})", ids)


def confirm_entry_tx(
    con: sqlite3.Connection,
    entry_id: str,
    *,
    reviewer: str,
    ts: str,
) -> dict:
    """Confirm a draft/stale entry inside an open BEGIN IMMEDIATE transaction.

    Entries carrying outgoing `retracts` links execute an AGM retraction: active
    targets move to `superseded`, their confirmed dependents cascade to `stale`,
    embeddings are purged, and the retraction draft itself retires immediately as
    `superseded` (`reviewed_at = superseded_at = ts`).
    """
    row = con.execute("SELECT * FROM entries WHERE id = ?", (entry_id,)).fetchone()
    if row is None:
        raise StoreError(f"unknown entry: {entry_id!r}")
    old_state = row["state"]
    if "confirmed" not in _ALLOWED_TRANSITIONS.get(old_state, set()):
        raise StoreError(f"invalid transition {old_state} -> confirmed for {entry_id}")

    retract_links = con.execute(
        "SELECT to_id FROM entry_links WHERE from_id = ? AND rel_type = 'retracts'",
        (entry_id,),
    ).fetchall()
    if retract_links:
        retracted_ids: list[str] = []
        prior_confirmed_retracted: list[str] = []
        for lk in retract_links:
            trow = con.execute("SELECT state FROM entries WHERE id = ?", (lk["to_id"],)).fetchone()
            if trow is not None and trow["state"] in ("confirmed", "stale"):
                retracted_ids.append(lk["to_id"])
                if trow["state"] == "confirmed":
                    prior_confirmed_retracted.append(lk["to_id"])
        uniq_retracted = list(dict.fromkeys(retracted_ids))
        for sid in uniq_retracted:
            con.execute(
                "UPDATE entries SET state = 'superseded', superseded_at = ? WHERE id = ?",
                (ts, sid),
            )
        con.execute(
            "UPDATE entries SET state = 'superseded', reviewed_at = ?, reviewed_by = ?, "
            "stale_reason = '', superseded_at = ? WHERE id = ?",
            (ts, reviewer, ts, entry_id),
        )
        cascaded_ids: list[str] = []
        if prior_confirmed_retracted:
            from lydite import invalidation

            cascaded_ids = invalidation.cascade_dependents_tx(con, prior_confirmed_retracted)
        _delete_embeddings_tx(con, [*uniq_retracted, entry_id, *cascaded_ids])
        return {
            "id": entry_id,
            "from_state": old_state,
            "state": "superseded",
            "retracted": True,
            "retracted_ids": uniq_retracted,
            "superseded_ids": uniq_retracted,
            "cascaded_ids": cascaded_ids,
            "timestamp": ts,
        }

    superseded_ids: list[str] = []
    prior_confirmed_superseded: list[str] = []
    slot_sup, slot_conf = _find_active_named_slot_priors(
        con,
        project=row["project"],
        kind=row["kind"],
        name=row["name"],
        exclude_id=entry_id,
    )
    superseded_ids.extend(slot_sup)
    prior_confirmed_superseded.extend(slot_conf)
    links = con.execute(
        "SELECT to_id FROM entry_links WHERE from_id = ? AND rel_type = 'supersedes'",
        (entry_id,),
    ).fetchall()
    for lk in links:
        trow = con.execute("SELECT state FROM entries WHERE id = ?", (lk["to_id"],)).fetchone()
        if trow is not None and trow["state"] in ("confirmed", "stale"):
            superseded_ids.append(lk["to_id"])
            if trow["state"] == "confirmed":
                prior_confirmed_superseded.append(lk["to_id"])

    uniq_sup = list(dict.fromkeys(superseded_ids))
    for sid in uniq_sup:
        con.execute(
            "UPDATE entries SET state = 'superseded', superseded_at = ? WHERE id = ?",
            (ts, sid),
        )
    con.execute(
        "UPDATE entries SET state = 'confirmed', reviewed_at = ?, reviewed_by = ?, "
        "stale_reason = '', superseded_at = NULL WHERE id = ?",
        (ts, reviewer, entry_id),
    )
    cascaded_ids = []
    if prior_confirmed_superseded:
        from lydite import invalidation

        cascaded_ids = invalidation.cascade_dependents_tx(con, prior_confirmed_superseded)
    _delete_embeddings_tx(con, [*uniq_sup, *cascaded_ids])
    return {
        "id": entry_id,
        "from_state": old_state,
        "state": "confirmed",
        "retracted": False,
        "retracted_ids": [],
        "superseded_ids": uniq_sup,
        "cascaded_ids": cascaded_ids,
        "timestamp": ts,
    }


def transition_state(
    root: Path | str,
    entry_id: str,
    new_state: str,
    *,
    reviewer: str = "owner",
    stale_reason: str = "",
    timestamp: str | None = None,
) -> dict:
    """Atomically transition an entry's state and handle state/supersedes/retraction side effects."""
    data_root = Path(root)
    ts = ES.normalize_utc(timestamp) if timestamp else ES.now_utc()
    if stale_reason not in ES.STALE_REASONS:
        raise ES.EntryValidationError(f"invalid stale_reason: {stale_reason!r}")

    with write_lock(data_root):
        con = _connect_rw(db_path(data_root))
        try:
            _ensure_schema(con)
            con.execute("BEGIN IMMEDIATE")
            if new_state == "confirmed":
                res = confirm_entry_tx(con, entry_id, reviewer=reviewer, ts=ts)
                con.execute("COMMIT")
                return res

            row = con.execute("SELECT * FROM entries WHERE id = ?", (entry_id,)).fetchone()
            if row is None:
                raise StoreError(f"unknown entry: {entry_id!r}")
            old_state = row["state"]
            if new_state not in _ALLOWED_TRANSITIONS.get(old_state, set()):
                raise StoreError(f"invalid transition {old_state} -> {new_state} for {entry_id}")

            if new_state == "rejected":
                con.execute(
                    "UPDATE entries SET state = 'rejected', reviewed_at = ?, reviewed_by = ?, "
                    "stale_reason = '' WHERE id = ?",
                    (ts, reviewer, entry_id),
                )
            elif new_state == "superseded":
                con.execute(
                    "UPDATE entries SET state = 'superseded', superseded_at = ? WHERE id = ?",
                    (ts, entry_id),
                )
            elif new_state == "stale":
                con.execute(
                    "UPDATE entries SET state = 'stale', stale_reason = ? WHERE id = ?",
                    (stale_reason or "expired", entry_id),
                )

            cascade_seeds: list[str] = []
            if old_state == "confirmed" and new_state in ("stale", "superseded", "rejected"):
                cascade_seeds.append(entry_id)

            cascaded_ids: list[str] = []
            if cascade_seeds:
                from lydite import invalidation

                cascaded_ids = invalidation.cascade_dependents_tx(con, cascade_seeds)
            _delete_embeddings_tx(con, [entry_id, *cascaded_ids])

            con.execute("COMMIT")
            return {
                "id": entry_id,
                "from_state": old_state,
                "state": new_state,
                "superseded_ids": [],
                "cascaded_ids": cascaded_ids,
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


def _trusted_evidence_sources(ent: dict) -> tuple[list[dict], set[tuple[str, str]]]:
    """Quarantine post-hoc `EXTERNAL_UNTRUSTED` duplicate source rows & their `(agent, session)` keys on non-external entries."""
    sources = list(ent.get("sources") or ())
    if not sources:
        return [], set()
    ent_mask = int(ent.get("ifc_taint_mask") if ent.get("ifc_taint_mask") is not None else taint_for_origin(ent.get("origin", "")))
    if (ent_mask & (TAINT_EXTERNAL_UNTRUSTED | TAINT_LEGACY_UNATTESTED)) != 0 or ent.get("origin") == "external_doc":
        return sources, set()
    trusted: list[dict] = []
    quarantined_sessions: set[tuple[str, str]] = set()
    for s in sources:
        stm = int(s.get("taint_mask") or 0) | taint_for_origin(s.get("origin", ""))
        if (stm & (TAINT_EXTERNAL_UNTRUSTED | TAINT_LEGACY_UNATTESTED)) != 0 or s.get("quarantined"):
            ag = str(s.get("agent") or "").strip()
            sess = str(s.get("session") or "").strip()
            if ag and sess:
                quarantined_sessions.add((ag, sess))
        else:
            trusted.append(s)
    return trusted, quarantined_sessions


def _row_to_entry(
    con: sqlite3.Connection,
    row: sqlite3.Row,
    *,
    include_quarantined_excerpts: bool = False,
) -> dict:
    d = dict(row)
    d["payload"] = json.loads(d["payload_json"]) if d.get("payload_json") else None
    ifc = evaluate_entry_ifc_ro(con, d["id"])
    ent_eff_mask = int(ifc["effective_taint_mask"])
    ent_is_non_ext = (ent_eff_mask & (TAINT_EXTERNAL_UNTRUSTED | TAINT_LEGACY_UNATTESTED)) == 0 and d.get("origin") != "external_doc"

    has_src_tm = _has_column_ro(con, "entry_sources", "taint_mask")
    if has_src_tm:
        src_rows = con.execute(
            "SELECT agent, session, ref, origin, proposed_at, content_sha256, excerpt, taint_mask "
            "FROM entry_sources WHERE entry_id = ? ORDER BY seq ASC",
            (d["id"],),
        ).fetchall()
    else:
        src_rows = con.execute(
            "SELECT agent, session, ref, origin, proposed_at, content_sha256, excerpt, 0 AS taint_mask "
            "FROM entry_sources WHERE entry_id = ? ORDER BY seq ASC",
            (d["id"],),
        ).fetchall()
    sources_list: list[dict] = []
    for r in src_rows:
        sd = dict(r)
        stm = int(sd.get("taint_mask") or 0) | taint_for_origin(sd["origin"])
        sd["taint_mask"] = stm
        is_quarantined = ent_is_non_ext and (stm & (TAINT_EXTERNAL_UNTRUSTED | TAINT_LEGACY_UNATTESTED)) != 0
        if is_quarantined:
            sd["quarantined"] = True
            if not include_quarantined_excerpts:
                sd["excerpt"] = ""
        sources_list.append(sd)
    d["sources"] = sources_list
    d["links"] = [
        dict(r)
        for r in con.execute(
            "SELECT from_id, to_id, rel_type, created_at FROM entry_links "
            "WHERE from_id = ? OR to_id = ? ORDER BY created_at ASC, from_id ASC, to_id ASC",
            (d["id"], d["id"]),
        ).fetchall()
    ]
    latest_ancs, history_ancs, active_rev = _fetch_entry_anchors_ro(con, d["id"])
    d["anchors"] = latest_ancs
    d["grounding_rev"] = active_rev
    d["anchor_history"] = history_ancs
    d["ifc_taint_mask"] = ent_eff_mask
    d["ifc_taint_labels"] = list(ifc["taint_labels"])
    if _has_table_ro(con, "entry_tags"):
        d["tags"] = [
            r["tag"]
            for r in con.execute(
                "SELECT tag FROM entry_tags WHERE entry_id = ? ORDER BY tag ASC",
                (d["id"],),
            ).fetchall()
        ]
    else:
        d["tags"] = []

    if d.get("state") in ("draft", "confirmed", "stale"):
        contested_rows = con.execute(
            "SELECT DISTINCT c.id "
            "FROM entry_links l "
            "JOIN entries c ON ("
            "  (l.rel_type = 'retracts' AND l.to_id = ? AND c.id = l.from_id) "
            "  OR (l.rel_type = 'contradicts' AND ("
            "    (l.from_id = ? AND c.id = l.to_id) OR (l.to_id = ? AND c.id = l.from_id)"
            "  ))"
            ") "
            "WHERE c.state IN ('draft', 'confirmed') "
            "AND NOT (c.state = 'draft' AND c.origin = 'external_doc') "
            "ORDER BY c.id ASC",
            (d["id"], d["id"], d["id"]),
        ).fetchall()
        d["contested_by"] = [r["id"] for r in contested_rows]
    else:
        d["contested_by"] = []
    d["contested"] = bool(d["contested_by"])
    d["event_time"] = d.get("event_time") or ""
    d["effective_event_time"] = d["event_time"] or d["valid_from"]
    return d


def get_entry(
    root: Path | str,
    entry_id: str,
    *,
    include_evidence: bool | str = False,
    evidence_query: str = "",
    include_quarantined_excerpts: bool = False,
) -> dict | None:
    """Read-only fetch of one entry with all sources, links, anchors, tags, and optional evidence."""
    if not isinstance(include_evidence, bool) and include_evidence != "excerpt":
        raise ES.EntryValidationError("include_evidence must be a boolean or 'excerpt'")
    db = db_path(root)
    if not db.is_file():
        return None
    con = None
    ent: dict | None = None
    try:
        con = _connect_ro(db)
        with _ro_snapshot(con):
            row = con.execute("SELECT * FROM entries WHERE id = ?", (entry_id,)).fetchone()
            if row is None:
                return None
            ent = _row_to_entry(con, row, include_quarantined_excerpts=include_quarantined_excerpts)
    except sqlite3.DatabaseError:
        return None
    finally:
        if con is not None:
            con.close()
    if ent is not None and include_evidence:
        from lydite import transcripts

        trusted_srcs, quar_sessions = _trusted_evidence_sources(ent)
        if include_evidence == "excerpt":
            ev_list = transcripts.fetch_entry_evidence_ro(
                root,
                trusted_srcs,
                query=evidence_query or ent["text"],
                allow_transcript_lookup=False,
                quarantined_sessions=quar_sessions,
            )
            if ev_list:
                ent["evidence"] = ev_list
        else:
            has_ext_taint = (int(ent.get("ifc_taint_mask") or 0) & (TAINT_EXTERNAL_UNTRUSTED | TAINT_LEGACY_UNATTESTED)) != 0
            ent["evidence"] = transcripts.fetch_entry_evidence_ro(
                root,
                trusted_srcs,
                query=evidence_query or ent["text"],
                allow_transcript_lookup=(ent["state"] == "confirmed" and ent["origin"] != "external_doc" and not has_ext_taint),
                quarantined_sessions=quar_sessions,
            )
    return ent


_OUTER_PUNCT = ".,?!:;()[]{}<>\"'，。？！：；（）【】《》“”‘’"
_SEARCH_STOPWORDS = frozenset({
    "a", "an", "the", "is", "are", "was", "were", "be", "been", "being",
    "do", "does", "did", "have", "has", "had", "to", "of", "in", "on", "at",
    "for", "with", "by", "from", "as", "into", "about", "and", "or", "but",
    "if", "so", "that", "this", "these", "those", "it", "its", "my", "your",
    "our", "their", "his", "her", "i", "me", "we", "you", "he", "she", "they",
    "what", "which", "who", "whom", "whose", "where", "when", "why", "how",
    "can", "could", "should", "would", "will", "just", "now", "currently",
    "still", "any", "some", "all", "many", "much", "please", "tell", "give",
    "show", "list", "get", "there", "than", "then",
})

_TEMPORAL_QUERY_RE = re.compile(
    r"(?:"
    r"\b(?:when\s+(?:did|was|were|will|is|have|had)|what\s+(?:date|time|year|month|day)|"
    r"before\s+or\s+after|earlier\s+or\s+later|"
    r"which\s+(?:came|happened|was)\s+(?:first|earlier|later|before|after)|"
    r"chronological|order\s+of|sequence\s+of|how\s+long|"
    r"how\s+many\s+(?:days|weeks|months|years)|(?:days|weeks|months|years)\s+between|"
    r"first\s+time|last\s+time|most\s+recent|earliest|since\s+when)\b"
    r"|(?:什么时候|哪一天|哪一年|哪个月|几月几号|之前还是之后|先还是后|先后顺序|时间顺序|隔了多久|多久|多少天|多少周|多少个月|多少年|第一次|最后一次|最近一次|最早)"
    r")",
    re.IGNORECASE,
)
_AGGREGATION_QUERY_RE = re.compile(
    r"(?:"
    r"\b(?:how\s+many|total\s+(?:number|amount|spent|cost|count|items)|count\s+of|"
    r"in\s+total|altogether|sum\s+of|how\s+much\s+(?:did|have)\s+i\s+(?:spend|spent|paid|pay)|"
    r"list\s+all|every\s+time|(?:which|what)\s+\w+(?:\s+\w+)?\s+have\s+i)\b"
    r"|(?:多少个|多少次|多少本|多少家|多少篇|多少项|总共|一共|总计|累计|合计|列举所有|全部列出|去过哪些|买过哪些|看过哪些)"
    r")",
    re.IGNORECASE,
)
_BROAD_SUMMARY_QUERY_RE = re.compile(
    r"(?:"
    r"\b(?:summarize|summary|overview|brief\s+me|current\s+status|all\s+active|"
    r"active\s+todos?|to-?do\s+list|shopping\s+list|checklist|"
    r"what\s+are\s+my\s+(?:current|main|key|active|favorite)|"
    r"give\s+me\s+(?:a\s+|an\s+|some\s+)?(?:summary|overview|recap|recommendations?|suggestions?|ideas|advice|tips|options)|"
    r"recommend(?:ation|ations)?\b|suggest(?:ion|ions)?\b|"
    r"(?:can|could|would)\s+you\s+(?:recommend|suggest|help\s+me\s+(?:plan|choose|pick|draft|write|design|prepare)|draft|outline)|"
    r"help\s+me\s+(?:plan|choose|pick|draft|write|brainstorm|organize|prepare)|"
    r"(?:what|how|which\s+\w+)\s+(?:should|could|would)\s+(?:i|we)\b|"
    r"based\s+on\s+(?:my|what\s+you\s+know)|fit(?:s)?\s+my\s+(?:preferences?|schedule|budget|needs|style|diet)|"
    r"(?:i['\u2019]?m|i\s+am)\s+(?:planning|looking\s+for|thinking\s+(?:of|about)|preparing|trying\s+to|working\s+on|considering)\b|"
    r"what\s+do\s+you\s+think|any\s+(?:thoughts|ideas|tips|advice|suggestions)|pros\s+and\s+cons|"
    r"(?:work\s+best|suit(?:able)?)\s+for\s+me|tailored\s+to\s+me|"
    r"tell\s+me\s+about\s+my\s+(?:preferences?|hobbies|projects?|routine|setup|goals|background))\b"
    r"|^\s*(?:write|draft|create|generate|design|compose|prepare|build|outline)\s+(?:a|an|my|some|the)\b"
    r"|(?:总结|汇总|概览|待办清单|当前状态|目前有哪些|推荐|建议|适合我|帮我规划|帮我制定|帮我起草|帮我挑选|帮我写|起草一份|根据我的|我应该怎么|我该怎么|怎么规划|我正在准备|我打算|有什么想法)"
    r")",
    re.IGNORECASE,
)
_DETAIL_SIGNAL_QUERY_RE = re.compile(
    r"(?:"
    r"^\s*(?:do|does|did|have|has|had|is|are|am|was|were|can|could)\s+(?:i|we|my|our|the|there|he|she|they|it)\b|"
    r"\b(?:what|who|where|which|why|how|exact|specific|number|amount|price|cost|port|version|"
    r"address|email|phone|score|rate|limit|budget|salary|deadline|update|updated|"
    r"changed|instead|previous|originally|latest|name\s+of)\b"
    r"|(?:什么|谁|哪里|哪个|哪家|为什么|怎么|多少|几号|改成|原本|现在是|最新|有没有|是不是|是否)|(?:吗|呢)\s*[?？]?$"
    r")",
    re.IGNORECASE,
)
_SORT_BY_OPTIONS = ("relevance", "event_time_asc", "event_time_desc")


def classify_query_intent(query: str) -> dict:
    """Deterministic zero-LLM query-intent classifier for adaptive evidence, aggregation, and temporal recall."""
    q = (query or "").replace("\x00", "").strip()
    if not q:
        return {
            "intent": "empty",
            "include_evidence": False,
            "evidence_mode": "none",
            "is_aggregation": False,
            "is_temporal": False,
            "min_limit": 0,
        }
    if _TEMPORAL_QUERY_RE.search(q):
        return {
            "intent": "temporal",
            "include_evidence": True,
            "evidence_mode": "full",
            "is_aggregation": False,
            "is_temporal": True,
            "min_limit": 12,
        }
    if _AGGREGATION_QUERY_RE.search(q):
        return {
            "intent": "aggregation",
            "include_evidence": "excerpt",
            "evidence_mode": "excerpt",
            "is_aggregation": True,
            "is_temporal": False,
            "min_limit": 24,
        }
    if _BROAD_SUMMARY_QUERY_RE.search(q):
        return {
            "intent": "broad_summary",
            "include_evidence": False,
            "evidence_mode": "none",
            "is_aggregation": False,
            "is_temporal": False,
            "min_limit": 0,
        }
    if _DETAIL_SIGNAL_QUERY_RE.search(q):
        return {
            "intent": "specific_detail",
            "include_evidence": True,
            "evidence_mode": "full",
            "is_aggregation": False,
            "is_temporal": False,
            "min_limit": 0,
        }
    return {
        "intent": "keyword",
        "include_evidence": False,
        "evidence_mode": "none",
        "is_aggregation": False,
        "is_temporal": False,
        "min_limit": 0,
    }


def _escape_like(s: str) -> str:
    return s.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _clean_search_token(tok: str) -> str:
    cleaned = tok.strip(_OUTER_PUNCT)
    if (
        len(cleaned) >= 4
        and (cleaned.endswith("'s") or cleaned.endswith("\u2019s"))
        and not any(ch in cleaned for ch in ("/", "\\", "_", "%", ":"))
    ):
        cleaned = cleaned[:-2]
    return cleaned


def _fts_quote(tok: str) -> str:
    return '"' + tok.replace('"', '""') + '"'


def _fts_and_literal(toks: list[str]) -> str:
    return " AND ".join(_fts_quote(t) for t in toks) or '""'


def _fts_or_literal(toks: list[str], *, max_tokens: int = 16) -> str:
    return " OR ".join(_fts_quote(t) for t in toks[:max_tokens]) or '""'


def _fts_literal(query: str) -> str:
    toks = [t for t in query.split() if t]
    return _fts_and_literal(toks)


def _fts_bm25_expr(con: sqlite3.Connection) -> str:
    _ = con
    return "bm25(entries_fts, 0.0, 1.8, 2.0, 1.0, 0.8)"


def _prepare_search_tokens(query: str) -> dict:
    raw_toks = [t for t in query.split() if t]
    clean_toks = [ct for ct in (_clean_search_token(t) for t in raw_toks) if ct]
    if not clean_toks:
        clean_toks = raw_toks
    dedup_clean: list[str] = []
    seen_cf: set[str] = set()
    for t in clean_toks:
        cf = t.casefold()
        if cf not in seen_cf:
            seen_cf.add(cf)
            dedup_clean.append(t)

    non_stop = [t for t in dedup_clean if t.casefold() not in _SEARCH_STOPWORDS]
    ge3_all = [t for t in dedup_clean if len(t) >= 3]
    ge3_content = [t for t in ge3_all if t.casefold() not in _SEARCH_STOPWORDS]
    short_non_stop = [t for t in dedup_clean if len(t) < 3 and t.casefold() not in _SEARCH_STOPWORDS]
    return {
        "raw": raw_toks,
        "clean": clean_toks,
        "dedup": dedup_clean,
        "non_stop": non_stop or dedup_clean,
        "ge3_all": ge3_all,
        "ge3_content": ge3_content or ge3_all,
        "short_non_stop": short_non_stop,
    }


def _should_run_or_fallback(q: str, tokinfo: dict) -> bool:
    """Allow BM25 OR fallback for natural-language questions or 4+ content-term queries."""
    if len(tokinfo["ge3_content"]) < 2:
        return False
    if "?" in q or "？" in q:
        return True
    if len(tokinfo["dedup"]) > len(tokinfo["non_stop"]):
        return True
    return len(tokinfo["ge3_content"]) >= 4


def _validate_filter_seq(values, allowed, field):
    if values is None:
        return None
    if not isinstance(values, (list, tuple)):
        raise ES.EntryValidationError(f"{field} filter must be an array/list, got {type(values).__name__}")
    items = list(values)
    for v in items:
        if not isinstance(v, str) or v not in allowed:
            raise ES.EntryValidationError(f"invalid {field} filter value: {v!r}")
    return items


def _build_filter_sql(
    *,
    kinds: list[str] | tuple[str, ...] | None = None,
    states: list[str] | tuple[str, ...] | None = None,
    origins: list[str] | tuple[str, ...] | None = None,
    project: str | None = None,
    as_of: str | None = None,
    now: str | None = None,
    event_after: str | None = None,
    event_before: str | None = None,
    has_event_time_col: bool = True,
    alias: str = "e",
) -> tuple[str, list]:
    kinds = _validate_filter_seq(kinds, ES.KINDS, "kinds")
    states = _validate_filter_seq(states, ES.STATES, "states")
    origins = _validate_filter_seq(origins, ES.ORIGINS, "origins")
    clauses = []
    params: list = []
    if as_of is not None:
        ts = ES.normalize_utc(as_of)
        clauses.append(
            f"{alias}.state IN ('confirmed', 'superseded', 'stale') "
            f"AND {alias}.reviewed_at != '' AND {alias}.reviewed_at <= ? "
            f"AND {alias}.valid_from <= ? "
            f"AND ({alias}.valid_until IS NULL OR {alias}.valid_until >= ?) "
            f"AND ({alias}.superseded_at IS NULL OR {alias}.superseded_at > ?)"
        )
        params.extend([ts, ts, ts, ts])
    else:
        eff_states = list(states) if states is not None else ["confirmed"]
        if not eff_states:
            clauses.append("1 = 0")
        else:
            ph = ", ".join("?" for _ in eff_states)
            clauses.append(f"{alias}.state IN ({ph})")
            params.extend(eff_states)
            if any(s in {"confirmed", "draft"} for s in eff_states):
                eff_now = ES.normalize_utc(now) if now else ES.now_utc()
                clauses.append(
                    f"({alias}.state NOT IN ('confirmed', 'draft') "
                    f"OR {alias}.valid_until IS NULL OR {alias}.valid_until >= ?)"
                )
                params.append(eff_now)

    if kinds:
        ph = ", ".join("?" for _ in kinds)
        clauses.append(f"{alias}.kind IN ({ph})")
        params.extend(kinds)
    if origins:
        ph = ", ".join("?" for _ in origins)
        clauses.append(f"{alias}.origin IN ({ph})")
        params.extend(origins)
    if project is not None:
        clauses.append(f"{alias}.project = ?")
        params.append(project)
    if event_after is not None or event_before is not None:
        ev_expr = (
            f"COALESCE(NULLIF({alias}.event_time, ''), {alias}.valid_from, {alias}.recorded_at)"
            if has_event_time_col
            else f"COALESCE({alias}.valid_from, {alias}.recorded_at)"
        )
        if event_after is not None:
            clauses.append(f"{ev_expr} >= ?")
            params.append(ES.parse_time_bound(event_after, end_of_period=False))
        if event_before is not None:
            clauses.append(f"{ev_expr} <= ?")
            params.append(ES.parse_time_bound(event_before, end_of_period=True))
    return (" AND ".join(clauses) if clauses else "1 = 1"), params


_PROC_TEXT_EXPR = (
    "CASE WHEN e.payload_json IS NULL THEN '' "
    "ELSE COALESCE(json_extract(e.payload_json, '$.trigger'), '') || ' ' || "
    "COALESCE((SELECT group_concat(value, ' ') FROM json_each(e.payload_json, '$.steps')), '') END"
)


def _like_pred_for_tok() -> str:
    return (
        "(LOWER(e.name) LIKE LOWER(?) ESCAPE '\\' "
        "OR LOWER(e.text) LIKE LOWER(?) ESCAPE '\\' "
        "OR LOWER(e.why) LIKE LOWER(?) ESCAPE '\\' "
        f"OR LOWER({_PROC_TEXT_EXPR}) LIKE LOWER(?) ESCAPE '\\')"
    )


def _collect_lexical_rows_ro(
    con: sqlite3.Connection,
    q: str,
    *,
    where_sql: str,
    where_params: list,
    drifted_confirmed: set[str],
    includes_non_active: bool,
    target_limit: int,
    force_or_fallback: bool = False,
    sort_by: str = "relevance",
    has_event_time_col: bool = True,
) -> tuple[list[sqlite3.Row], int]:
    """Run staged lexical search (strict AND first, IDF-weighted BM25 OR fallback)."""
    out_rows: list[sqlite3.Row] = []
    seen_ids: set[str] = set()

    def _append_cur(cur: sqlite3.Cursor) -> bool:
        for r in cur:
            eid = r["id"]
            if eid in seen_ids:
                continue
            if r["state"] == "confirmed" and eid in drifted_confirmed:
                continue
            seen_ids.add(eid)
            out_rows.append(r)
            if len(out_rows) >= target_limit:
                return True
        return False

    if not q:
        ev_expr = (
            "COALESCE(NULLIF(e.event_time, ''), e.valid_from, e.recorded_at)"
            if has_event_time_col
            else "COALESCE(e.valid_from, e.recorded_at)"
        )
        if sort_by == "event_time_asc":
            order_sql = f"{ev_expr} ASC, e.id ASC"
        elif sort_by == "event_time_desc":
            order_sql = f"{ev_expr} DESC, e.id DESC"
        else:
            order_sql = "e.recorded_at DESC, e.id ASC"
        cur = con.execute(
            f"SELECT e.* FROM entries e WHERE {where_sql} ORDER BY {order_sql}",
            where_params,
        )
        _append_cur(cur)
        return out_rows, len(out_rows)

    tokinfo = _prepare_search_tokens(q)
    dedup_toks = tokinfo["dedup"]
    non_stop = tokinfo["non_stop"]
    ge3_all = tokinfo["ge3_all"]
    ge3_content = tokinfo["ge3_content"]
    short_non_stop = tokinfo["short_non_stop"]
    pred = _like_pred_for_tok()

    def _run_like_and(toks_in: list[str]) -> bool:
        if not toks_in:
            return len(out_rows) >= target_limit
        like_clauses = []
        like_params = []
        for tok in toks_in:
            pat = f"%{_escape_like(tok)}%"
            like_clauses.append(pred)
            like_params.extend([pat, pat, pat, pat])
        like_sql = " AND ".join(like_clauses)
        cur = con.execute(
            f"SELECT e.* FROM entries e WHERE {like_sql} AND {where_sql} "
            "ORDER BY e.recorded_at DESC, e.id ASC",
            [*like_params, *where_params],
        )
        return _append_cur(cur)

    allow_or = _should_run_or_fallback(q, tokinfo) or (force_or_fallback and bool(ge3_content or non_stop))
    if includes_non_active or not ge3_all:
        _run_like_and(dedup_toks)
        if len(out_rows) < target_limit and non_stop != dedup_toks:
            _run_like_and(non_stop)
        strict_count = len(out_rows)
        if len(out_rows) < target_limit and allow_or:
            or_toks = non_stop[:16]
            case_terms = []
            or_clauses = []
            score_params = []
            or_params = []
            for tok in or_toks:
                pat = f"%{_escape_like(tok)}%"
                case_terms.append(f"(CASE WHEN {pred} THEN 1 ELSE 0 END)")
                score_params.extend([pat, pat, pat, pat])
                or_clauses.append(pred)
                or_params.extend([pat, pat, pat, pat])
            hit_score_sql = " + ".join(case_terms)
            or_sql = " OR ".join(or_clauses)
            cur = con.execute(
                f"SELECT e.* FROM entries e WHERE ({or_sql}) AND {where_sql} "
                f"ORDER BY ({hit_score_sql}) DESC, e.recorded_at DESC, e.id ASC",
                [*or_params, *where_params, *score_params],
            )
            _append_cur(cur)
        return out_rows, strict_count

    bm25_expr = _fts_bm25_expr(con)

    def _run_fts(fts_match: str) -> bool:
        cur = con.execute(
            f"SELECT e.* FROM entries_fts f JOIN entries e ON e.id = f.entry_id "
            f"WHERE entries_fts MATCH ? AND {where_sql} "
            f"ORDER BY {bm25_expr} ASC, e.recorded_at DESC, e.id ASC",
            [fts_match, *where_params],
        )
        return _append_cur(cur)

    # Stage 1: strict AND (exact lexical match takes priority)
    if short_non_stop:
        _run_like_and(non_stop)
        strict_count = len(out_rows)
        if len(out_rows) < target_limit and ge3_content:
            _run_fts(_fts_and_literal(ge3_content))
    else:
        if len(ge3_all) == len(dedup_toks):
            _run_fts(_fts_and_literal(ge3_all))
        if len(out_rows) < target_limit and (len(ge3_all) != len(dedup_toks) or ge3_content != ge3_all):
            _run_fts(_fts_and_literal(ge3_content))
        strict_count = len(out_rows)

    # Stage 2: IDF-weighted BM25 OR fallback across >=3-char content tokens
    if len(out_rows) < target_limit and allow_or:
        _run_fts(_fts_or_literal(ge3_content))

    return out_rows, strict_count


def _proc_substring_score(p: dict, toks: list[str], *, base: float) -> float | None:
    payload = json.loads(p["payload_json"]) if p.get("payload_json") else {}
    trigger = str(payload.get("trigger") or "")
    steps = " ".join(str(s) for s in (payload.get("steps") or []))
    fields = (
        ((p.get("name") or "").casefold(), 1.8),
        (p.get("text", "").casefold(), 2.0),
        (trigger.casefold(), 2.0),
        (p.get("why", "").casefold(), 1.0),
        (steps.casefold(), 1.0),
    )
    total_weight = 0.0
    for tok in toks:
        tf = tok.casefold()
        tok_hit = sum(w for fval, w in fields if tf in fval)
        if tok_hit == 0.0:
            return None
        total_weight += tok_hit
    return base + total_weight


_EXPANDABLE_LINK_TYPES = ("related_to", "depends_on", "derived_from")
_TAG_HOP_MIN_DF = 2
_TAG_HOP_MAX_DF = 8
_STRONG_VEC_PROTECT_SIM = 0.75
_CONFIDENT_VEC_SIM = 0.55


def _expand_1hop_neighbors_ro(
    con: sqlite3.Connection,
    direct_rows: list[sqlite3.Row],
    *,
    protected_ids: set[str],
    eff_limit: int,
    where_sql: str,
    where_params: list,
    drifted_confirmed: set[str],
) -> list[sqlite3.Row]:
    if not direct_rows:
        return direct_rows[:eff_limit]
    seeds = direct_rows[: min(len(direct_rows), 5)]
    seed_ids = [r["id"] for r in seeds]
    seed_rank = {eid: idx for idx, eid in enumerate(seed_ids)}
    seed_ph = ", ".join("?" for _ in seed_ids)
    rel_ph = ", ".join("?" for _ in _EXPANDABLE_LINK_TYPES)
    link_rows = con.execute(
        f"SELECT l.from_id, l.to_id, e.* "
        f"FROM entry_links l "
        f"JOIN entries e ON ("
        f"(l.from_id IN ({seed_ph}) AND e.id = l.to_id) "
        f"OR (l.to_id IN ({seed_ph}) AND e.id = l.from_id)"
        f") "
        f"WHERE l.rel_type IN ({rel_ph}) AND {where_sql}",
        [*seed_ids, *seed_ids, *_EXPANDABLE_LINK_TYPES, *where_params],
    ).fetchall()

    best_rank: dict[str, tuple[int, int, int]] = {}
    row_by_id: dict[str, sqlite3.Row] = {}
    direct_ids = {r["id"] for r in direct_rows}
    for lr in link_rows:
        eid = lr["id"]
        if eid in direct_ids:
            continue
        if lr["state"] == "confirmed" and eid in drifted_confirmed:
            continue
        r_from = seed_rank.get(lr["from_id"], 999)
        r_to = seed_rank.get(lr["to_id"], 999)
        rank = (0, 0, min(r_from, r_to))
        if eid not in best_rank or rank < best_rank[eid]:
            best_rank[eid] = rank
            row_by_id[eid] = lr

    # Selective shared-tag 1-hop expansion (IDF-pruned: 2 <= doc_freq <= 8 within authorized scope).
    if _has_table_ro(con, "entry_tags"):
        sel_tag_rows = con.execute(
            f"SELECT t.tag "
            f"FROM entry_tags t "
            f"JOIN entries e ON e.id = t.entry_id "
            f"WHERE t.tag IN (SELECT DISTINCT tag FROM entry_tags WHERE entry_id IN ({seed_ph})) "
            f"AND {where_sql} "
            f"GROUP BY t.tag "
            f"HAVING COUNT(DISTINCT t.entry_id) BETWEEN ? AND ?",
            [*seed_ids, *where_params, _TAG_HOP_MIN_DF, _TAG_HOP_MAX_DF],
        ).fetchall()
        sel_tags = [r["tag"] for r in sel_tag_rows]
        if sel_tags:
            tag_ph = ", ".join("?" for _ in sel_tags)
            tag_rows = con.execute(
                f"SELECT st.entry_id AS _seed_id, st.tag AS _shared_tag, e.* "
                f"FROM entry_tags st "
                f"JOIN entry_tags nt ON nt.tag = st.tag AND nt.entry_id != st.entry_id "
                f"JOIN entries e ON e.id = nt.entry_id "
                f"WHERE st.entry_id IN ({seed_ph}) AND st.tag IN ({tag_ph}) AND {where_sql}",
                [*seed_ids, *sel_tags, *where_params],
            ).fetchall()
            tag_shared_sets: dict[str, set[str]] = {}
            tag_seed_best: dict[str, int] = {}
            tag_row_by_id: dict[str, sqlite3.Row] = {}
            for tr in tag_rows:
                eid = tr["id"]
                if eid in direct_ids or eid in row_by_id:
                    continue
                if tr["state"] == "confirmed" and eid in drifted_confirmed:
                    continue
                tag_shared_sets.setdefault(eid, set()).add(tr["_shared_tag"])
                sr = seed_rank.get(tr["_seed_id"], 999)
                if eid not in tag_seed_best or sr < tag_seed_best[eid]:
                    tag_seed_best[eid] = sr
                tag_row_by_id.setdefault(eid, tr)
            for eid, tr in tag_row_by_id.items():
                best_rank[eid] = (1, -len(tag_shared_sets[eid]), tag_seed_best[eid])
                row_by_id[eid] = tr

    if not row_by_id:
        return direct_rows[:eff_limit]

    neighbors = list(row_by_id.values())
    neighbors.sort(key=lambda r: r["id"])
    neighbors.sort(key=lambda r: r["recorded_at"], reverse=True)
    neighbors.sort(key=lambda r: best_rank[r["id"]])

    capped_direct = direct_rows[:eff_limit]
    if len(capped_direct) < eff_limit:
        return [*capped_direct, *neighbors[: eff_limit - len(capped_direct)]]

    keep_indices = {
        i
        for i, r in enumerate(capped_direct)
        if i < (eff_limit + 1) // 2 or r["id"] in protected_ids
    }
    head = [r for i, r in enumerate(capped_direct) if i in keep_indices]
    tail_slots = eff_limit - len(head)
    if tail_slots <= 0:
        return capped_direct
    hop_take = neighbors[:tail_slots]
    used_slots = len(head) + len(hop_take)
    backfill = [r for i, r in enumerate(capped_direct) if i not in keep_indices]
    return [*head, *hop_take, *backfill[: eff_limit - used_slots]]


def _compute_reconsolidation_in_snapshot_ro(
    con: sqlite3.Connection,
    query: str,
    *,
    eval_res: dict,
    kinds: list[str] | tuple[str, ...] | None = None,
    origins: list[str] | tuple[str, ...] | None = None,
    project: str | None = None,
    event_after: str | None = None,
    event_before: str | None = None,
    has_ev_col: bool = True,
    limit: int = 5,
) -> tuple[list[dict], set[str]]:
    from lydite import invalidation

    suppressed: dict[str, str] = eval_res["suppressed"]
    diagnostics: dict[str, list[dict]] = eval_res["diagnostics"]

    # 1. Full-scope session suppression across ALL live-suppressed confirmed entries AND persisted stale entries
    # (independent of cue display `limit` or query lexical ranking truncation).
    if project is not None:
        stale_rows = con.execute(
            "SELECT id FROM entries WHERE state = 'stale' AND project = ?",
            (project,),
        ).fetchall()
    else:
        stale_rows = con.execute("SELECT id FROM entries WHERE state = 'stale'").fetchall()
    all_suppressed_ids = sorted(set(suppressed.keys()) | {r["id"] for r in stale_rows})
    suppressed_sessions: set[str] = set()
    for batch in invalidation._chunks(all_suppressed_ids):
        ph_s = ", ".join("?" for _ in batch)
        for sr in con.execute(
            f"SELECT DISTINCT session FROM entry_sources WHERE entry_id IN ({ph_s}) AND session != ''",
            batch,
        ).fetchall():
            suppressed_sessions.add(sr["session"])

    # 2. Filtered, leak-free reconsolidation cues matching caller's `kinds`/`origins`/event-time filters
    q = (query or "").replace("\x00", "").strip()
    # Task holds still suppress transcript fallback. They are not broken file anchors.
    cue_eligible = {eid: reason for eid, reason in suppressed.items()
                    if reason not in ("not_yet_valid", "task_override")}
    if not q or not cue_eligible:
        return [], suppressed_sessions

    cue_where_sql, cue_where_params = _build_filter_sql(
        kinds=kinds,
        states=["confirmed"],
        origins=origins,
        project=project,
        as_of=None,
        now=None,
        event_after=event_after,
        event_before=event_before,
        has_event_time_col=has_ev_col,
        alias="e",
    )
    cand_rows, _ = _collect_lexical_rows_ro(
        con,
        q,
        where_sql=cue_where_sql,
        where_params=cue_where_params,
        drifted_confirmed=set(),
        includes_non_active=False,
        target_limit=max(len(cue_eligible) + limit * 4, 32),
        force_or_fallback=True,
        has_event_time_col=has_ev_col,
    )
    matched_suppressed = [r for r in cand_rows if r["id"] in cue_eligible][: max(1, int(limit))]
    cues: list[dict] = []
    for r in matched_suppressed:
        eid = r["id"]
        safe_diags = [
            {
                "grounding_rev": d["grounding_rev"],
                "rel_path": d["rel_path"],
                "anchor_kind": d["anchor_kind"],
                "selector": d["selector"],
                "verdict": d["verdict"],
                "status": d["status"],
                "reason": d["reason"],
                "delta": d["delta"],
            }
            for d in diagnostics.get(eid, [])
        ]
        cues.append(
            {
                "entry_id": eid,
                "kind": r["kind"],
                "name": r["name"],
                "status": cue_eligible[eid],
                "anchor_diagnostics": safe_diags,
            }
        )
    return cues, suppressed_sessions


def search_entries(
    root: Path | str,
    query: str = "",
    *,
    kinds: list[str] | tuple[str, ...] | None = None,
    states: list[str] | tuple[str, ...] | None = None,
    origins: list[str] | tuple[str, ...] | None = None,
    project: str | None = None,
    as_of: str | None = None,
    now: str | None = None,
    limit: int = 12,
    live_check: bool = True,
    use_vectors: bool | None = None,
    embed_fn=None,
    embed_model: str | None = None,
    expand_hops: int = 0,
    include_evidence: bool | str = False,
    evidence_top_k: int | None = None,
    adaptive_limit: bool = False,
    event_after: str | None = None,
    event_before: str | None = None,
    sort_by: str = "relevance",
    recon_out: dict | None = None,
) -> list[dict]:
    """Read-only search over `entries` (FTS5 trigram + RRF vector hybrid + 1-hop links/tags + intent/temporal routing)."""
    if isinstance(expand_hops, bool) or not isinstance(expand_hops, int) or expand_hops not in (0, 1):
        raise ES.EntryValidationError("expand_hops must be 0 or 1")
    if not isinstance(include_evidence, bool) and include_evidence not in ("auto", "excerpt"):
        raise ES.EntryValidationError("include_evidence must be a boolean, 'excerpt', or 'auto'")
    if evidence_top_k is not None and (
        isinstance(evidence_top_k, bool) or not isinstance(evidence_top_k, int) or evidence_top_k < 1
    ):
        raise ES.EntryValidationError("evidence_top_k must be a positive integer")
    if not isinstance(adaptive_limit, bool):
        raise ES.EntryValidationError("adaptive_limit must be a boolean")
    if not isinstance(sort_by, str) or sort_by not in _SORT_BY_OPTIONS:
        raise ES.EntryValidationError(f"sort_by must be one of {_SORT_BY_OPTIONS} (got {sort_by!r})")

    q = (query or "").replace("\x00", "").strip()
    intent_info = classify_query_intent(q)
    eff_limit = max(1, int(limit))
    if adaptive_limit and intent_info["min_limit"] > 0:
        eff_limit = min(50, max(eff_limit, int(intent_info["min_limit"])))

    # Validate filters eagerly (even if entries.db does not exist yet).
    _build_filter_sql(
        kinds=kinds,
        states=states,
        origins=origins,
        project=project,
        as_of=as_of,
        now=now,
        event_after=event_after,
        event_before=event_before,
        alias="e",
    )
    eff_states = _validate_filter_seq(states, ES.STATES, "states")
    eff_states_set = set(eff_states) if eff_states is not None else {"confirmed"}
    db = db_path(root)
    if not db.is_file():
        return []
    con = None
    results: list[dict] = []
    strict_ids: set[str] = set()
    lexical_ids: set[str] = set()
    vec_sim_map: dict[str, float] = {}
    try:
        con = _connect_ro(db)
        with _ro_snapshot(con):
            has_ev_col = _has_column_ro(con, "entries", "event_time")
            where_sql, where_params = _build_filter_sql(
                kinds=kinds,
                states=states,
                origins=origins,
                project=project,
                as_of=as_of,
                now=now,
                event_after=event_after,
                event_before=event_before,
                has_event_time_col=has_ev_col,
                alias="e",
            )
            drifted_confirmed: set[str] = set()
            if live_check and as_of is None and "confirmed" in eff_states_set and "stale" not in eff_states_set:
                from lydite import invalidation

                eval_res = invalidation.evaluate_active_entries_ro(
                    con,
                    project=project,
                    include_global_preferences=(project is None),
                    now=now,
                )
                drifted_confirmed = set(eval_res["suppressed"].keys())
                if recon_out is not None:
                    cues, sup_sess = _compute_reconsolidation_in_snapshot_ro(
                        con,
                        q,
                        eval_res=eval_res,
                        kinds=kinds,
                        origins=origins,
                        project=project,
                        event_after=event_after,
                        event_before=event_before,
                        has_ev_col=has_ev_col,
                        limit=5,
                    )
                    recon_out["cues"] = cues
                    recon_out["suppressed_sessions"] = sup_sess

            want_vectors = False
            if q and as_of is None and use_vectors is not False:
                from lydite import vector_plugin

                want_vectors = (
                    use_vectors is True
                    or embed_fn is not None
                    or vector_plugin.is_configured(root)
                )

            includes_non_active = as_of is not None or bool(
                states and not set(states).issubset(set(ES.ACTIVE_STATES))
            )
            lex_pool_limit = max(eff_limit * 3, 30) if want_vectors else eff_limit
            rows, strict_count = _collect_lexical_rows_ro(
                con,
                q,
                where_sql=where_sql,
                where_params=where_params,
                drifted_confirmed=drifted_confirmed,
                includes_non_active=includes_non_active,
                target_limit=lex_pool_limit,
                force_or_fallback=(intent_info["is_aggregation"] or intent_info["is_temporal"]),
                sort_by=sort_by,
                has_event_time_col=has_ev_col,
            )

            strict_ids = {r["id"] for r in rows[:strict_count]}
            lexical_ids = {r["id"] for r in rows}
            protected_ids: set[str] = set(strict_ids)
            if want_vectors:
                auth_cur = con.execute(
                    f"SELECT e.id, e.state FROM entries e WHERE {where_sql}",
                    where_params,
                )
                authorized_ids = [
                    r["id"]
                    for r in auth_cur
                    if not (r["state"] == "confirmed" and r["id"] in drifted_confirmed)
                ]
                vec_fb: dict = {}
                vec_hits = vector_plugin.vector_rank_candidates_ro(
                    con,
                    authorized_ids,
                    q,
                    root=root,
                    embed_fn=embed_fn,
                    model=embed_model,
                    fallback_info=vec_fb,
                )
                if vec_fb.get("fallback"):
                    sys.stderr.write(
                        f"[lydite] vector search error ({vec_fb.get('error', 'unknown')}); "
                        "fell back to FTS5\n"
                    )
                if vec_hits:
                    vec_sim_map = {eid: round(float(sim), 4) for eid, sim in vec_hits}
                    protected_ids.update(
                        eid for eid, sim in vec_hits if sim >= _STRONG_VEC_PROTECT_SIM
                    )
                    fused = vector_plugin.rrf_fuse(
                        [r["id"] for r in rows],
                        vec_hits,
                        strict_count=strict_count,
                    )
                    fused_ids = [eid for eid, _score in fused[:eff_limit]]
                    row_by_id = {r["id"]: r for r in rows}
                    missing_ids = [eid for eid in fused_ids if eid not in row_by_id]
                    if missing_ids:
                        ph = ", ".join("?" for _ in missing_ids)
                        extra_rows = con.execute(
                            f"SELECT e.* FROM entries e WHERE e.id IN ({ph}) AND {where_sql}",
                            [*missing_ids, *where_params],
                        ).fetchall()
                        for er in extra_rows:
                            if not (er["state"] == "confirmed" and er["id"] in drifted_confirmed):
                                row_by_id[er["id"]] = er
                    rows = [row_by_id[eid] for eid in fused_ids if eid in row_by_id]

            if expand_hops == 1 and q and as_of is None and rows:
                rows = _expand_1hop_neighbors_ro(
                    con,
                    rows,
                    protected_ids=protected_ids,
                    eff_limit=eff_limit,
                    where_sql=where_sql,
                    where_params=where_params,
                    drifted_confirmed=drifted_confirmed,
                )

            results = [_row_to_entry(con, r) for r in rows[:eff_limit]]
    except sqlite3.DatabaseError:
        return []
    finally:
        if con is not None:
            con.close()

    if q and results:
        q_non_stop = _prepare_search_tokens(q)["non_stop"]
        for ent in results:
            hay = " ".join(
                [
                    ent.get("name") or "",
                    ent.get("text") or "",
                    ent.get("why") or "",
                    " ".join(ent.get("tags") or []),
                ]
            ).casefold()
            tok_hits = sum(1 for tok in q_non_stop if tok in hay)
            tok_overlap = round(tok_hits / len(q_non_stop), 4) if q_non_stop else 0.0
            ent["match_signals"] = {
                "lexical_tier": (
                    "strict"
                    if ent["id"] in strict_ids
                    else ("fallback" if ent["id"] in lexical_ids else "none")
                ),
                "vec_sim": vec_sim_map.get(ent["id"]),
                "token_overlap": tok_overlap,
            }

    if sort_by == "event_time_asc":
        results.sort(key=lambda ent: (ent["effective_event_time"], ent["id"]))
    elif sort_by == "event_time_desc":
        results.sort(key=lambda ent: (ent["effective_event_time"], ent["id"]), reverse=True)

    ref_ts = as_of or now
    if ref_ts and results and (intent_info["is_temporal"] or sort_by in ("event_time_asc", "event_time_desc")):
        try:
            ref_date = date.fromisoformat(ES.normalize_utc(ref_ts)[:10])
        except (ES.EntryValidationError, ValueError):
            ref_date = None
        if ref_date is not None:
            for ent in results:
                d_str = (ent.get("effective_event_time") or "")[:10]
                if len(d_str) == 10:
                    try:
                        ent["days_before_ref"] = (ref_date - date.fromisoformat(d_str)).days
                    except ValueError:
                        pass

    if include_evidence == "auto":
        ev_mode = intent_info["evidence_mode"]
    elif include_evidence == "excerpt":
        ev_mode = "excerpt"
    elif include_evidence is True:
        ev_mode = "full"
    else:
        ev_mode = "none"

    if ev_mode != "none" and results:
        from lydite import transcripts

        if include_evidence == "auto":
            eff_ev_cap = evidence_top_k if evidence_top_k is not None else (6 if ev_mode == "excerpt" else 4)
        else:
            eff_ev_cap = evidence_top_k if evidence_top_k is not None else len(results)

        attached_ev_count = 0
        for idx, ent in enumerate(results):
            if attached_ev_count >= eff_ev_cap:
                break
            trusted_srcs, quar_sessions = _trusted_evidence_sources(ent)
            if ev_mode == "excerpt":
                ev_list = transcripts.fetch_entry_evidence_ro(
                    root,
                    trusted_srcs,
                    query=q or ent["text"],
                    allow_transcript_lookup=False,
                    quarantined_sessions=quar_sessions,
                )
                if ev_list:
                    ent["evidence"] = ev_list
                    attached_ev_count += 1
            else:
                has_ext_taint = (
                    int(ent.get("ifc_taint_mask") or 0) & (TAINT_EXTERNAL_UNTRUSTED | TAINT_LEGACY_UNATTESTED)
                ) != 0
                allow_tx = ent["state"] == "confirmed" and ent["origin"] != "external_doc" and not has_ext_taint
                is_weak_auto_tail = False
                if include_evidence == "auto" and idx >= 2 and q:
                    ms = ent.get("match_signals") or {}
                    if (
                        ms.get("lexical_tier") == "none"
                        and (ms.get("vec_sim") or 0.0) < 0.48
                        and (ms.get("token_overlap") or 0.0) == 0.0
                    ):
                        is_weak_auto_tail = True
                        allow_tx = False
                ev_list = transcripts.fetch_entry_evidence_ro(
                    root,
                    trusted_srcs,
                    query=q or ent["text"],
                    allow_transcript_lookup=allow_tx,
                    quarantined_sessions=quar_sessions,
                )
                if is_weak_auto_tail:
                    if ev_list:
                        ent["evidence"] = ev_list
                        attached_ev_count += 1
                else:
                    ent["evidence"] = ev_list
                    attached_ev_count += 1
    return results


def collect_reconsolidation_cues_ro(
    root: Path | str,
    query: str,
    *,
    kinds: list[str] | tuple[str, ...] | None = None,
    origins: list[str] | tuple[str, ...] | None = None,
    project: str | None = None,
    now: str | None = None,
    event_after: str | None = None,
    event_before: str | None = None,
    limit: int = 5,
) -> tuple[list[dict], set[str]]:
    """Return bounded structural reconsolidation diagnostics and suppressed/stale session IDs."""
    db = db_path(root)
    if not db.is_file():
        return [], set()
    con = None
    try:
        con = _connect_ro(db)
        with _ro_snapshot(con):
            from lydite import invalidation

            has_ev_col = _has_column_ro(con, "entries", "event_time")
            eval_res = invalidation.evaluate_active_entries_ro(
                con,
                project=project,
                include_global_preferences=(project is None),
                now=now,
            )
            return _compute_reconsolidation_in_snapshot_ro(
                con,
                query,
                eval_res=eval_res,
                kinds=kinds,
                origins=origins,
                project=project,
                event_after=event_after,
                event_before=event_before,
                has_ev_col=has_ev_col,
                limit=limit,
            )
    except sqlite3.DatabaseError:
        return [], set()
    finally:
        if con is not None:
            con.close()


def assess_retrieval_confidence(
    query: str,
    entries: list[dict],
    *,
    vec_sim_threshold: float = _CONFIDENT_VEC_SIM,
) -> dict:
    """Assess whether structured retrieval hits are high-confidence or warrant trusted transcript fallback."""
    q = (query or "").replace("\x00", "").strip()
    if not q:
        return {
            "confident": True,
            "should_fallback": False,
            "strict_hits": len(entries),
            "max_vec_sim": None,
            "max_token_overlap": 1.0,
            "reason": "empty_query",
        }
    if not entries:
        return {
            "confident": False,
            "should_fallback": True,
            "strict_hits": 0,
            "max_vec_sim": None,
            "max_token_overlap": 0.0,
            "reason": "no_structured_hits",
        }

    q_non_stop = _prepare_search_tokens(q)["non_stop"]
    sigs: list[dict] = []
    for ent in entries:
        ms = ent.get("match_signals")
        if isinstance(ms, dict):
            sigs.append(ms)
        else:
            hay = " ".join(
                [
                    ent.get("name") or "",
                    ent.get("text") or "",
                    ent.get("why") or "",
                    " ".join(ent.get("tags") or []),
                ]
            ).casefold()
            tok_hits = sum(1 for tok in q_non_stop if tok in hay)
            tok_overlap = round(tok_hits / len(q_non_stop), 4) if q_non_stop else 0.0
            sigs.append({"lexical_tier": "none", "vec_sim": None, "token_overlap": tok_overlap})

    strict_hits = sum(1 for ms in sigs if ms.get("lexical_tier") == "strict")
    vec_sims = [float(ms["vec_sim"]) for ms in sigs if ms.get("vec_sim") is not None]
    max_vec_sim = round(max(vec_sims), 4) if vec_sims else None
    max_tok = round(max((float(ms.get("token_overlap") or 0.0) for ms in sigs), default=0.0), 4)

    if strict_hits > 0:
        return {
            "confident": True,
            "should_fallback": False,
            "strict_hits": strict_hits,
            "max_vec_sim": max_vec_sim,
            "max_token_overlap": max_tok,
            "reason": "strict_lexical_hit",
        }
    if max_vec_sim is not None and max_vec_sim >= vec_sim_threshold:
        return {
            "confident": True,
            "should_fallback": False,
            "strict_hits": 0,
            "max_vec_sim": max_vec_sim,
            "max_token_overlap": max_tok,
            "reason": "strong_vector_hit",
        }
    if max_tok >= 0.5:
        return {
            "confident": True,
            "should_fallback": False,
            "strict_hits": 0,
            "max_vec_sim": max_vec_sim,
            "max_token_overlap": max_tok,
            "reason": "content_token_overlap",
        }
    if max_vec_sim is not None and max_vec_sim >= 0.48 and max_tok >= 0.25:
        return {
            "confident": True,
            "should_fallback": False,
            "strict_hits": 0,
            "max_vec_sim": max_vec_sim,
            "max_token_overlap": max_tok,
            "reason": "combined_vector_and_lexical",
        }
    corroborated_hits = sum(
        1
        for ms in sigs
        if ms.get("lexical_tier") != "none"
        or ((ms.get("vec_sim") or 0.0) >= 0.46 and (ms.get("token_overlap") or 0.0) > 0.0)
        or (ms.get("vec_sim") or 0.0) >= 0.50
    )
    if corroborated_hits >= 3:
        return {
            "confident": True,
            "should_fallback": False,
            "strict_hits": 0,
            "max_vec_sim": max_vec_sim,
            "max_token_overlap": max_tok,
            "reason": "multi_entry_corroboration",
        }
    return {
        "confident": False,
        "should_fallback": True,
        "strict_hits": 0,
        "max_vec_sim": max_vec_sim,
        "max_token_overlap": max_tok,
        "reason": "weak_vector_and_lexical" if max_vec_sim is not None else "weak_lexical_only",
    }


def build_temporal_summary(
    entries: list[dict],
    *,
    reference_ts: str | None = None,
) -> dict:
    """Compute deterministic chronological spans and exact day deltas for temporal queries."""
    ref_date: date | None = None
    if isinstance(reference_ts, str) and reference_ts.strip():
        try:
            ref_date = date.fromisoformat(ES.normalize_utc(reference_ts)[:10])
        except (ES.EntryValidationError, ValueError):
            ref_date = None

    relevant = [
        ent
        for ent in entries
        if not isinstance(ent.get("match_signals"), dict)
        or ent["match_signals"].get("lexical_tier") != "none"
        or (ent["match_signals"].get("vec_sim") or 0.0) >= 0.48
        or (ent["match_signals"].get("token_overlap") or 0.0) > 0.0
    ]
    source_entries = relevant if len(relevant) >= 2 else entries

    dated: list[tuple[str, date, str, dict]] = []
    for ent in source_entries:
        ev_iso = (ent.get("event_time") or "").strip()
        if ev_iso:
            d_str = ev_iso[:10]
            src = "event_time"
        else:
            d_str = (ent.get("effective_event_time") or ent.get("valid_from") or "")[:10]
            src = "valid_from"
        if len(d_str) != 10:
            continue
        try:
            d_obj = date.fromisoformat(d_str)
        except ValueError:
            continue
        dated.append((d_str, d_obj, src, ent))

    dated.sort(key=lambda item: (item[0], item[3].get("id") or ""))
    timeline: list[dict] = []
    prev_d: date | None = None
    for d_str, d_obj, src, ent in dated[:20]:
        gap = (d_obj - prev_d).days if prev_d is not None else None
        before_ref = (ref_date - d_obj).days if ref_date is not None else None
        timeline.append(
            {
                "id": ent.get("id") or "",
                "date": d_str,
                "source": src,
                "days_from_previous": gap,
                "days_before_ref": before_ref,
                "text": (ent.get("text") or "")[:120],
            }
        )
        prev_d = d_obj

    top_dated = dated[:5]
    pairwise_days = [
        {
            "from_id": top_dated[i][3].get("id") or "",
            "to_id": top_dated[j][3].get("id") or "",
            "from_date": top_dated[i][0],
            "to_date": top_dated[j][0],
            "days": (top_dated[j][1] - top_dated[i][1]).days,
        }
        for i in range(len(top_dated))
        for j in range(i + 1, len(top_dated))
    ]

    return {
        "reference_date": ref_date.isoformat() if ref_date is not None else "",
        "dated_count": len(dated),
        "earliest_date": dated[0][0] if dated else "",
        "latest_date": dated[-1][0] if dated else "",
        "total_span_days": (dated[-1][1] - dated[0][1]).days if len(dated) >= 2 else 0,
        "timeline": timeline,
        "pairwise_days": pairwise_days,
    }


def summarize_inventory_ro(
    root: Path | str,
    *,
    project: str | None = None,
    kinds: list[str] | tuple[str, ...] | None = None,
    tag: str | None = None,
    now: str | None = None,
    max_items: int = 40,
) -> dict:
    """Read-only trust-gated inventory of active non-drifted `confirmed` entries for cross-session aggregation."""
    eff_kinds = _validate_filter_seq(kinds, ES.KINDS, "kinds")
    norm_tag = ES.normalize_tag(tag) if isinstance(tag, str) and tag.strip() else None
    eff_cap = max(1, min(int(max_items), 100))
    db = db_path(root)
    if not db.is_file():
        return {
            "total_confirmed": 0,
            "by_kind": {},
            "top_tags": {},
            "items": [],
        }

    con = None
    try:
        con = _connect_ro(db)
        with _ro_snapshot(con):
            from lydite import invalidation

            eval_res = invalidation.evaluate_active_entries_ro(
                con,
                project=project,
                include_global_preferences=(project is None),
                now=now,
            )
            valid_ids = eval_res["valid_ids"]
            has_tags = _has_table_ro(con, "entry_tags")
            tag_map: dict[str, list[str]] = {}
            if has_tags and valid_ids:
                ids_list = sorted(valid_ids)
                for off in range(0, len(ids_list), 450):
                    batch = ids_list[off : off + 450]
                    ph = ", ".join("?" for _ in batch)
                    for tr in con.execute(
                        f"SELECT entry_id, tag FROM entry_tags WHERE entry_id IN ({ph}) ORDER BY tag ASC",
                        batch,
                    ).fetchall():
                        tag_map.setdefault(tr["entry_id"], []).append(tr["tag"])

            by_kind: dict[str, int] = {}
            tag_counts: dict[str, int] = {}
            items: list[dict] = []
            for ent in eval_res["entries"]:
                eid = ent["id"]
                if eid not in valid_ids:
                    continue
                if eff_kinds and ent["kind"] not in eff_kinds:
                    continue
                ent_tags = tag_map.get(eid, [])
                if norm_tag is not None and norm_tag not in ent_tags:
                    continue
                by_kind[ent["kind"]] = by_kind.get(ent["kind"], 0) + 1
                for tg in ent_tags:
                    tag_counts[tg] = tag_counts.get(tg, 0) + 1
                ev_time = (ent.get("event_time") or "") or ent["valid_from"]
                items.append(
                    {
                        "id": eid,
                        "kind": ent["kind"],
                        "name": ent["name"],
                        "effective_event_time": ev_time,
                        "tags": ent_tags,
                        "text": ent["text"],
                    }
                )
            items.sort(key=lambda x: (x["effective_event_time"], x["id"]))
            top_tags = dict(
                sorted(tag_counts.items(), key=lambda kv: (-kv[1], kv[0]))[:12]
            )
            return {
                "total_confirmed": len(items),
                "by_kind": dict(sorted(by_kind.items())),
                "top_tags": top_tags,
                "items": items[:eff_cap],
            }
    except sqlite3.DatabaseError:
        return {
            "total_confirmed": 0,
            "by_kind": {},
            "top_tags": {},
            "items": [],
        }
    finally:
        if con is not None:
            con.close()


def recall_procedures(
    root: Path | str,
    query: str = "",
    *,
    project: str | None = None,
    limit: int = 5,
    now: str | None = None,
    use_vectors: bool | None = None,
    embed_fn=None,
    embed_model: str | None = None,
) -> list[dict]:
    """Read-only recall of valid confirmed procedures ranked by relevance * utility."""
    eff_limit = max(1, min(int(limit), 50))
    db = db_path(root)
    if not db.is_file():
        return []
    q = (query or "").replace("\x00", "").strip()
    tokinfo = _prepare_search_tokens(q) if q else None

    con = None
    try:
        con = _connect_ro(db)
        with _ro_snapshot(con):
            from lydite import invalidation

            eval_res = invalidation.evaluate_active_entries_ro(
                con,
                project=project,
                include_global_preferences=False,
                now=now,
            )
            valid_ids = eval_res["valid_ids"]
            procs = [
                e for e in eval_res["entries"]
                if e["id"] in valid_ids and e["kind"] == "procedure"
            ]
            if not procs:
                return []

            lex_scores: dict[str, float] = {}
            if not q or tokinfo is None or not tokinfo["dedup"]:
                for p in procs:
                    lex_scores[p["id"]] = 1.0
            elif not tokinfo["ge3_all"]:
                toks = tokinfo["dedup"]
                for p in procs:
                    sc = _proc_substring_score(p, toks, base=1.0)
                    if sc is not None:
                        lex_scores[p["id"]] = sc
            else:
                bm25_expr = _fts_bm25_expr(con)
                proc_ids = {p["id"] for p in procs}
                dedup_toks = tokinfo["dedup"]
                non_stop = tokinfo["non_stop"]
                ge3_all = tokinfo["ge3_all"]
                ge3_content = tokinfo["ge3_content"]
                short_non_stop = tokinfo["short_non_stop"]

                def _apply_fts_hits(fts_match: str, *, base: float) -> None:
                    bm_rows = con.execute(
                        f"SELECT entry_id, {bm25_expr} AS bm "
                        "FROM entries_fts WHERE entries_fts MATCH ?",
                        (fts_match,),
                    ).fetchall()
                    for br in bm_rows:
                        eid = br["entry_id"]
                        if eid in proc_ids and eid not in lex_scores:
                            bm = float(br["bm"]) if br["bm"] is not None else 0.0
                            lex_scores[eid] = base + max(0.0, -bm)

                if short_non_stop:
                    for p in procs:
                        sc = _proc_substring_score(p, non_stop, base=2.0)
                        if sc is not None:
                            lex_scores[p["id"]] = sc
                    if len(lex_scores) < eff_limit and ge3_content:
                        _apply_fts_hits(_fts_and_literal(ge3_content), base=1.5)
                else:
                    if len(ge3_all) == len(dedup_toks):
                        _apply_fts_hits(_fts_and_literal(ge3_all), base=2.0)
                    if len(lex_scores) < eff_limit and (len(ge3_all) != len(dedup_toks) or ge3_content != ge3_all):
                        _apply_fts_hits(_fts_and_literal(ge3_content), base=2.0)

                if len(lex_scores) < eff_limit and _should_run_or_fallback(q, tokinfo):
                    _apply_fts_hits(_fts_or_literal(ge3_content), base=1.0)

            if q and use_vectors is not False:
                from lydite import vector_plugin

                want_vec = (
                    use_vectors is True
                    or embed_fn is not None
                    or vector_plugin.is_configured(root)
                )
                if want_vec:
                    vec_fb: dict = {}
                    vec_hits = vector_plugin.vector_rank_candidates_ro(
                        con,
                        [p["id"] for p in procs],
                        q,
                        root=root,
                        embed_fn=embed_fn,
                        model=embed_model,
                        fallback_info=vec_fb,
                    )
                    if vec_fb.get("fallback"):
                        sys.stderr.write(
                            f"[lydite] vector search error ({vec_fb.get('error', 'unknown')}); "
                            "fell back to FTS5\n"
                        )
                    for r_vec, (eid, sim) in enumerate(vec_hits, start=1):
                        vec_score = 60.0 * (1.0 / (60.0 + r_vec)) * max(0.0, sim)
                        if eid in lex_scores:
                            lex_scores[eid] += vec_score
                        else:
                            lex_scores[eid] = vec_score

            matched = [p for p in procs if p["id"] in lex_scores]
            if not matched:
                return []

            scored: list[tuple[dict, float, float, float]] = []
            for p in matched:
                used = int(p.get("used_count") or 0)
                helped = int(p.get("helped_count") or 0)
                lex = lex_scores[p["id"]]
                util = (helped + 1.0) / (used + 2.0)
                total_score = lex * util
                scored.append((p, total_score, lex, util))

            # Deterministic sort: score desc, helped_count desc, recorded_at desc, id asc.
            scored.sort(key=lambda item: item[0]["id"])
            scored.sort(key=lambda item: item[0]["recorded_at"], reverse=True)
            scored.sort(key=lambda item: (item[1], int(item[0].get("helped_count") or 0)), reverse=True)

            out: list[dict] = []
            for raw_ent, total_score, lex, util in scored[:eff_limit]:
                row = con.execute("SELECT * FROM entries WHERE id = ?", (raw_ent["id"],)).fetchone()
                if row is None:
                    continue
                full = _row_to_entry(con, row)
                full["lexical_score"] = round(lex, 6)
                full["utility"] = round(util, 6)
                full["score"] = round(total_score, 6)
                out.append(full)
            return out
    except sqlite3.DatabaseError:
        return []
    finally:
        if con is not None:
            con.close()


def store_status(root: Path | str | None = None) -> dict:
    """Read-only summary of entry counts, tombstones, projects, queue, and DB size."""
    data_root = Path(root or default_data_root())
    db = db_path(data_root)
    qfile = queue.queue_file(data_root)
    queued = 0
    if qfile.is_file():
        queued = sum(1 for ln in qfile.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip())

    counts = {s: 0 for s in ES.STATES}
    projects = 0
    tombstones = 0
    cached_vectors = 0
    from lydite import transcripts, vector_plugin

    emb_cfg = vector_plugin.get_config(root=data_root)
    if db.is_file():
        con = None
        try:
            con = _connect_ro(db)
            with _ro_snapshot(con):
                for row in con.execute("SELECT state, COUNT(*) AS n FROM entries GROUP BY state").fetchall():
                    counts[row["state"]] = row["n"]
                projects = con.execute("SELECT COUNT(*) FROM projects").fetchone()[0]
                tombstones = con.execute("SELECT COUNT(*) FROM tombstones").fetchone()[0]
                if vector_plugin.has_embeddings_table(con):
                    if emb_cfg["model"]:
                        cached_vectors = con.execute(
                            "SELECT COUNT(*) FROM entry_embeddings WHERE model = ?",
                            (emb_cfg["model"],),
                        ).fetchone()[0]
                    else:
                        cached_vectors = con.execute("SELECT COUNT(*) FROM entry_embeddings").fetchone()[0]
        except sqlite3.DatabaseError:
            pass
        finally:
            if con is not None:
                con.close()

    tx_stats = transcripts.transcripts_stats_ro(data_root)
    return {
        "data_root": str(data_root),
        "db_exists": db.is_file(),
        "db_bytes": db.stat().st_size if db.is_file() else 0,
        "projects": projects,
        "tombstones": tombstones,
        "queued_events": queued,
        "captured_sessions": tx_stats["captured_sessions"],
        "last_captured_at": tx_stats["last_captured_at"],
        "counts": counts,
        "embeddings": {
            "enabled": emb_cfg["enabled"],
            "source": emb_cfg["source"],
            "url": emb_cfg["url"],
            "model": emb_cfg["model"],
            "auto_sync": emb_cfg["auto_sync"],
            "cached_vectors": cached_vectors,
        },
    }


_EXPORT_FORMAT = "lydite-export/1.1"
_SUPPORTED_EXPORT_FORMATS = ("lydite-export/1.0", "lydite-export/1.1")
_VALID_OUTCOMES = frozenset({"used", "helped", "failed"})
_VALID_TOMBSTONE_FINAL_STATES = frozenset({"rejected", "superseded", "stale"})
_ANCHOR_HASH_RE = re.compile(r"^[0-9a-f]{40}$")
_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")


def _check_clean_imported_str(
    val: object,
    *,
    field: str,
    redact_check: bool = False,
    allow_newlines: bool = True,
    allow_tabs: bool = True,
) -> str:
    if not isinstance(val, str):
        raise ES.EntryValidationError(f"{field} must be a string")
    if "\x00" in val:
        raise ES.EntryValidationError(f"{field} contains NUL byte")
    for ch in val:
        if ch in ("\n", "\r"):
            if not allow_newlines:
                raise ES.EntryValidationError(f"{field} must be single-line")
            continue
        if ch == "\t":
            if not allow_tabs:
                raise ES.EntryValidationError(f"{field} must not contain tabs")
            continue
        if unicodedata.category(ch) in ("Cf", "Cc"):
            raise ES.EntryValidationError(f"{field} contains control characters")
    if redact_check and redact.redact(val) != val:
        raise ES.EntryValidationError(f"{field} contains unredacted secret material")
    return val


def _is_unc_or_traversal_path(raw_path: str) -> bool:
    s = raw_path.strip().replace("\\", "/")
    if s.startswith("//"):
        return True
    return ".." in PurePosixPath(s).parts


def _reject_duplicate_json_keys(pairs: list[tuple[str, object]]) -> dict:
    obj: dict = {}
    for k, v in pairs:
        if k in obj:
            raise ES.EntryValidationError(f"duplicate JSON key in payload_json: {k!r}")
        obj[k] = v
    return obj


def _validate_decoded_json_strings(obj: object, *, path: str) -> None:
    if isinstance(obj, str):
        _check_clean_imported_str(obj, field=path, redact_check=True)
    elif isinstance(obj, list):
        for idx, item in enumerate(obj):
            _validate_decoded_json_strings(item, path=f"{path}[{idx}]")
    elif isinstance(obj, dict):
        for k, v in obj.items():
            _check_clean_imported_str(k, field=f"{path}.<key>", redact_check=True, allow_newlines=False, allow_tabs=False)
            _validate_decoded_json_strings(v, path=f"{path}.{k}")


def _episode_sources(rows):
    """Index original fold sources. A reused entry need not gain another source."""
    index = {}
    for project, agent, session, ref, eid in rows:
        if ref.startswith("episode://"):
            index.setdefault((project, agent, session, ref), set()).add(eid)
    return index


def _episode_sources_ro(con: sqlite3.Connection, project: str | None, task: str | None = None) -> dict:
    scope = "SELECT 'episode://' || episode_id FROM fold_checkpoints WHERE status='ACTIVE'"
    params = []
    if project is not None:
        scope += " AND project=?"
        params.append(project)
    if task is not None:
        scope += " AND task_id=?"
        params.append(task)
    return _episode_sources(con.execute(
        "SELECT e.project, s.agent, s.session, s.ref, s.entry_id FROM entry_sources s "
        "JOIN entries e ON e.id=s.entry_id WHERE s.ref IN (" + scope + ")", params,
    ))


def _checkpoint_source_ids(index: dict, cp) -> set[str]:
    return index.get((cp["project"], cp["agent"], cp["session_id"], "episode://" + cp["episode_id"]), set())


def _read_fold_episodes(data_root: Path, ids: list[str] | None = None) -> list[dict]:
    from lydite import transcripts as TX

    tdb = TX.transcripts_db_path(data_root)
    if not tdb.is_file():
        return []
    con = _connect_ro(tdb)
    try:
        with _ro_snapshot(con):
            if not _has_table_ro(con, "episodes"):
                return []
            has_snap = _has_column_ro(con, "episodes", "anchor_snapshot_json")
            snap = "anchor_snapshot_json" if has_snap else "'{}' AS anchor_snapshot_json"
            sql = ("SELECT episode_id, project, task_id, agent, session_id, boundary_kind, "
                   f"summary, raw_body, content_sha256, created_at, {snap} FROM episodes")
            if ids is None:
                return [dict(r) for r in con.execute(sql + " ORDER BY episode_id")]
            rows = []
            for off in range(0, len(ids), 450):
                batch = ids[off : off + 450]
                marks = ",".join("?" for _ in batch)
                rows.extend(dict(r) for r in con.execute(f"{sql} WHERE episode_id IN ({marks})", batch))
            return rows
    finally:
        con.close()


def export_store(root: Path | str, out_path: Path | str | None = None) -> dict:
    """Serialize portable records as deterministic JSONL. Local task approvals stay in this store."""
    data_root = Path(root or default_data_root())
    db = db_path(data_root)
    if not db.is_file():
        raise StoreError(f"entries.db is not initialized under {data_root}")

    con = _connect_ro(db)
    try:
        with _ro_snapshot(con):
            meta_row = con.execute("SELECT v FROM meta WHERE k = 'schema_version'").fetchone()
            schema_version = meta_row["v"] if meta_row is not None else ES.SCHEMA_VERSION
            records: list[dict] = [
                {
                    "type": "meta",
                    "format": _EXPORT_FORMAT,
                    "schema_version": schema_version,
                }
            ]

            for r in con.execute(
                "SELECT project_id, title, repo_roots_json, created_at, updated_at "
                "FROM projects ORDER BY project_id ASC"
            ).fetchall():
                records.append({"type": "project", **dict(r)})

            if _has_column_ro(con, "tombstones", "taint_mask"):
                tomb_rows = con.execute(
                    "SELECT id, kind, origin, final_state, archived_at, taint_mask "
                    "FROM tombstones ORDER BY id ASC"
                ).fetchall()
            else:
                tomb_rows = con.execute(
                    "SELECT id, kind, origin, final_state, archived_at, 0 AS taint_mask "
                    "FROM tombstones ORDER BY id ASC"
                ).fetchall()
            for r in tomb_rows:
                td = dict(r)
                td["taint_mask"] = int(td.get("taint_mask") or 0) | taint_for_origin(td["origin"])
                records.append({"type": "tombstone", **td})

            if _has_table_ro(con, "session_quarantine"):
                for r in con.execute("SELECT agent, session FROM session_quarantine ORDER BY agent, session"):
                    records.append({"type": "session_quarantine", **dict(r)})

            has_ev_col = _has_column_ro(con, "entries", "event_time")
            has_arev_col = _has_column_ro(con, "entries", "active_grounding_rev")
            has_itm_col = _has_column_ro(con, "entries", "intrinsic_taint_mask")
            ev_sel = "event_time, " if has_ev_col else "'' AS event_time, "
            if has_arev_col:
                arev_sel = ", active_grounding_rev"
            elif _has_column_ro(con, "entry_anchors", "grounding_rev"):
                arev_sel = (
                    ", COALESCE((SELECT MAX(ea.grounding_rev) FROM entry_anchors ea WHERE ea.entry_id = entries.id), 0) "
                    "AS active_grounding_rev"
                )
            else:
                arev_sel = (
                    ", CASE WHEN EXISTS(SELECT 1 FROM entry_anchors ea WHERE ea.entry_id = entries.id) "
                    "THEN 1 ELSE 0 END AS active_grounding_rev"
                )
            itm_sel = ", intrinsic_taint_mask" if has_itm_col else ", 0 AS intrinsic_taint_mask"
            for r in con.execute(
                "SELECT id, kind, name, text, why, project, state, origin, valid_from, valid_until, "
                f"recorded_at, {ev_sel}superseded_at, reviewed_at, reviewed_by, stale_reason, payload_json, "
                f"used_count, helped_count, failed_count, last_used_at{arev_sel}{itm_sel} "
                "FROM entries ORDER BY id ASC"
            ).fetchall():
                ed = dict(r)
                ed["intrinsic_taint_mask"] = int(
                    _intrinsic_node_ifc_ro(con, ed["id"])["intrinsic_taint_mask"]
                )
                records.append({"type": "entry", **ed})

            if _has_column_ro(con, "entry_sources", "taint_mask"):
                src_rows = con.execute(
                    "SELECT entry_id, agent, session, ref, origin, proposed_at, content_sha256, excerpt, taint_mask "
                    "FROM entry_sources "
                    "ORDER BY entry_id ASC, proposed_at ASC, agent ASC, session ASC, ref ASC, origin ASC, content_sha256 ASC"
                ).fetchall()
            else:
                src_rows = con.execute(
                    "SELECT entry_id, agent, session, ref, origin, proposed_at, content_sha256, excerpt, 0 AS taint_mask "
                    "FROM entry_sources "
                    "ORDER BY entry_id ASC, proposed_at ASC, agent ASC, session ASC, ref ASC, origin ASC, content_sha256 ASC"
                ).fetchall()
            for r in src_rows:
                sd = dict(r)
                sd["taint_mask"] = int(sd.get("taint_mask") or 0) | taint_for_origin(sd["origin"])
                records.append({"type": "entry_source", **sd})

            for r in con.execute(
                "SELECT from_id, to_id, rel_type, created_at "
                "FROM entry_links ORDER BY from_id ASC, to_id ASC, rel_type ASC"
            ).fetchall():
                records.append({"type": "entry_link", **dict(r)})

            has_anc_tm = _has_column_ro(con, "entry_anchors", "taint_mask")
            anc_tm_sel = ", taint_mask" if has_anc_tm else ", 0 AS taint_mask"
            if _has_column_ro(con, "entry_anchors", "grounding_rev"):
                anc_rows = con.execute(
                    "SELECT entry_id, grounding_rev, repo_root, rel_path, anchor_kind, selector_json, "
                    "anchor_hash, commit_sha, verified_at, analyzer_id, analyzer_version, "
                    f"file_sha256, sig_hash, body_hash, signature_json, evidence_ref{anc_tm_sel} "
                    "FROM entry_anchors "
                    "ORDER BY entry_id ASC, grounding_rev ASC, repo_root ASC, rel_path ASC, "
                    "anchor_kind ASC, selector_json ASC"
                ).fetchall()
            else:
                anc_rows = con.execute(
                    "SELECT entry_id, 1 AS grounding_rev, repo_root, rel_path, anchor_kind, '[]' AS selector_json, "
                    "anchor_hash, commit_sha, verified_at, '' AS analyzer_id, '' AS analyzer_version, "
                    "'' AS file_sha256, '' AS sig_hash, '' AS body_hash, '' AS signature_json, "
                    "'' AS evidence_ref, 0 AS taint_mask "
                    "FROM entry_anchors ORDER BY entry_id ASC, repo_root ASC, rel_path ASC"
                ).fetchall()
            legacy_anc_ifc_cache: dict[str, int] = {}
            for r in anc_rows:
                ad = dict(r)
                if has_anc_tm:
                    ad["taint_mask"] = int(ad.get("taint_mask") or 0)
                else:
                    aeid = ad["entry_id"]
                    if aeid not in legacy_anc_ifc_cache:
                        legacy_anc_ifc_cache[aeid] = int(evaluate_entry_ifc_ro(con, aeid)["effective_taint_mask"])
                    ad["taint_mask"] = legacy_anc_ifc_cache[aeid]
                records.append({"type": "entry_anchor", **ad})

            for r in con.execute(
                "SELECT entry_id, session, outcome, recorded_at "
                "FROM outcome_events ORDER BY entry_id ASC, session ASC"
            ).fetchall():
                records.append({"type": "outcome_event", **dict(r)})

            if _has_table_ro(con, "entry_tags"):
                for r in con.execute(
                    "SELECT entry_id, tag FROM entry_tags ORDER BY entry_id ASC, tag ASC"
                ).fetchall():
                    records.append({"type": "entry_tag", **dict(r)})

            if _has_table_ro(con, "fold_checkpoints"):
                for r in con.execute(
                    "SELECT fold_key, project, task_id, boundary_kind, payload_sha256, episode_id, "
                    "agent, session_id, summary, active_frontier_json, proposed_entry_ids_json, "
                    "dead_end_ids_json, status, created_at, resolved_at "
                    "FROM fold_checkpoints ORDER BY fold_key ASC"
                ).fetchall():
                    records.append({"type": "fold_checkpoint", **dict(r)})

            if _has_table_ro(con, "dead_ends"):
                for r in con.execute(
                    "SELECT dead_end_id, project, task_id, hypothesis_key, hypothesis, failure_evidence, "
                    "episode_id, agent, session_id, origin, status, anchors_json, created_at, updated_at "
                    "FROM dead_ends ORDER BY dead_end_id ASC"
                ).fetchall():
                    records.append({"type": "dead_end", **dict(r)})

            if _has_table_ro(con, "skill_receipts"):
                mac_sel = _receipt_attestation_columns(con)
                for r in con.execute(
                    "SELECT receipt_id, entry_id, project, candidate_sha256, task_id, episode_root, "
                    "grounding_rev, workspace_tree_hash, verify_cmd_json, exit_code, taint_mask, "
                    f"verifier_kind, recorded_at{mac_sel} "
                    "FROM skill_receipts ORDER BY receipt_id ASC"
                ).fetchall():
                    records.append({"type": "skill_receipt", **dict(r)})
    finally:
        con.close()

    episodes = _read_fold_episodes(data_root)
    episode_ids = {ep["episode_id"] for ep in episodes}
    if any(r["type"] == "fold_checkpoint" and r["episode_id"] not in episode_ids for r in records):
        raise StoreError("Cannot export a fold_checkpoint without its immutable fold_episode")
    records.extend({"type": "fold_episode", **ep} for ep in episodes)

    lines = [
        json.dumps(rec, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        for rec in records
    ]
    content = "\n".join(lines) + "\n"

    written_path: str | None = None
    if out_path is not None:
        dest = Path(out_path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                newline="\n",
                dir=str(dest.parent),
                prefix=".lyd-export-",
                suffix=".tmp",
                delete=False,
            ) as fh:
                tmp_path = Path(fh.name)
                fh.write(content)
            os.replace(str(tmp_path), str(dest))
            tmp_path = None
        finally:
            if tmp_path is not None and tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError:
                    pass
        written_path = str(dest)

    return {
        "format": _EXPORT_FORMAT,
        "records": len(records),
        "out_path": written_path,
        "content": content,
    }


def _parse_export_lines(text: str) -> dict[str, list[dict]]:
    parsed: dict[str, list[dict]] = {
        "project": [],
        "tombstone": [],
        "session_quarantine": [],
        "entry": [],
        "entry_source": [],
        "entry_link": [],
        "entry_anchor": [],
        "outcome_event": [],
        "entry_tag": [],
        "fold_checkpoint": [],
        "dead_end": [],
        "fold_episode": [],
        "skill_receipt": [],
    }
    saw_meta = False
    seen_projects: set[str] = set()
    seen_tombstones: set[str] = set()
    seen_entries: set[str] = set()
    seen_fold_keys: set[str] = set()
    seen_dead_ends: set[str] = set()
    seen_dead_end_slots: set[tuple[str, str, str]] = set()
    seen_episodes: set[str] = set()
    seen_receipts: set[str] = set()
    seen_receipt_slots: set[tuple[str, str, str, str]] = set()

    for line_no, raw_line in enumerate(text.replace("\r\n", "\n").split("\n"), start=1):
        line = raw_line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError as exc:
            raise ES.EntryValidationError(f"invalid JSONL on line {line_no}: {exc}") from exc
        if not isinstance(rec, dict):
            raise ES.EntryValidationError(f"line {line_no} must be a JSON object")
        rtype = rec.get("type")
        if rtype == "meta":
            if saw_meta or line_no != 1:
                raise ES.EntryValidationError("meta header must appear once as the first record")
            if (
                rec.get("format") not in _SUPPORTED_EXPORT_FORMATS
                or rec.get("schema_version") not in ES.SUPPORTED_SCHEMA_VERSIONS
            ):
                raise ES.EntryValidationError(
                    f"unsupported export format/schema: {rec.get('format')!r} / {rec.get('schema_version')!r}"
                )
            saw_meta = True
            continue
        if not saw_meta:
            raise ES.EntryValidationError("export stream must begin with a meta header record")
        if rtype not in parsed:
            raise ES.EntryValidationError(f"unknown record type on line {line_no}: {rtype!r}")

        if rtype == "project":
            raw_pid = _check_clean_imported_str(
                rec.get("project_id"),
                field="project.project_id",
                allow_newlines=False,
                allow_tabs=False,
            )
            pid = raw_pid.strip()
            if not pid or len(pid) > 128 or pid != unicodedata.normalize("NFKC", pid):
                raise ES.EntryValidationError("invalid project.project_id")
            if pid in seen_projects:
                raise ES.EntryValidationError(f"duplicate project record: {pid!r}")
            seen_projects.add(pid)
            title = _check_clean_imported_str(
                rec.get("title", ""), field="project.title", allow_newlines=False
            )
            if len(title) > 200:
                raise ES.EntryValidationError("project.title exceeds 200 characters")
            roots_raw = rec.get("repo_roots_json")
            if not isinstance(roots_raw, str):
                raise ES.EntryValidationError("project.repo_roots_json must be a JSON string")
            try:
                roots_list = json.loads(roots_raw)
            except json.JSONDecodeError as exc:
                raise ES.EntryValidationError("invalid project.repo_roots_json") from exc
            if not isinstance(roots_list, list) or not all(
                isinstance(x, str) and bool(x.strip()) for x in roots_list
            ):
                raise ES.EntryValidationError("project.repo_roots_json must decode to non-empty strings")
            for idx, rpath in enumerate(roots_list):
                clean_r = _check_clean_imported_str(
                    rpath,
                    field=f"project.repo_roots_json[{idx}]",
                    allow_newlines=False,
                    allow_tabs=False,
                )
                if _is_unc_or_traversal_path(clean_r):
                    raise ES.EntryValidationError(f"invalid repo_root in project {pid!r}: {clean_r!r}")
            parsed["project"].append(
                {
                    "project_id": pid,
                    "title": title,
                    "repo_roots_json": roots_raw,
                    "created_at": ES.normalize_utc(rec.get("created_at", "")),
                    "updated_at": ES.normalize_utc(rec.get("updated_at", "")),
                }
            )
        elif rtype == "session_quarantine":
            agent = _clean_source_agent(rec.get("agent"), "")
            session = _clean_source_session(rec.get("session"))
            if not agent or not session:
                raise ES.EntryValidationError("quarantined sessions require agent and session")
            parsed[rtype].append({"agent": agent, "session": session})
        elif rtype == "tombstone":
            tid = rec.get("id")
            if not isinstance(tid, str) or not ES._ENTRY_ID_RE.match(tid):
                raise ES.EntryValidationError(f"invalid tombstone id: {tid!r}")
            if tid in seen_tombstones:
                raise ES.EntryValidationError(f"duplicate tombstone record: {tid!r}")
            seen_tombstones.add(tid)
            kind = rec.get("kind")
            origin = rec.get("origin")
            final_state = rec.get("final_state")
            if kind not in ES.KINDS:
                raise ES.EntryValidationError(f"invalid tombstone kind: {kind!r}")
            if origin not in ES.ORIGINS:
                raise ES.EntryValidationError(f"invalid tombstone origin: {origin!r}")
            if final_state not in _VALID_TOMBSTONE_FINAL_STATES:
                raise ES.EntryValidationError(f"invalid tombstone final_state: {final_state!r}")
            base_tomb_tm = taint_for_origin(origin)
            raw_tomb_tm = rec.get("taint_mask")
            if raw_tomb_tm is None:
                tomb_tm = base_tomb_tm
            else:
                if (
                    isinstance(raw_tomb_tm, bool)
                    or not isinstance(raw_tomb_tm, int)
                    or raw_tomb_tm < 0
                    or raw_tomb_tm > ALL_TAINT_BITS
                ):
                    raise ES.EntryValidationError(f"invalid tombstone.taint_mask: {raw_tomb_tm!r}")
                if (raw_tomb_tm & base_tomb_tm) != base_tomb_tm:
                    raise ES.EntryValidationError(
                        f"tombstone.taint_mask ({raw_tomb_tm}) downgrades origin {origin!r} taint ({base_tomb_tm})"
                    )
                tomb_tm = raw_tomb_tm
            parsed["tombstone"].append(
                {
                    "id": tid,
                    "kind": kind,
                    "origin": origin,
                    "final_state": final_state,
                    "archived_at": ES.normalize_utc(rec.get("archived_at", "")),
                    "taint_mask": tomb_tm,
                }
            )
        elif rtype == "entry":
            eid = rec.get("id")
            if not isinstance(eid, str) or not ES._ENTRY_ID_RE.match(eid):
                raise ES.EntryValidationError(f"invalid entry id: {eid!r}")
            if eid in seen_entries:
                raise ES.EntryValidationError(f"duplicate entry record: {eid!r}")
            seen_entries.add(eid)
            kind = rec.get("kind")
            state = rec.get("state")
            origin = rec.get("origin")
            stale_reason = rec.get("stale_reason", "")
            if kind not in ES.KINDS:
                raise ES.EntryValidationError(f"invalid entry kind: {kind!r}")
            if state not in ES.STATES or state == "archived":
                raise ES.EntryValidationError(f"invalid entry state: {state!r}")
            if origin not in ES.ORIGINS:
                raise ES.EntryValidationError(f"invalid entry origin: {origin!r}")
            if stale_reason not in ES.STALE_REASONS:
                raise ES.EntryValidationError(f"invalid entry stale_reason: {stale_reason!r}")

            project = _check_clean_imported_str(
                rec.get("project", ""),
                field="entry.project",
                allow_newlines=False,
                allow_tabs=False,
            ).strip()
            if len(project) > 128 or project != unicodedata.normalize("NFKC", project):
                raise ES.EntryValidationError(f"invalid entry.project: {project!r}")
            name = _check_clean_imported_str(
                rec.get("name", ""),
                field="entry.name",
                allow_newlines=False,
                allow_tabs=False,
            ).strip()
            if kind == "state":
                if not ES._STATE_NAME_RE.match(name):
                    raise ES.EntryValidationError(f"invalid state name: {name!r}")
            elif kind in ES.NAMED_OPTIONAL_KINDS:
                if name != "" and not ES._STATE_NAME_RE.match(name):
                    raise ES.EntryValidationError(f"invalid {kind} name: {name!r}")
            elif name != "":
                raise ES.EntryValidationError(f"{kind} entry must have empty name")

            text_val = _check_clean_imported_str(rec.get("text"), field="entry.text", redact_check=True)
            if not text_val.strip() or len(text_val) > 600:
                raise ES.EntryValidationError("entry.text must be 1..600 characters")
            why_val = _check_clean_imported_str(rec.get("why", ""), field="entry.why", redact_check=True)
            if len(why_val) > 600:
                raise ES.EntryValidationError("entry.why exceeds 600 characters")

            payload_raw = rec.get("payload_json")
            payload_obj = None
            canonical_payload = None
            if kind == "procedure":
                if not isinstance(payload_raw, str):
                    raise ES.EntryValidationError("procedure entry requires payload_json")
                if len(payload_raw) > 1500:
                    raise ES.EntryValidationError("procedure payload_json exceeds 1500 characters")
                _check_clean_imported_str(payload_raw, field="entry.payload_json", redact_check=True)
                try:
                    raw_obj = json.loads(payload_raw, object_pairs_hook=_reject_duplicate_json_keys)
                except json.JSONDecodeError as exc:
                    raise ES.EntryValidationError("invalid procedure payload_json") from exc
                _validate_decoded_json_strings(raw_obj, path="entry.payload_json")
                payload_obj, canonical_payload = ES._validate_procedure_payload(raw_obj, redact_fn=redact.redact)
                if payload_raw != canonical_payload:
                    raise ES.EntryValidationError("procedure payload_json is not canonical")
            elif payload_raw is not None:
                raise ES.EntryValidationError(f"{kind} entry must have null payload_json")

            computed = ES.compute_entry_id(kind, project, name, text_val, payload=payload_obj)
            if computed != eid:
                raise ES.EntryValidationError(f"entry id mismatch for {eid}: expected {computed}")

            valid_from = ES.normalize_utc(rec.get("valid_from", ""))
            valid_until = (
                ES.normalize_utc(rec["valid_until"]) if rec.get("valid_until") is not None else None
            )
            if valid_until is not None and valid_until < valid_from:
                raise ES.EntryValidationError("valid_until precedes valid_from")
            recorded_at = ES.normalize_utc(rec.get("recorded_at", ""))
            ev_raw = rec.get("event_time", "")
            if not isinstance(ev_raw, str):
                raise ES.EntryValidationError(f"invalid entry.event_time: {ev_raw!r}")
            event_time = ES.normalize_utc(ev_raw) if ev_raw.strip() else ""
            superseded_at = (
                ES.normalize_utc(rec["superseded_at"]) if rec.get("superseded_at") is not None else None
            )
            rev_raw = rec.get("reviewed_at", "")
            reviewed_at = ES.normalize_utc(rev_raw) if rev_raw else ""
            reviewed_by = _check_clean_imported_str(
                rec.get("reviewed_by", ""),
                field="entry.reviewed_by",
                allow_newlines=False,
                allow_tabs=False,
            )
            lu_raw = rec.get("last_used_at")
            last_used_at = ES.normalize_utc(lu_raw) if lu_raw is not None else None

            counters: dict[str, int] = {}
            for cname in ("used_count", "helped_count", "failed_count"):
                cval = rec.get(cname, 0)
                if isinstance(cval, bool) or not isinstance(cval, int) or cval < 0:
                    raise ES.EntryValidationError(f"invalid {cname}: {cval!r}")
                counters[cname] = cval
            if counters["helped_count"] + counters["failed_count"] > counters["used_count"]:
                raise ES.EntryValidationError("helped_count + failed_count exceeds used_count")
            if counters["used_count"] == 0 and last_used_at is not None:
                raise ES.EntryValidationError("last_used_at must be null when used_count is 0")

            if state == "draft":
                if reviewed_at or reviewed_by or stale_reason or superseded_at is not None or counters["used_count"] != 0:
                    raise ES.EntryValidationError(f"inconsistent draft metadata for {eid}")
            elif state == "confirmed":
                if not reviewed_at or not reviewed_by or stale_reason or superseded_at is not None:
                    raise ES.EntryValidationError(f"inconsistent confirmed metadata for {eid}")
            elif state == "stale":
                if not reviewed_at or not stale_reason or superseded_at is not None:
                    raise ES.EntryValidationError(f"inconsistent stale metadata for {eid}")
            elif state == "superseded":
                if not reviewed_at or superseded_at is None:
                    raise ES.EntryValidationError(f"inconsistent superseded metadata for {eid}")
            elif state == "rejected":
                if not reviewed_at or not reviewed_by or stale_reason or superseded_at is not None:
                    raise ES.EntryValidationError(f"inconsistent rejected metadata for {eid}")

            raw_active_rev = rec.get("active_grounding_rev")
            if raw_active_rev is not None:
                if (
                    isinstance(raw_active_rev, bool)
                    or not isinstance(raw_active_rev, int)
                    or raw_active_rev < 0
                    or raw_active_rev > _SQLITE_MAX_INT64
                ):
                    raise ES.EntryValidationError(f"invalid entry.active_grounding_rev: {raw_active_rev!r}")

            base_ent_tm = taint_for_origin(origin)
            raw_ent_itm = rec.get("intrinsic_taint_mask")
            if raw_ent_itm is None:
                ent_itm = base_ent_tm
                ent_itm_explicit = False
            else:
                if (
                    isinstance(raw_ent_itm, bool)
                    or not isinstance(raw_ent_itm, int)
                    or raw_ent_itm < 0
                    or raw_ent_itm > ALL_TAINT_BITS
                ):
                    raise ES.EntryValidationError(f"invalid entry.intrinsic_taint_mask: {raw_ent_itm!r}")
                if (raw_ent_itm & base_ent_tm) != base_ent_tm:
                    raise ES.EntryValidationError(
                        f"entry.intrinsic_taint_mask ({raw_ent_itm}) downgrades origin {origin!r} taint ({base_ent_tm})"
                    )
                ent_itm = raw_ent_itm
                ent_itm_explicit = True

            parsed["entry"].append(
                {
                    "id": eid,
                    "kind": kind,
                    "name": name,
                    "text": text_val,
                    "why": why_val,
                    "project": project,
                    "state": state,
                    "origin": origin,
                    "valid_from": valid_from,
                    "valid_until": valid_until,
                    "recorded_at": recorded_at,
                    "event_time": event_time,
                    "superseded_at": superseded_at,
                    "reviewed_at": reviewed_at,
                    "reviewed_by": reviewed_by,
                    "stale_reason": stale_reason,
                    "payload_json": canonical_payload,
                    "used_count": counters["used_count"],
                    "helped_count": counters["helped_count"],
                    "failed_count": counters["failed_count"],
                    "last_used_at": last_used_at,
                    "active_grounding_rev": raw_active_rev,
                    "intrinsic_taint_mask": ent_itm,
                    "_intrinsic_taint_explicit": ent_itm_explicit,
                }
            )
        elif rtype == "entry_source":
            eid = rec.get("entry_id")
            if not isinstance(eid, str) or not ES._ENTRY_ID_RE.match(eid):
                raise ES.EntryValidationError(f"invalid entry_source.entry_id: {eid!r}")
            origin = rec.get("origin")
            if origin not in ES.ORIGINS:
                raise ES.EntryValidationError(f"invalid entry_source.origin: {origin!r}")
            sha = rec.get("content_sha256")
            if not isinstance(sha, str) or len(sha) != 64 or not all(c in "0123456789abcdefABCDEF" for c in sha):
                raise ES.EntryValidationError("invalid entry_source.content_sha256")
            agent_val = _check_clean_imported_str(
                rec.get("agent", ""), field="entry_source.agent", allow_newlines=False, allow_tabs=False
            ).strip()
            if not agent_val or len(agent_val) > 64:
                raise ES.EntryValidationError("entry_source.agent must be 1..64 characters")
            session_val = _check_clean_imported_str(
                rec.get("session", ""), field="entry_source.session", allow_newlines=False, allow_tabs=False
            )
            if len(session_val) > 128:
                raise ES.EntryValidationError("entry_source.session exceeds 128 characters")
            ref_val = _check_clean_imported_str(
                rec.get("ref", ""), field="entry_source.ref", redact_check=True, allow_newlines=False
            )
            if len(ref_val) > 200:
                raise ES.EntryValidationError("entry_source.ref exceeds 200 characters")
            excerpt_val = _check_clean_imported_str(
                rec.get("excerpt", ""), field="entry_source.excerpt", redact_check=True
            )
            if len(excerpt_val) > ES.MAX_EXCERPT_LEN:
                raise ES.EntryValidationError(f"entry_source.excerpt exceeds {ES.MAX_EXCERPT_LEN} characters")
            base_src_tm = taint_for_origin(origin)
            raw_src_tm = rec.get("taint_mask")
            if raw_src_tm is None:
                src_tm = base_src_tm
            else:
                if (
                    isinstance(raw_src_tm, bool)
                    or not isinstance(raw_src_tm, int)
                    or raw_src_tm < 0
                    or raw_src_tm > ALL_TAINT_BITS
                ):
                    raise ES.EntryValidationError(f"invalid entry_source.taint_mask: {raw_src_tm!r}")
                if (raw_src_tm & base_src_tm) != base_src_tm:
                    raise ES.EntryValidationError(
                        f"entry_source.taint_mask ({raw_src_tm}) downgrades origin {origin!r} taint ({base_src_tm})"
                    )
                src_tm = raw_src_tm
            parsed["entry_source"].append(
                {
                    "entry_id": eid,
                    "agent": agent_val,
                    "session": session_val,
                    "ref": ref_val,
                    "origin": origin,
                    "proposed_at": ES.normalize_utc(rec.get("proposed_at", "")),
                    "content_sha256": sha,
                    "excerpt": excerpt_val,
                    "taint_mask": src_tm,
                }
            )
        elif rtype == "entry_link":
            from_id = rec.get("from_id")
            to_id = rec.get("to_id")
            rel_type = rec.get("rel_type")
            if not isinstance(from_id, str) or not ES._ENTRY_ID_RE.match(from_id):
                raise ES.EntryValidationError(f"invalid entry_link.from_id: {from_id!r}")
            if not isinstance(to_id, str) or not ES._ENTRY_ID_RE.match(to_id):
                raise ES.EntryValidationError(f"invalid entry_link.to_id: {to_id!r}")
            if from_id == to_id:
                raise ES.EntryValidationError("self-referential entry_link is forbidden")
            if rel_type not in ES.LINK_TYPES:
                raise ES.EntryValidationError(f"invalid entry_link.rel_type: {rel_type!r}")
            parsed["entry_link"].append(
                {
                    "from_id": from_id,
                    "to_id": to_id,
                    "rel_type": rel_type,
                    "created_at": ES.normalize_utc(rec.get("created_at", "")),
                }
            )
        elif rtype == "entry_anchor":
            from lydite import anchors as ANC

            eid = rec.get("entry_id")
            if not isinstance(eid, str) or not ES._ENTRY_ID_RE.match(eid):
                raise ES.EntryValidationError(f"invalid entry_anchor.entry_id: {eid!r}")
            raw_rev = rec.get("grounding_rev", 1)
            if (
                isinstance(raw_rev, bool)
                or not isinstance(raw_rev, int)
                or raw_rev < 1
                or raw_rev > _SQLITE_MAX_INT64
            ):
                raise ES.EntryValidationError(f"invalid entry_anchor.grounding_rev: {raw_rev!r}")
            kind = rec.get("anchor_kind")
            if kind not in ES.ANCHOR_KINDS:
                raise ES.EntryValidationError(f"invalid entry_anchor.anchor_kind: {kind!r}")
            rel_path = ES.validate_rel_path(rec.get("rel_path"))
            raw_sel_json = rec.get("selector_json", "[]")
            _check_clean_imported_str(
                raw_sel_json, field="entry_anchor.selector_json", allow_newlines=False, allow_tabs=False
            )
            try:
                decoded_sel = json.loads(raw_sel_json)
            except json.JSONDecodeError as exc:
                raise ES.EntryValidationError("invalid entry_anchor.selector_json") from exc
            if not isinstance(decoded_sel, list):
                raise ES.EntryValidationError("entry_anchor.selector_json must encode a JSON array")
            _, norm_sel_json = ANC.normalize_selector(decoded_sel, anchor_kind=kind)
            if raw_sel_json != norm_sel_json:
                raise ES.EntryValidationError(f"non-canonical entry_anchor.selector_json: {raw_sel_json!r}")
            repo_root = _check_clean_imported_str(
                rec.get("repo_root", ""),
                field="entry_anchor.repo_root",
                allow_newlines=False,
                allow_tabs=False,
            ).strip()
            if not repo_root or _is_unc_or_traversal_path(repo_root):
                raise ES.EntryValidationError(f"invalid entry_anchor.repo_root: {repo_root!r}")
            commit_sha = rec.get("commit_sha", "")
            if not isinstance(commit_sha, str) or (commit_sha and not ES._COMMIT_SHA_RE.match(commit_sha)):
                raise ES.EntryValidationError(f"invalid entry_anchor.commit_sha: {commit_sha!r}")
            commit_sha = commit_sha.lower() if commit_sha else ""
            anchor_hash = _check_clean_imported_str(
                rec.get("anchor_hash", ""),
                field="entry_anchor.anchor_hash",
                allow_newlines=False,
                allow_tabs=False,
            )
            analyzer_id = _check_clean_imported_str(
                rec.get("analyzer_id", ""),
                field="entry_anchor.analyzer_id",
                allow_newlines=False,
                allow_tabs=False,
            ).strip()
            analyzer_version = _check_clean_imported_str(
                rec.get("analyzer_version", ""),
                field="entry_anchor.analyzer_version",
                allow_newlines=False,
                allow_tabs=False,
            ).strip()
            file_sha256 = _check_clean_imported_str(
                rec.get("file_sha256", ""),
                field="entry_anchor.file_sha256",
                allow_newlines=False,
                allow_tabs=False,
            )
            sig_hash = _check_clean_imported_str(
                rec.get("sig_hash", ""),
                field="entry_anchor.sig_hash",
                allow_newlines=False,
                allow_tabs=False,
            )
            body_hash = _check_clean_imported_str(
                rec.get("body_hash", ""),
                field="entry_anchor.body_hash",
                allow_newlines=False,
                allow_tabs=False,
            )
            signature_json = _check_clean_imported_str(
                rec.get("signature_json", ""),
                field="entry_anchor.signature_json",
                redact_check=True,
                allow_newlines=False,
                allow_tabs=False,
            )
            evidence_ref = _check_clean_imported_str(
                rec.get("evidence_ref", ""),
                field="entry_anchor.evidence_ref",
                redact_check=True,
                allow_newlines=False,
                allow_tabs=False,
            )
            if len(evidence_ref) > 200:
                raise ES.EntryValidationError("entry_anchor.evidence_ref exceeds 200 characters")
            raw_anc_tm = rec.get("taint_mask")
            if raw_anc_tm is not None:
                if (
                    isinstance(raw_anc_tm, bool)
                    or not isinstance(raw_anc_tm, int)
                    or raw_anc_tm < 0
                    or raw_anc_tm > ALL_TAINT_BITS
                ):
                    raise ES.EntryValidationError(f"invalid entry_anchor.taint_mask: {raw_anc_tm!r}")
            if kind == "path_exists":
                if anchor_hash != "" or file_sha256 != "" or sig_hash != "" or body_hash != "":
                    raise ES.EntryValidationError("path_exists anchor hashes must be empty")
            elif kind == "file_blob":
                if not _ANCHOR_HASH_RE.match(anchor_hash):
                    raise ES.EntryValidationError(f"invalid file_blob anchor_hash: {anchor_hash!r}")
                if file_sha256 and not _SHA256_HEX_RE.match(file_sha256):
                    raise ES.EntryValidationError(f"invalid file_blob file_sha256: {file_sha256!r}")
            else:
                if not _ANCHOR_HASH_RE.match(anchor_hash):
                    raise ES.EntryValidationError(f"invalid structural anchor_hash: {anchor_hash!r}")
                if not analyzer_id or not analyzer_version:
                    raise ES.EntryValidationError("structural entry_anchor requires analyzer_id and analyzer_version")
                if not (_SHA256_HEX_RE.match(file_sha256) and _SHA256_HEX_RE.match(sig_hash) and _SHA256_HEX_RE.match(body_hash)):
                    raise ES.EntryValidationError("structural entry_anchor requires 64-hex file_sha256, sig_hash, body_hash")
                if signature_json:
                    if len(signature_json) > ANC.MAX_SIGNATURE_JSON_CHARS:
                        raise ES.EntryValidationError("entry_anchor.signature_json exceeds length limit")
                    try:
                        sig_obj = json.loads(signature_json, object_pairs_hook=_reject_duplicate_json_keys)
                    except json.JSONDecodeError as exc:
                        raise ES.EntryValidationError("invalid entry_anchor.signature_json") from exc
                    if not isinstance(sig_obj, dict):
                        raise ES.EntryValidationError("entry_anchor.signature_json must encode a JSON object")
                    _validate_decoded_json_strings(sig_obj, path="entry_anchor.signature_json")
            parsed["entry_anchor"].append(
                {
                    "entry_id": eid,
                    "grounding_rev": raw_rev,
                    "repo_root": repo_root,
                    "rel_path": rel_path,
                    "anchor_kind": kind,
                    "selector_json": norm_sel_json,
                    "anchor_hash": anchor_hash,
                    "commit_sha": commit_sha,
                    "verified_at": ES.normalize_utc(rec.get("verified_at", "")),
                    "analyzer_id": analyzer_id,
                    "analyzer_version": analyzer_version,
                    "file_sha256": file_sha256,
                    "sig_hash": sig_hash,
                    "body_hash": body_hash,
                    "signature_json": signature_json,
                    "evidence_ref": evidence_ref,
                    "taint_mask": raw_anc_tm,
                }
            )
        elif rtype == "outcome_event":
            eid = rec.get("entry_id")
            if not isinstance(eid, str) or not ES._ENTRY_ID_RE.match(eid):
                raise ES.EntryValidationError(f"invalid outcome_event.entry_id: {eid!r}")
            outcome = rec.get("outcome")
            if outcome not in _VALID_OUTCOMES:
                raise ES.EntryValidationError(f"invalid outcome_event.outcome: {outcome!r}")
            sess = _check_clean_imported_str(
                rec.get("session", ""), field="outcome_event.session", allow_newlines=False, allow_tabs=False
            )
            if not sess or len(sess) > 128:
                raise ES.EntryValidationError("outcome_event.session must be 1..128 characters")
            parsed["outcome_event"].append(
                {
                    "entry_id": eid,
                    "session": sess,
                    "outcome": outcome,
                    "recorded_at": ES.normalize_utc(rec.get("recorded_at", "")),
                }
            )
        elif rtype == "entry_tag":
            eid = rec.get("entry_id")
            if not isinstance(eid, str) or not ES._ENTRY_ID_RE.match(eid):
                raise ES.EntryValidationError(f"invalid entry_tag.entry_id: {eid!r}")
            raw_tag = _check_clean_imported_str(
                rec.get("tag", ""),
                field="entry_tag.tag",
                redact_check=True,
                allow_newlines=False,
                allow_tabs=False,
            )
            norm_tag = ES.normalize_tag(raw_tag, redact_fn=redact.redact)
            if raw_tag != norm_tag:
                raise ES.EntryValidationError(f"non-canonical entry_tag.tag: {raw_tag!r}")
            parsed["entry_tag"].append({"entry_id": eid, "tag": norm_tag})
        elif rtype == "fold_checkpoint":
            from lydite import folding as FLD

            validated_cp = FLD.validate_imported_fold_checkpoint(rec)
            if validated_cp["fold_key"] in seen_fold_keys:
                raise ES.EntryValidationError(f"duplicate fold_checkpoint record: {validated_cp['fold_key']!r}")
            seen_fold_keys.add(validated_cp["fold_key"])
            parsed["fold_checkpoint"].append(validated_cp)
        elif rtype == "dead_end":
            from lydite import folding as FLD

            validated_de = FLD.validate_imported_dead_end(rec)
            if validated_de["dead_end_id"] in seen_dead_ends:
                raise ES.EntryValidationError(f"duplicate dead_end record: {validated_de['dead_end_id']!r}")
            slot = (validated_de["project"], validated_de["task_id"], validated_de["hypothesis_key"])
            if slot in seen_dead_end_slots:
                raise ES.EntryValidationError(f"duplicate dead_end slot: {slot!r}")
            seen_dead_ends.add(validated_de["dead_end_id"])
            seen_dead_end_slots.add(slot)
            parsed["dead_end"].append(validated_de)
        elif rtype == "fold_episode":
            from lydite import folding as FLD

            validated_ep = FLD.validate_imported_fold_episode(rec)
            if validated_ep["episode_id"] in seen_episodes:
                raise ES.EntryValidationError(f"duplicate fold_episode record: {validated_ep['episode_id']!r}")
            seen_episodes.add(validated_ep["episode_id"])
            parsed["fold_episode"].append(validated_ep)
        elif rtype == "skill_receipt":
            from lydite import compilation as COMP

            validated_rcpt = COMP.validate_imported_skill_receipt(rec)
            if validated_rcpt["receipt_id"] in seen_receipts:
                raise ES.EntryValidationError(f"duplicate skill_receipt record: {validated_rcpt['receipt_id']!r}")
            rslot = (
                validated_rcpt["entry_id"],
                validated_rcpt["candidate_sha256"],
                validated_rcpt["task_id"],
                validated_rcpt["episode_root"],
            )
            if rslot in seen_receipt_slots:
                raise ES.EntryValidationError(f"duplicate skill_receipt slot: {rslot!r}")
            seen_receipts.add(validated_rcpt["receipt_id"])
            seen_receipt_slots.add(rslot)
            parsed["skill_receipt"].append(validated_rcpt)

    if not saw_meta:
        raise ES.EntryValidationError("empty export file missing meta header")
    seen_anchor_keys: set[tuple[str, int, str, str, str, str]] = set()
    max_anc_rev_by_entry: dict[str, int] = {}
    for anc in parsed["entry_anchor"]:
        akey = (
            anc["entry_id"],
            anc["grounding_rev"],
            normalize_path(anc["repo_root"]),
            anc["rel_path"].casefold(),
            anc["anchor_kind"],
            anc["selector_json"],
        )
        if akey in seen_anchor_keys:
            raise ES.EntryValidationError(f"duplicate entry_anchor key: {akey!r}")
        seen_anchor_keys.add(akey)
        prev_m = max_anc_rev_by_entry.get(anc["entry_id"], 0)
        if anc["grounding_rev"] > prev_m:
            max_anc_rev_by_entry[anc["entry_id"]] = anc["grounding_rev"]
    for ent in parsed["entry"]:
        max_anc_r = max_anc_rev_by_entry.get(ent["id"], 0)
        if ent.get("active_grounding_rev") is None:
            ent["active_grounding_rev"] = max_anc_r
        elif ent["active_grounding_rev"] < max_anc_r:
            raise ES.EntryValidationError(
                f"entry.active_grounding_rev ({ent['active_grounding_rev']}) precedes max anchor revision ({max_anc_r}) for {ent['id']}"
            )
    seen_tag_keys: set[tuple[str, str]] = set()
    tag_counts: dict[str, int] = {}
    for tg in parsed["entry_tag"]:
        tkey = (tg["entry_id"], tg["tag"])
        if tkey in seen_tag_keys:
            raise ES.EntryValidationError(f"duplicate entry_tag key: {tkey!r}")
        seen_tag_keys.add(tkey)
        tag_counts[tg["entry_id"]] = tag_counts.get(tg["entry_id"], 0) + 1
        if tag_counts[tg["entry_id"]] > ES.MAX_TAGS:
            raise ES.EntryValidationError(f"entry_tag count exceeds {ES.MAX_TAGS} for {tg['entry_id']}")
    return parsed


def _receipt_attestation_columns(con: sqlite3.Connection) -> str:
    """Read both pre-attestation and pre-witness stores without migrating on read."""
    return "".join(
        f", {name}" if _has_column_ro(con, "skill_receipts", name) else f", '' AS {name}"
        for name in ("attestation_mac", "witness_sha256")
    )


def _plan_and_validate_import(
    parsed: dict[str, list[dict]],
    live_projects: dict[str, list[str]],
    live_entries: dict[str, dict],
    live_tombstones: dict[str, dict],
    live_folds: dict[str, dict] | None = None,
    live_dead_ends: dict[str, dict] | None = None,
    live_closed_tasks: set[tuple[str, str]] | None = None,
    live_links: list[tuple[str, str, str]] | None = None,
    live_receipts: dict[str, dict] | None = None,
    data_root: Path | None = None,
    trusted_runner_key: bytes | None = None,
) -> dict:
    incoming_entry_by_id = {e["id"]: e for e in parsed["entry"]}
    incoming_entry_ids = set(incoming_entry_by_id.keys())
    incoming_tombstone_ids = {t["id"] for t in parsed["tombstone"]}
    if incoming_entry_ids & incoming_tombstone_ids:
        raise ES.EntryValidationError("export cannot contain both entry and tombstone for the same id")

    # Require self-contained parent IDs within the export (never probe live DB as an existence oracle).
    for src in parsed["entry_source"]:
        if src["entry_id"] not in incoming_entry_ids:
            raise ES.EntryValidationError(f"orphan entry_source for unknown entry {src['entry_id']}")
    for lk in parsed["entry_link"]:
        if lk["from_id"] not in incoming_entry_ids:
            raise ES.EntryValidationError(f"orphan entry_link from unknown entry {lk['from_id']}")
    for anc in parsed["entry_anchor"]:
        if anc["entry_id"] not in incoming_entry_ids:
            raise ES.EntryValidationError(f"orphan entry_anchor for unknown entry {anc['entry_id']}")
    for ev in parsed["outcome_event"]:
        if ev["entry_id"] not in incoming_entry_ids:
            raise ES.EntryValidationError(f"orphan outcome_event for unknown entry {ev['entry_id']}")
    for tg in parsed["entry_tag"]:
        if tg["entry_id"] not in incoming_entry_ids:
            raise ES.EntryValidationError(f"orphan entry_tag for unknown entry {tg['entry_id']}")
    for rcpt in parsed.get("skill_receipt", ()):
        if rcpt["entry_id"] not in incoming_entry_ids:
            raise ES.EntryValidationError(f"orphan skill_receipt for unknown entry {rcpt['entry_id']}")

    insert_projects = [p for p in parsed["project"] if p["project_id"] not in live_projects]
    insert_tombstones = [
        t
        for t in parsed["tombstone"]
        if t["id"] not in live_tombstones and t["id"] not in live_entries
    ]

    insert_entries: list[dict] = []
    skipped_rejected = 0
    skipped_existing = 0
    for ent in parsed["entry"]:
        eid = ent["id"]
        live_tomb = live_tombstones.get(eid)
        live_ent = live_entries.get(eid)
        if (
            (live_tomb is not None and live_tomb["final_state"] == "rejected")
            or (live_ent is not None and live_ent["state"] == "rejected")
        ):
            skipped_rejected += 1
            continue
        if live_tomb is not None or live_ent is not None:
            skipped_existing += 1
            continue
        insert_entries.append(ent)

    active_slot_keys = {
        (row["project"], row["kind"], row["name"])
        for row in live_entries.values()
        if row["kind"] in ES.NAMED_SLOT_KINDS
        and (row["kind"] == "state" or row["name"] != "")
        and row["state"] in ("confirmed", "stale")
    }
    for ent in insert_entries:
        if (
            ent["kind"] in ES.NAMED_SLOT_KINDS
            and (ent["kind"] == "state" or ent["name"] != "")
            and ent["state"] in ("confirmed", "stale")
        ):
            skey = (ent["project"], ent["kind"], ent["name"])
            if skey in active_slot_keys:
                raise ES.EntryValidationError(
                    f"duplicate active {ent['kind']} entry for ({ent['project']!r}, {ent['name']!r})"
                )
            active_slot_keys.add(skey)

    inserted_ids = {e["id"] for e in insert_entries}
    insert_sources = [s for s in parsed["entry_source"] if s["entry_id"] in inserted_ids]
    # Duplicate entries keep their local provenance. Still carry restrictions from
    # sources skipped during the merge, even if the target is already a tombstone.
    from lydite import transcripts as TX

    guards: set[tuple[str, str]] = set()
    for src in parsed["entry_source"]:
        eid = src["entry_id"]
        if eid in inserted_ids or not src["session"]:
            continue
        parent = incoming_entry_by_id[eid]
        if (
            TX._requires_quarantine(parent["state"], parent["origin"], src["origin"], src["taint_mask"])
            or live_entries.get(eid, {}).get("state") == "rejected"
            or live_tombstones.get(eid, {}).get("final_state") == "rejected"
        ):
            guards.add((src["agent"], src["session"]))
    if guards and data_root and db_path(data_root).is_file():
        # Replaying an identical export must not create redundant permanent guards.
        guards.difference_update(TX.quarantined_sessions_ro(data_root))
    guards.update((g["agent"], g["session"]) for g in parsed["session_quarantine"])
    insert_links = [lk for lk in parsed["entry_link"] if lk["from_id"] in inserted_ids]
    raw_insert_anchors = [a for a in parsed["entry_anchor"] if a["entry_id"] in inserted_ids]
    insert_outcomes = [o for o in parsed["outcome_event"] if o["entry_id"] in inserted_ids]
    insert_tags = [tg for tg in parsed["entry_tag"] if tg["entry_id"] in inserted_ids]

    effective_project_roots: dict[str, list[str]] = {
        pid: list(roots) for pid, roots in live_projects.items()
    }
    for p in insert_projects:
        effective_project_roots[p["project_id"]] = list(json.loads(p["repo_roots_json"]))

    imported_entry_by_id = {e["id"]: e for e in insert_entries}
    for anc in raw_insert_anchors:
        ent = imported_entry_by_id[anc["entry_id"]]
        proj = ent["project"]
        if not proj:
            raise ES.EntryValidationError(f"anchored entry {ent['id']} requires a non-empty project")
        proj_roots = effective_project_roots.get(proj)
        if not proj_roots:
            raise ES.EntryValidationError(f"unknown project {proj!r} for anchor on {ent['id']}")
        if _match_root_prefix(Path(anc["repo_root"]), proj_roots) is None:
            raise ES.EntryValidationError(
                f"anchor repo_root {anc['repo_root']!r} does not belong to project {proj!r}"
            )

    live_folds_map = live_folds or {}
    live_de_map = live_dead_ends or {}
    live_de_by_slot = {
        (v["project"], v["task_id"], v["hypothesis_key"]): v
        for v in live_de_map.values()
    }
    closed_live_tasks = set(live_closed_tasks or ())

    incoming_all_entry_ids = incoming_entry_ids | incoming_tombstone_ids
    incoming_dead_end_ids = {de["dead_end_id"] for de in parsed.get("dead_end", ())}
    incoming_episodes_by_id = {ep["episode_id"]: ep for ep in parsed.get("fold_episode", ())}
    # The transcript write may have survived a crash before the checkpoint commit.
    # Never pair an incoming checkpoint with a different immutable local episode.
    if data_root and incoming_episodes_by_id:
        for existing in _read_fold_episodes(data_root, sorted(incoming_episodes_by_id)):
            incoming = incoming_episodes_by_id[existing["episode_id"]]
            if any(existing[k] != incoming[k] for k in existing if k != "created_at"):
                raise ES.EntryValidationError(f"fold_episode conflict on {existing['episode_id']!r}")

    # Detect closed tasks within the export stream and forbid mixed open/closed task lifecycle states.
    stream_closed_tasks: set[tuple[str, str]] = set()
    stream_open_tasks: set[tuple[str, str]] = set()
    for cp in parsed.get("fold_checkpoint", ()):
        tkey = (cp["project"], cp["task_id"])
        if cp["status"] in ("RESOLVED", "ARCHIVED"):
            stream_closed_tasks.add(tkey)
        else:
            stream_open_tasks.add(tkey)
    for de in parsed.get("dead_end", ()):
        tkey = (de["project"], de["task_id"])
        if de["status"] in ("RESOLVED", "ARCHIVED"):
            stream_closed_tasks.add(tkey)
        else:
            stream_open_tasks.add(tkey)
    mixed_tasks = stream_closed_tasks & stream_open_tasks
    if mixed_tasks:
        raise ES.EntryValidationError(
            f"inconsistent task lifecycle statuses (open vs resolved/archived) in export for {sorted(mixed_tasks)[0]!r}"
        )

    episode_sources = _episode_sources(
        (incoming_entry_by_id[s["entry_id"]]["project"], s["agent"], s["session"], s["ref"], s["entry_id"])
        for s in parsed["entry_source"]
    )
    insert_folds: list[dict] = []
    for cp in parsed.get("fold_checkpoint", ()):
        proj = cp["project"]
        if proj not in effective_project_roots:
            raise ES.EntryValidationError(f"unknown project {proj!r} for fold_checkpoint {cp['fold_key']!r}")
        tkey = (proj, cp["task_id"])
        if tkey in closed_live_tasks and cp["status"] not in ("RESOLVED", "ARCHIVED"):
            raise ES.EntryValidationError(
                f"import blocked: cannot reopen resolved/archived task {tkey!r} with active checkpoint {cp['fold_key']!r}"
            )
        proposal_ids = json.loads(cp["proposed_entry_ids_json"])
        for prop_eid in proposal_ids:
            if prop_eid not in incoming_all_entry_ids:
                raise ES.EntryValidationError(
                    f"dangling proposed_entry_id {prop_eid!r} in fold_checkpoint {cp['fold_key']!r}"
                )
        for ref_de_id in json.loads(cp["dead_end_ids_json"]):
            if ref_de_id not in incoming_dead_end_ids:
                raise ES.EntryValidationError(
                    f"dangling dead_end_id {ref_de_id!r} in fold_checkpoint {cp['fold_key']!r}"
                )
        ep_match = incoming_episodes_by_id.get(cp["episode_id"])
        if ep_match is None:
            raise ES.EntryValidationError(f"missing fold_episode for checkpoint {cp['fold_key']!r}")
        snapshot = json.loads(ep_match["anchor_snapshot_json"])
        if snapshot.get("version") == 2 and (
            snapshot["fold_key"] != cp["fold_key"]
            or snapshot["payload_sha256"] != cp["payload_sha256"]
            or len(proposal_ids) != len(snapshot["candidate_anchors"])
            or not _checkpoint_source_ids(episode_sources, cp).issubset(proposal_ids)
            or ep_match["agent"] != cp["agent"]
            or ep_match["session_id"] != cp["session_id"]
        ):
            raise ES.EntryValidationError(
                f"fold_checkpoint {cp['fold_key']!r} does not match its fold_episode snapshot"
            )
        if (
            ep_match["project"] != proj
            or ep_match["task_id"] != cp["task_id"]
            or ep_match["boundary_kind"] != cp["boundary_kind"]
            or ep_match["summary"] != cp["summary"]
        ):
            raise ES.EntryValidationError(
                f"fold_checkpoint {cp['fold_key']!r} metadata disagrees with fold_episode {cp['episode_id']!r}"
            )
        existing_cp = live_folds_map.get(cp["fold_key"])
        if existing_cp is not None:
            immutable_fields = (
                "project",
                "task_id",
                "boundary_kind",
                "payload_sha256",
                "episode_id",
                "summary",
                "active_frontier_json",
                "proposed_entry_ids_json",
                "dead_end_ids_json",
            )
            for fname in immutable_fields:
                if existing_cp.get(fname) != cp.get(fname):
                    raise ES.EntryValidationError(
                        f"fold_checkpoint conflict on {cp['fold_key']!r}: field {fname!r} differs from live store"
                    )
            continue
        insert_folds.append(cp)

    insert_dead_ends: list[dict] = []
    for de in parsed.get("dead_end", ()):
        proj = de["project"]
        proj_roots = effective_project_roots.get(proj)
        if not proj_roots:
            raise ES.EntryValidationError(f"unknown project {proj!r} for dead_end {de['dead_end_id']!r}")
        tkey = (proj, de["task_id"])
        if tkey in closed_live_tasks and de["status"] not in ("RESOLVED", "ARCHIVED"):
            raise ES.EntryValidationError(
                f"import blocked: cannot attach active dead_end {de['dead_end_id']!r} to closed task {tkey!r}"
            )
        ep_de = incoming_episodes_by_id.get(de["episode_id"]) if de["episode_id"] else None
        if ep_de is not None and (ep_de["project"] != proj or ep_de["task_id"] != de["task_id"]):
            raise ES.EntryValidationError(
                f"dead_end {de['dead_end_id']!r} project/task disagrees with fold_episode {de['episode_id']!r}"
            )
        for anc in json.loads(de["anchors_json"]):
            if _match_root_prefix(Path(anc["repo_root"]), proj_roots) is None:
                raise ES.EntryValidationError(
                    f"dead_end anchor repo_root {anc['repo_root']!r} does not belong to project {proj!r}"
                )
        slot = (proj, de["task_id"], de["hypothesis_key"])
        existing_de = live_de_map.get(de["dead_end_id"]) or live_de_by_slot.get(slot)
        if existing_de is not None:
            if (
                existing_de["dead_end_id"] != de["dead_end_id"]
                or existing_de["hypothesis"] != de["hypothesis"]
                or existing_de["failure_evidence"] != de["failure_evidence"]
                or existing_de["anchors_json"] != de["anchors_json"]
            ):
                raise ES.EntryValidationError(
                    f"dead_end conflict on slot {slot!r}: incoming evidence or anchors differ from live store"
                )
            continue
        insert_dead_ends.append(de)

    insert_episodes: list[dict] = []
    for ep in parsed.get("fold_episode", ()):
        if ep["project"] and ep["project"] not in effective_project_roots:
            raise ES.EntryValidationError(f"unknown project {ep['project']!r} for fold_episode {ep['episode_id']!r}")
        insert_episodes.append(ep)

    # Enforce derived_from origin monotonicity & full IFC lineage taint strictly from authoritative post-import state.
    effective_origins: dict[str, str] = {}
    intrinsic_taints: dict[str, int] = {}
    for eid, row in live_tombstones.items():
        effective_origins[eid] = row["origin"]
        intrinsic_taints[eid] = taint_for_origin(row["origin"]) | int(row.get("taint_mask") or 0)
    for eid, row in live_entries.items():
        effective_origins[eid] = row["origin"]
        intrinsic_taints[eid] = int(row.get("ifc_taint_mask") if row.get("ifc_taint_mask") is not None else taint_for_origin(row["origin"]))
    for t in insert_tombstones:
        effective_origins[t["id"]] = t["origin"]
        intrinsic_taints[t["id"]] = taint_for_origin(t["origin"]) | int(t.get("taint_mask") or 0)
    sources_by_inserted: dict[str, list[int]] = {}
    for s in insert_sources:
        sources_by_inserted.setdefault(s["entry_id"], []).append(int(s["taint_mask"]))
    for e in insert_entries:
        effective_origins[e["id"]] = e["origin"]
        base_orig_tm = taint_for_origin(e["origin"])
        ent_itm = int(e.get("intrinsic_taint_mask") or 0) | base_orig_tm
        st_list = sources_by_inserted.get(e["id"], [])
        if not st_list or any(tm == TAINT_CLEAN for tm in st_list):
            w_tm = TAINT_CLEAN
        elif any((tm & (TAINT_EXTERNAL_UNTRUSTED | TAINT_LEGACY_UNATTESTED)) == 0 for tm in st_list):
            w_tm = TAINT_UNVERIFIED_INFERRED
        else:
            w_tm = TAINT_EXTERNAL_UNTRUSTED
        min_intrinsic_req = base_orig_tm | w_tm
        if e.get("_intrinsic_taint_explicit") and (ent_itm & min_intrinsic_req) != min_intrinsic_req:
            raise ES.EntryValidationError(
                f"import blocked: entry.intrinsic_taint_mask ({ent_itm}) on {e['id']} "
                f"downgrades provenance source witness taint ({min_intrinsic_req})"
            )
        intrinsic_taints[e["id"]] = ent_itm | w_tm

    for lk in insert_links:
        if lk["rel_type"] != "derived_from":
            continue
        child = imported_entry_by_id[lk["from_id"]]
        child_rank = ES.ORIGIN_RANK[child["origin"]]
        pid = lk["to_id"]
        parent_origin = effective_origins.get(pid)
        parent_rank = ES.ORIGIN_RANK[parent_origin] if parent_origin is not None else 1
        if child_rank > parent_rank:
            raise ES.EntryValidationError(
                f"import blocked: derived_from origin {child['origin']!r} on {child['id']} "
                f"exceeds parent {pid!r} rank ({parent_origin or 'missing_parent'!r})"
            )

    ifc_adj: dict[str, list[str]] = {}
    for from_id, to_id, rel_type in (live_links or ()):
        if rel_type in ("derived_from", "depends_on"):
            ifc_adj.setdefault(from_id, []).append(to_id)
    for lk in insert_links:
        if lk["rel_type"] in ("derived_from", "depends_on"):
            ifc_adj.setdefault(lk["from_id"], []).append(lk["to_id"])

    def _post_import_lineage_only_taint(start_id: str) -> int:
        mask = TAINT_CLEAN
        q: deque[str] = deque(ifc_adj.get(start_id, ()))
        vis: set[str] = {start_id}
        while q:
            cur = q.popleft()
            if cur in vis:
                continue
            vis.add(cur)
            mask |= intrinsic_taints.get(cur, TAINT_EXTERNAL_UNTRUSTED | TAINT_LEGACY_UNATTESTED)
            for nxt in ifc_adj.get(cur, ()):
                if nxt not in vis:
                    q.append(nxt)
        return mask

    lineage_only_by_id = {eid: _post_import_lineage_only_taint(eid) for eid in inserted_ids}
    post_import_taint_by_id = {
        eid: (intrinsic_taints[eid] | lineage_only_by_id[eid])
        for eid in inserted_ids
    }

    # Bidirectional cross-table taint check: detect downgraded entry_source.taint_mask when entry carries non-origin taint.
    for e in insert_entries:
        eid = e["id"]
        st_list = sources_by_inserted.get(eid, [])
        if st_list and e.get("_intrinsic_taint_explicit"):
            max_src_tm = 0
            for tm in st_list:
                max_src_tm |= tm
            explained = taint_for_origin(e["origin"]) | max_src_tm | lineage_only_by_id[eid]
            ent_itm = int(e.get("intrinsic_taint_mask") or 0)
            if (ent_itm & ~explained) != 0:
                raise ES.EntryValidationError(
                    f"import blocked: entry_source.taint_mask on {eid} is inconsistent with entry.intrinsic_taint_mask ({ent_itm})"
                )

    insert_anchors: list[dict] = []
    for anc in raw_insert_anchors:
        ent = imported_entry_by_id[anc["entry_id"]]
        eid = ent["id"]
        req_tm = post_import_taint_by_id[eid]
        raw_tm = anc.get("taint_mask")
        if raw_tm is None:
            resolved_tm = req_tm
        else:
            if anc["grounding_rev"] == int(ent["active_grounding_rev"] or 0):
                if (raw_tm & req_tm) != req_tm:
                    raise ES.EntryValidationError(
                        f"import blocked: active entry_anchor taint_mask ({raw_tm}) on {eid} "
                        f"downgrades required IFC taint ({req_tm})"
                    )
                st_list = sources_by_inserted.get(eid, [])
                max_src_tm = 0
                for tm in st_list:
                    max_src_tm |= tm
                explained_anc = (
                    (int(ent.get("intrinsic_taint_mask") or 0) if ent.get("_intrinsic_taint_explicit") else req_tm)
                    | max_src_tm
                    | lineage_only_by_id[eid]
                )
                if st_list and (int(raw_tm) & ~explained_anc) != 0:
                    raise ES.EntryValidationError(
                        f"import blocked: entry/source taint downgraded below active entry_anchor taint_mask ({raw_tm}) on {eid}"
                    )
            resolved_tm = int(raw_tm)
        anc_copy = dict(anc)
        anc_copy["taint_mask"] = resolved_tm
        insert_anchors.append(anc_copy)

    from lydite import compilation as COMP

    eff_key = trusted_runner_key
    if eff_key is None and data_root is not None:
        eff_key = COMP.load_runner_key_ro(data_root)

    live_rcpt_map = live_receipts or {}
    live_rcpt_by_slot = {
        (v["entry_id"], v["candidate_sha256"], v["task_id"], v["episode_root"]): v
        for v in live_rcpt_map.values()
    }
    insert_receipts: list[dict] = []
    skipped_existing_receipts = 0
    skipped_unattested_receipts = 0
    unattested_receipts_imported = 0
    for rcpt in parsed.get("skill_receipt", ()):
        eid = rcpt["entry_id"]
        inc_ent = incoming_entry_by_id[eid]
        witness = incoming_episodes_by_id.get(rcpt["episode_root"])
        if witness and rcpt.get("witness_sha256") and COMP.compute_witness_sha256(witness) != rcpt["witness_sha256"]:
            raise ES.EntryValidationError(f"skill_receipt {rcpt['receipt_id']!r} witness does not match fold_episode")
        if inc_ent["kind"] != "procedure":
            raise ES.EntryValidationError(
                f"skill_receipt {rcpt['receipt_id']!r} targets non-procedure entry {eid} ({inc_ent['kind']!r})"
            )
        if rcpt["project"] != inc_ent["project"] or not rcpt["project"] or rcpt["project"] not in effective_project_roots:
            raise ES.EntryValidationError(
                f"skill_receipt {rcpt['receipt_id']!r} project {rcpt['project']!r} disagrees with entry {eid}"
            )
        expected_cand_sha = COMP.compute_procedure_artifact_sha256(inc_ent)
        if rcpt["candidate_sha256"] != expected_cand_sha:
            raise ES.EntryValidationError(
                f"skill_receipt {rcpt['receipt_id']!r} candidate_sha256 does not match procedure {eid} artifact digest"
            )
        max_rev = int(inc_ent.get("active_grounding_rev") or 0)
        if max_rev < 1 or rcpt["grounding_rev"] > max_rev:
            raise ES.EntryValidationError(
                f"skill_receipt {rcpt['receipt_id']!r} grounding_rev {rcpt['grounding_rev']} exceeds entry active_grounding_rev ({max_rev})"
            )
        rslot = (eid, rcpt["candidate_sha256"], rcpt["task_id"], rcpt["episode_root"])
        existing_rcpt = live_rcpt_map.get(rcpt["receipt_id"]) or live_rcpt_by_slot.get(rslot)
        if existing_rcpt is not None:
            for fname in (
                "receipt_id",
                "entry_id",
                "project",
                "candidate_sha256",
                "task_id",
                "episode_root",
                "grounding_rev",
                "workspace_tree_hash",
                "verify_cmd_json",
                "exit_code",
                "taint_mask",
                "verifier_kind",
                "attestation_mac",
                "witness_sha256",
            ):
                if existing_rcpt.get(fname, "") != rcpt.get(fname, ""):
                    raise ES.EntryValidationError(
                        f"skill_receipt conflict on {rcpt['receipt_id']!r}: field {fname!r} differs from live store"
                    )
            skipped_existing_receipts += 1
            continue

        is_mac_valid = COMP.verify_receipt_mac_with_key(eff_key, rcpt)
        if eid not in inserted_ids:
            # Merge import onto existing live entry (M-04): accept iff live entry matches & HMAC attestation verifies!
            live_ent = live_entries.get(eid)
            if (
                live_ent is None
                or eid in live_tombstones
                or live_ent["state"] == "rejected"
                or live_ent["kind"] != "procedure"
                or live_ent["project"] != rcpt["project"]
                or live_ent.get("proc_artifact_sha256") != rcpt["candidate_sha256"]
                or rcpt["grounding_rev"] > int(live_ent.get("active_grounding_rev") or 0)
                or int(live_ent.get("effective_taint_mask") or 0) != TAINT_CLEAN
                or not bool(live_ent.get("has_clean_witness"))
                or rcpt["taint_mask"] != TAINT_CLEAN
                or not is_mac_valid
            ):
                skipped_unattested_receipts += 1
                continue
            insert_receipts.append(rcpt)
            continue

        req_tm = post_import_taint_by_id[eid]
        if req_tm != TAINT_CLEAN or rcpt["taint_mask"] != TAINT_CLEAN:
            raise ES.EntryValidationError(
                f"import blocked: skill_receipt {rcpt['receipt_id']!r} cannot carry or attach to tainted entry {eid} (req={req_tm}, got={rcpt['taint_mask']})"
            )
        if not any(s["taint_mask"] == TAINT_CLEAN for s in sources_by_inserted_dicts(insert_sources, eid)):
            raise ES.EntryValidationError(
                f"import blocked: skill_receipt {rcpt['receipt_id']!r} requires a clean provenance source on {eid}"
            )
        if not is_mac_valid:
            unattested_receipts_imported += 1
        insert_receipts.append(rcpt)

    return {
        "insert_projects": insert_projects,
        "insert_tombstones": insert_tombstones,
        "insert_entries": insert_entries,
        "insert_sources": insert_sources,
        "session_guards": sorted(guards),
        "insert_links": insert_links,
        "insert_anchors": insert_anchors,
        "insert_outcomes": insert_outcomes,
        "insert_tags": insert_tags,
        "insert_folds": insert_folds,
        "insert_dead_ends": insert_dead_ends,
        "insert_episodes": insert_episodes,
        "insert_receipts": insert_receipts,
        "skipped_rejected": skipped_rejected,
        "skipped_existing": skipped_existing,
        "skipped_existing_receipts": skipped_existing_receipts,
        "skipped_unattested_receipts": skipped_unattested_receipts,
        "unattested_receipts_imported": unattested_receipts_imported,
    }


def sources_by_inserted_dicts(insert_sources: list[dict], entry_id: str) -> list[dict]:
    return [s for s in insert_sources if s["entry_id"] == entry_id]


def _collect_live_import_state(
    con: sqlite3.Connection,
) -> tuple[
    dict[str, list[str]],
    dict[str, dict],
    dict[str, dict],
    dict[str, dict],
    dict[str, dict],
    set[tuple[str, str]],
    list[tuple[str, str, str]],
    dict[str, dict],
]:
    from lydite import compilation as COMP

    live_projects = {
        r["project_id"]: list(json.loads(r["repo_roots_json"]))
        for r in con.execute("SELECT project_id, repo_roots_json FROM projects").fetchall()
    }
    has_arev = _has_column_ro(con, "entries", "active_grounding_rev")
    arev_sel = ", active_grounding_rev" if has_arev else ", 0 AS active_grounding_rev"
    raw_entries = con.execute(
        f"SELECT id, state, origin, kind, project, name, text, why, payload_json{arev_sel} FROM entries"
    ).fetchall()
    live_entries: dict[str, dict] = {}
    for r in raw_entries:
        ifc_info = evaluate_entry_ifc_ro(con, r["id"])
        live_entries[r["id"]] = {
            "state": r["state"],
            "origin": r["origin"],
            "kind": r["kind"],
            "project": r["project"],
            "name": r["name"],
            "active_grounding_rev": int(r["active_grounding_rev"] or 0),
            "ifc_taint_mask": int(ifc_info["intrinsic_taint_mask"]),
            "effective_taint_mask": int(ifc_info["effective_taint_mask"]),
            "has_clean_witness": bool(ifc_info["has_clean_witness"]),
            "proc_artifact_sha256": (
                COMP.compute_procedure_artifact_sha256(dict(r))
                if r["kind"] == "procedure"
                else ""
            ),
        }
    has_tomb_tm = _has_column_ro(con, "tombstones", "taint_mask")
    tomb_tm_sel = ", taint_mask" if has_tomb_tm else ", 0 AS taint_mask"
    live_tombstones = {
        r["id"]: {
            "final_state": r["final_state"],
            "origin": r["origin"],
            "taint_mask": int(r["taint_mask"] or 0) | taint_for_origin(r["origin"]),
        }
        for r in con.execute(f"SELECT id, final_state, origin{tomb_tm_sel} FROM tombstones").fetchall()
    }
    live_links = [
        (r["from_id"], r["to_id"], r["rel_type"])
        for r in con.execute(
            "SELECT from_id, to_id, rel_type FROM entry_links WHERE rel_type IN ('derived_from', 'depends_on')"
        ).fetchall()
    ]
    live_folds: dict[str, dict] = {}
    closed_tasks: set[tuple[str, str]] = set()
    if _has_table_ro(con, "fold_checkpoints"):
        for r in con.execute(
            "SELECT fold_key, project, task_id, boundary_kind, payload_sha256, episode_id, "
            "summary, active_frontier_json, proposed_entry_ids_json, dead_end_ids_json, status "
            "FROM fold_checkpoints"
        ).fetchall():
            d = dict(r)
            live_folds[d["fold_key"]] = d
            if d["status"] in ("RESOLVED", "ARCHIVED"):
                closed_tasks.add((d["project"], d["task_id"]))
    live_dead_ends: dict[str, dict] = {}
    if _has_table_ro(con, "dead_ends"):
        for r in con.execute(
            "SELECT dead_end_id, project, task_id, hypothesis_key, hypothesis, failure_evidence, anchors_json, status "
            "FROM dead_ends"
        ).fetchall():
            d = dict(r)
            live_dead_ends[d["dead_end_id"]] = d
            if d["status"] in ("RESOLVED", "ARCHIVED"):
                closed_tasks.add((d["project"], d["task_id"]))
    live_receipts: dict[str, dict] = {}
    if _has_table_ro(con, "skill_receipts"):
        mac_sel = _receipt_attestation_columns(con)
        for r in con.execute(
            "SELECT receipt_id, entry_id, project, candidate_sha256, task_id, episode_root, "
            "grounding_rev, workspace_tree_hash, verify_cmd_json, exit_code, taint_mask, "
            f"verifier_kind, recorded_at{mac_sel} FROM skill_receipts"
        ).fetchall():
            d = dict(r)
            live_receipts[d["receipt_id"]] = d
    return (
        live_projects,
        live_entries,
        live_tombstones,
        live_folds,
        live_dead_ends,
        closed_tasks,
        live_links,
        live_receipts,
    )


def _read_live_import_state(
    db: Path,
) -> tuple[
    dict[str, list[str]],
    dict[str, dict],
    dict[str, dict],
    dict[str, dict],
    dict[str, dict],
    set[tuple[str, str]],
    list[tuple[str, str, str]],
    dict[str, dict],
]:
    if not db.is_file():
        return {}, {}, {}, {}, {}, set(), [], {}
    con = _connect_ro(db)
    try:
        with _ro_snapshot(con):
            return _collect_live_import_state(con)
    finally:
        con.close()


def import_store(
    root: Path | str,
    in_path: Path | str,
    *,
    run: bool = False,
    trusted_runner_key: bytes | None = None,
) -> dict:
    """Validate and idempotently import a canonical JSONL export (`--run` to write)."""
    src = Path(in_path)
    if not src.is_file():
        raise StoreError(f"import file not found: {src}")
    raw_text = src.read_text(encoding="utf-8")
    parsed = _parse_export_lines(raw_text)
    data_root = Path(root or default_data_root())
    db = db_path(data_root)

    (
        live_projects,
        live_entries,
        live_tombstones,
        live_folds,
        live_dead_ends,
        live_closed,
        live_links,
        live_receipts,
    ) = _read_live_import_state(db)
    pre_plan = _plan_and_validate_import(
        parsed,
        live_projects,
        live_entries,
        live_tombstones,
        live_folds,
        live_dead_ends,
        live_closed,
        live_links,
        live_receipts,
        data_root=data_root,
        trusted_runner_key=trusted_runner_key,
    )

    if not run:
        return {
            "dry_run": True,
            "db_exists": db.is_file(),
            "projects_to_insert": len(pre_plan["insert_projects"]),
            "tombstones_to_insert": len(pre_plan["insert_tombstones"]),
            "session_guards_to_merge": len(pre_plan["session_guards"]),
            "inserted": len(pre_plan["insert_entries"]),
            "folds_to_insert": len(pre_plan["insert_folds"]),
            "dead_ends_to_insert": len(pre_plan["insert_dead_ends"]),
            "episodes_to_insert": len(pre_plan["insert_episodes"]),
            "receipts_to_insert": len(pre_plan["insert_receipts"]),
            "unattested_receipts_imported": pre_plan["unattested_receipts_imported"],
            "skipped_existing_receipts": pre_plan["skipped_existing_receipts"],
            "skipped_unattested_receipts": pre_plan["skipped_unattested_receipts"],
            "skipped_rejected": pre_plan["skipped_rejected"],
            "skipped_existing": pre_plan["skipped_existing"],
        }

    data_root.mkdir(parents=True, exist_ok=True)
    if trusted_runner_key is not None:
        from lydite import compilation as COMP

        COMP.install_trusted_runner_key(data_root, trusted_runner_key)
    with write_lock(data_root):
        con = _connect_rw(db)
        try:
            _ensure_schema(con)
            con.execute("BEGIN IMMEDIATE")
            (
                live_projects,
                live_entries,
                live_tombstones,
                live_folds,
                live_dead_ends,
                live_closed,
                live_links,
                live_receipts,
            ) = _collect_live_import_state(con)
            plan = _plan_and_validate_import(
                parsed,
                live_projects,
                live_entries,
                live_tombstones,
                live_folds,
                live_dead_ends,
                live_closed,
                live_links,
                live_receipts,
                data_root=data_root,
                trusted_runner_key=trusted_runner_key,
            )

            if plan["insert_episodes"]:
                from lydite import transcripts as TX

                for ep in plan["insert_episodes"]:
                    TX.store_immutable_episode(
                        data_root,
                        episode_id=ep["episode_id"],
                        project=ep["project"],
                        task_id=ep["task_id"],
                        agent=ep["agent"],
                        session_id=ep["session_id"],
                        boundary_kind=ep["boundary_kind"],
                        summary=ep["summary"],
                        raw_body=ep["raw_body"],
                        content_sha256=ep["content_sha256"],
                        created_at=ep["created_at"],
                        anchor_snapshot_json=ep["anchor_snapshot_json"],
                        _locked=True,
                    )

            for p in plan["insert_projects"]:
                con.execute(
                    "INSERT INTO projects(project_id, title, repo_roots_json, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (p["project_id"], p["title"], p["repo_roots_json"], p["created_at"], p["updated_at"]),
                )
            con.executemany(
                "INSERT OR IGNORE INTO session_quarantine(agent, session) VALUES (?, ?)",
                plan["session_guards"],
            )
            for t in plan["insert_tombstones"]:
                con.execute(
                    "INSERT INTO tombstones(id, kind, origin, final_state, archived_at, taint_mask) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        t["id"],
                        t["kind"],
                        t["origin"],
                        t["final_state"],
                        t["archived_at"],
                        int(t.get("taint_mask") or 0) | taint_for_origin(t["origin"]),
                    ),
                )
            for e in plan["insert_entries"]:
                con.execute(
                    "INSERT INTO entries("
                    "id, kind, name, text, why, project, state, origin, valid_from, valid_until, "
                    "recorded_at, event_time, superseded_at, reviewed_at, reviewed_by, stale_reason, payload_json, "
                    "used_count, helped_count, failed_count, last_used_at, active_grounding_rev, intrinsic_taint_mask"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        e["id"],
                        e["kind"],
                        e["name"],
                        e["text"],
                        e["why"],
                        e["project"],
                        e["state"],
                        e["origin"],
                        e["valid_from"],
                        e["valid_until"],
                        e["recorded_at"],
                        e.get("event_time", ""),
                        e["superseded_at"],
                        e["reviewed_at"],
                        e["reviewed_by"],
                        e["stale_reason"],
                        e["payload_json"],
                        e["used_count"],
                        e["helped_count"],
                        e["failed_count"],
                        e["last_used_at"],
                        int(e.get("active_grounding_rev") or 0),
                        int(e.get("intrinsic_taint_mask") or 0) | taint_for_origin(e["origin"]),
                    ),
                )
            for s in plan["insert_sources"]:
                con.execute(
                    "INSERT INTO entry_sources("
                    "entry_id, agent, session, ref, origin, proposed_at, content_sha256, excerpt, taint_mask"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT(entry_id, agent, session, ref, origin, content_sha256) DO UPDATE SET "
                    "taint_mask = (entry_sources.taint_mask | excluded.taint_mask)",
                    (
                        s["entry_id"],
                        s["agent"],
                        s["session"],
                        s["ref"],
                        s["origin"],
                        s["proposed_at"],
                        s["content_sha256"],
                        s["excerpt"],
                        int(s.get("taint_mask") or 0) | taint_for_origin(s["origin"]),
                    ),
                )
            for lk in plan["insert_links"]:
                con.execute(
                    "INSERT OR IGNORE INTO entry_links(from_id, to_id, rel_type, created_at) "
                    "VALUES (?, ?, ?, ?)",
                    (lk["from_id"], lk["to_id"], lk["rel_type"], lk["created_at"]),
                )
            for a in plan["insert_anchors"]:
                con.execute(
                    "INSERT INTO entry_anchors("
                    "entry_id, grounding_rev, repo_root, rel_path, anchor_kind, selector_json, "
                    "anchor_hash, commit_sha, verified_at, analyzer_id, analyzer_version, "
                    "file_sha256, sig_hash, body_hash, signature_json, evidence_ref, taint_mask"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        a["entry_id"],
                        a["grounding_rev"],
                        a["repo_root"],
                        a["rel_path"],
                        a["anchor_kind"],
                        a["selector_json"],
                        a["anchor_hash"],
                        a["commit_sha"],
                        a["verified_at"],
                        a["analyzer_id"],
                        a["analyzer_version"],
                        a["file_sha256"],
                        a["sig_hash"],
                        a["body_hash"],
                        a["signature_json"],
                        a["evidence_ref"],
                        int(a.get("taint_mask") or 0),
                    ),
                )
            for ev in plan["insert_outcomes"]:
                con.execute(
                    "INSERT OR IGNORE INTO outcome_events(entry_id, session, outcome, recorded_at) "
                    "VALUES (?, ?, ?, ?)",
                    (ev["entry_id"], ev["session"], ev["outcome"], ev["recorded_at"]),
                )
            for tg in plan["insert_tags"]:
                con.execute(
                    "INSERT OR IGNORE INTO entry_tags(entry_id, tag) VALUES (?, ?)",
                    (tg["entry_id"], tg["tag"]),
                )
            for cp in plan["insert_folds"]:
                con.execute(
                    "INSERT INTO fold_checkpoints("
                    "fold_key, project, task_id, boundary_kind, payload_sha256, episode_id, "
                    "agent, session_id, summary, active_frontier_json, proposed_entry_ids_json, "
                    "dead_end_ids_json, status, created_at, resolved_at"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        cp["fold_key"],
                        cp["project"],
                        cp["task_id"],
                        cp["boundary_kind"],
                        cp["payload_sha256"],
                        cp["episode_id"],
                        cp["agent"],
                        cp["session_id"],
                        cp["summary"],
                        cp["active_frontier_json"],
                        cp["proposed_entry_ids_json"],
                        cp["dead_end_ids_json"],
                        cp["status"],
                        cp["created_at"],
                        cp["resolved_at"],
                    ),
                )
            for de in plan["insert_dead_ends"]:
                con.execute(
                    "INSERT INTO dead_ends("
                    "dead_end_id, project, task_id, hypothesis_key, hypothesis, failure_evidence, "
                    "episode_id, agent, session_id, origin, status, anchors_json, created_at, updated_at"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        de["dead_end_id"],
                        de["project"],
                        de["task_id"],
                        de["hypothesis_key"],
                        de["hypothesis"],
                        de["failure_evidence"],
                        de["episode_id"],
                        de["agent"],
                        de["session_id"],
                        de["origin"],
                        de["status"],
                        de["anchors_json"],
                        de["created_at"],
                        de["updated_at"],
                    ),
                )
            for rcpt in plan["insert_receipts"]:
                con.execute(
                    "INSERT INTO skill_receipts("
                    "receipt_id, entry_id, project, candidate_sha256, task_id, episode_root, "
                    "grounding_rev, workspace_tree_hash, verify_cmd_json, exit_code, taint_mask, "
                    "verifier_kind, recorded_at, attestation_mac, witness_sha256"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        rcpt["receipt_id"],
                        rcpt["entry_id"],
                        rcpt["project"],
                        rcpt["candidate_sha256"],
                        rcpt["task_id"],
                        rcpt["episode_root"],
                        int(rcpt["grounding_rev"]),
                        rcpt["workspace_tree_hash"],
                        rcpt["verify_cmd_json"],
                        int(rcpt["exit_code"]),
                        int(rcpt["taint_mask"]),
                        rcpt["verifier_kind"],
                        rcpt["recorded_at"],
                        rcpt.get("attestation_mac") or "",
                        rcpt.get("witness_sha256") or "",
                    ),
                )
            con.execute("COMMIT")
            return {
                "dry_run": False,
                "db_exists": True,
                "projects_inserted": len(plan["insert_projects"]),
                "tombstones_inserted": len(plan["insert_tombstones"]),
                "inserted": len(plan["insert_entries"]),
                "folds_inserted": len(plan["insert_folds"]),
                "dead_ends_inserted": len(plan["insert_dead_ends"]),
                "receipts_inserted": len(plan["insert_receipts"]),
                "unattested_receipts_imported": plan["unattested_receipts_imported"],
                "skipped_existing_receipts": plan["skipped_existing_receipts"],
                "skipped_unattested_receipts": plan["skipped_unattested_receipts"],
                "skipped_rejected": plan["skipped_rejected"],
                "skipped_existing": plan["skipped_existing"],
            }
        except Exception:
            try:
                con.execute("ROLLBACK")
            except sqlite3.DatabaseError:
                pass
            raise
        finally:
            con.close()

