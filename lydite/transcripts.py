# -*- coding: utf-8 -*-
"""Redacted fallback transcript storage (`transcripts.db`), queue capture, and guarded pruning."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import tempfile
import unicodedata
from contextlib import ExitStack, closing, contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

from lydite import entry_schema as ES
from lydite import queue, redact, session_parsers, store

DB_FILENAME = "transcripts.db"

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS meta (
    k TEXT PRIMARY KEY,
    v TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sessions (
    agent TEXT NOT NULL,
    session_id TEXT NOT NULL,
    project TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL DEFAULT '',
    captured_at TEXT NOT NULL,
    session_at TEXT NOT NULL DEFAULT '',
    message_count INTEGER NOT NULL DEFAULT 0,
    user_body TEXT NOT NULL DEFAULT '',
    assistant_body TEXT NOT NULL DEFAULT '',
    content_sha256 TEXT NOT NULL,
    PRIMARY KEY (agent, session_id)
);
CREATE INDEX IF NOT EXISTS idx_sessions_project_time
    ON sessions(project, session_at DESC, captured_at DESC);
CREATE TABLE IF NOT EXISTS episodes (
    episode_id TEXT PRIMARY KEY,
    project TEXT NOT NULL DEFAULT '',
    task_id TEXT NOT NULL DEFAULT '',
    agent TEXT NOT NULL DEFAULT '',
    session_id TEXT NOT NULL DEFAULT '',
    boundary_kind TEXT NOT NULL,
    summary TEXT NOT NULL DEFAULT '',
    raw_body TEXT NOT NULL DEFAULT '',
    content_sha256 TEXT NOT NULL,
    created_at TEXT NOT NULL,
    anchor_snapshot_json TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_episodes_project_task
    ON episodes(project, task_id, created_at DESC);
"""

_TRIGGER_STATEMENTS = (
    """
    CREATE TRIGGER IF NOT EXISTS transcripts_ai AFTER INSERT ON sessions
    BEGIN
        INSERT INTO transcripts_fts(agent, session_id, title, user_body, assistant_body)
        VALUES (NEW.agent, NEW.session_id, NEW.title, NEW.user_body, NEW.assistant_body);
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS transcripts_ad AFTER DELETE ON sessions
    BEGIN
        DELETE FROM transcripts_fts WHERE agent = OLD.agent AND session_id = OLD.session_id;
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS transcripts_au AFTER UPDATE OF title, user_body, assistant_body ON sessions
    BEGIN
        DELETE FROM transcripts_fts WHERE agent = OLD.agent AND session_id = OLD.session_id;
        INSERT INTO transcripts_fts(agent, session_id, title, user_body, assistant_body)
        VALUES (NEW.agent, NEW.session_id, NEW.title, NEW.user_body, NEW.assistant_body);
    END
    """,
)


def transcripts_db_path(root: Path | str | None = None) -> Path:
    return Path(root or store.default_data_root()) / DB_FILENAME


def ensure_transcripts_schema(con: sqlite3.Connection) -> None:
    has_fts = (
        con.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='transcripts_fts'"
        ).fetchone()
        is not None
    )
    if has_fts:
        has_episodes = (
            con.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='episodes'"
            ).fetchone()
            is not None
        )
        if has_episodes:
            ep_cols = {r[1] for r in con.execute("PRAGMA table_info(episodes)").fetchall()}
            if "anchor_snapshot_json" in ep_cols:
                return
            con.execute("BEGIN IMMEDIATE")
            try:
                con.execute("ALTER TABLE episodes ADD COLUMN anchor_snapshot_json TEXT NOT NULL DEFAULT '{}'")
                con.execute("INSERT OR REPLACE INTO meta(k, v) VALUES ('schema_version', 'transcripts/2.1')")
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
            con.execute(
                """
                CREATE TABLE IF NOT EXISTS episodes (
                    episode_id TEXT PRIMARY KEY,
                    project TEXT NOT NULL DEFAULT '',
                    task_id TEXT NOT NULL DEFAULT '',
                    agent TEXT NOT NULL DEFAULT '',
                    session_id TEXT NOT NULL DEFAULT '',
                    boundary_kind TEXT NOT NULL,
                    summary TEXT NOT NULL DEFAULT '',
                    raw_body TEXT NOT NULL DEFAULT '',
                    content_sha256 TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    anchor_snapshot_json TEXT NOT NULL DEFAULT '{}'
                )
                """
            )
            con.execute(
                "CREATE INDEX IF NOT EXISTS idx_episodes_project_task "
                "ON episodes(project, task_id, created_at DESC)"
            )
            con.execute("INSERT OR REPLACE INTO meta(k, v) VALUES ('schema_version', 'transcripts/2.1')")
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
                "CREATE VIRTUAL TABLE IF NOT EXISTS transcripts_fts USING fts5("
                "agent UNINDEXED, session_id UNINDEXED, title, user_body, assistant_body, tokenize='trigram')"
            )
        except sqlite3.OperationalError as exc:
            raise store.StoreError(
                "SQLite FTS5 'trigram' tokenizer is unavailable for transcripts.db"
            ) from exc
        for trig in _TRIGGER_STATEMENTS:
            con.execute(trig)
        con.execute("INSERT OR IGNORE INTO meta(k, v) VALUES ('schema_version', 'transcripts/2.1')")
        con.execute("COMMIT")
    except Exception:
        try:
            con.execute("ROLLBACK")
        except sqlite3.DatabaseError:
            pass
        raise


def _parse_utc(ts: str) -> datetime:
    norm = ES.normalize_utc(ts)
    return datetime.fromisoformat(norm[:-1] + "+00:00")


def _normalize_capture_ts(raw_ts: object, fallback: str) -> str:
    if isinstance(raw_ts, str) and raw_ts.strip():
        try:
            return ES.normalize_utc(raw_ts.strip())
        except ES.EntryValidationError:
            try:
                dt = datetime.fromisoformat(raw_ts.strip())
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                return ES._fmt_utc(dt)
            except ValueError:
                pass
    return fallback


def _excerpt_snippet(toks: list[str], *texts: str) -> str:
    joined = [t for t in texts if t]
    for text in joined:
        low = text.casefold()
        for tok in toks:
            idx = low.find(tok.casefold())
            if idx != -1:
                start = max(0, idx - 40)
                end = min(len(text), idx + len(tok) + 60)
                prefix = "... " if start > 0 else ""
                suffix = " ..." if end < len(text) else ""
                snip = text[start:idx] + "[" + text[idx : idx + len(tok)] + "]" + text[idx + len(tok) : end]
                return (prefix + snip.replace("\n", " ") + suffix).strip()
    return (joined[0][:120].replace("\n", " ").strip()) if joined else ""


_GUARD_AGENT_ALIASES = {
    "codex-mcp-client": "codex",
    "codex": "codex",
    "claude-code": "claude-code",
    "claude": "claude-code",
}
_NATIVE_TRANSCRIPT_AGENTS = frozenset({"claude-code", "codex", "chatgpt", "claude-web", "antigravity"})


def _normalize_guard_agent(raw_agent: object) -> str:
    cleaned = str(raw_agent or "").strip().casefold()
    return _GUARD_AGENT_ALIASES.get(cleaned, cleaned)


def _requires_quarantine(state: str, ent_origin: str, src_origin: str, mask: int) -> bool:
    return (
        state == "rejected"
        or ent_origin == "external_doc"
        or src_origin == "external_doc"
        or bool(mask & (store.TAINT_EXTERNAL_UNTRUSTED | store.TAINT_LEGACY_UNATTESTED))
    )


def _guard_agent_matches(source: str, target: str) -> bool:
    return source == target or source not in _NATIVE_TRANSCRIPT_AGENTS or target not in _NATIVE_TRANSCRIPT_AGENTS


def _session_trust_map_ro(
    data_root: Path,
    session_keys: list[tuple[str, str]],
) -> dict[tuple[str, str], dict[str, int | bool]]:
    """Inspect entries.db (?mode=ro) to quarantine untrusted/rejected sessions and flag superseded ones."""
    entries_db = store.db_path(data_root)
    if not session_keys or not entries_db.is_file():
        return {}

    con = None
    archived_agents: dict[str, set[str]] = {}
    rows_by_session: dict[str, list[tuple[str, str, str, str, int]]] = {}
    try:
        con = store._connect_ro(entries_db)
        with store._ro_snapshot(con):
            archived = store._has_table_ro(con, "session_quarantine")
            session_ids = sorted({sid for _ag, sid in session_keys if sid})
            has_src_tm = store._has_column_ro(con, "entry_sources", "taint_mask")
            tm_sel = "s.taint_mask" if has_src_tm else "0 AS taint_mask"
            for off in range(0, len(session_ids), 450):
                batch = session_ids[off : off + 450]
                ph = ", ".join("?" for _ in batch)
                if archived:
                    for r in con.execute(
                        f"SELECT agent, session FROM session_quarantine WHERE session IN ({ph})", batch,
                    ):
                        archived_agents.setdefault(r["session"], set()).add(_normalize_guard_agent(r["agent"]))
                for r in con.execute(
                    f"SELECT s.agent, s.session, s.origin AS src_origin, {tm_sel}, e.state, e.origin AS ent_origin "
                    "FROM entry_sources s "
                    "JOIN entries e ON e.id = s.entry_id "
                    f"WHERE s.session IN ({ph})",
                    batch,
                ).fetchall():
                    rows_by_session.setdefault(r["session"], []).append(
                        (
                            _normalize_guard_agent(r["agent"]),
                            r["state"],
                            r["ent_origin"],
                            r["src_origin"],
                            int(r["taint_mask"] or 0),
                        )
                    )
    finally:
        if con is not None:
            con.close()

    out: dict[tuple[str, str], dict[str, int | bool]] = {}
    for agent, session_id in session_keys:
        norm_t = _normalize_guard_agent(agent)
        archived = any(_guard_agent_matches(a, norm_t) for a in archived_agents.get(session_id, ()))
        matched = [
            (state, ent_origin, src_origin, src_tm)
            for norm_s, state, ent_origin, src_origin, src_tm in rows_by_session.get(session_id, ())
            if _guard_agent_matches(norm_s, norm_t)
        ]
        if not matched and not archived:
            continue
        has_untrusted = archived or any(_requires_quarantine(*row) for row in matched)
        active_confirmed = sum(
            1
            for state, ent_origin, src_origin, src_tm in matched
            if state == "confirmed"
            and ent_origin != "external_doc"
            and src_origin != "external_doc"
            and (src_tm & (store.TAINT_EXTERNAL_UNTRUSTED | store.TAINT_LEGACY_UNATTESTED)) == 0
        )
        superseded_count = sum(1 for state, _eo, _so, _tm in matched if state == "superseded")
        out[(agent, session_id)] = {
            "quarantine": bool(has_untrusted),
            "active_confirmed": active_confirmed,
            "superseded_entries": superseded_count,
        }
    return out


def quarantined_sessions_ro(data_root: Path) -> set[tuple[str, str]]:
    """Include both live source guards and the session keys retained after archival."""
    con = store._connect_ro(store.db_path(data_root))
    try:
        with store._ro_snapshot(con):
            tm = "s.taint_mask" if store._has_column_ro(con, "entry_sources", "taint_mask") else "0"
            blocked = {
                (agent, sid)
                for agent, sid, state, origin, source, mask in con.execute(
                    f"SELECT s.agent, s.session, e.state, e.origin, s.origin, {tm} "
                    "FROM entry_sources s JOIN entries e ON e.id = s.entry_id WHERE s.session != ''"
                )
                if _requires_quarantine(state, origin, source, mask)
            }
            if store._has_table_ro(con, "session_quarantine"):
                blocked.update(map(tuple, con.execute("SELECT agent, session FROM session_quarantine")))
            return blocked
    finally:
        con.close()


def search_transcripts_ro(
    root: Path | str | None,
    query: str,
    *,
    project: str | None = None,
    limit: int = 8,
    trusted_only: bool = True,
) -> list[dict]:
    """Read-only search over `transcripts.db` (or legacy `search-index.db`), never creating files.

    When `trusted_only=True` (default), sessions linked in `entries.db` to `external_doc` or
    `rejected` entries are quarantined, and sessions whose linked entries are all `superseded`
    are demoted behind active or unproposed sessions.
    """
    q = (query or "").replace("\x00", "").strip()
    if not q:
        return []
    eff_limit = max(1, min(int(limit), 50))
    fetch_limit = min(50, eff_limit * 3) if trusted_only else eff_limit
    data_root = Path(root or store.default_data_root())
    db = transcripts_db_path(data_root)

    if db.is_file():
        toks = [t for t in q.split() if t]
        has_short = any(len(t) < 3 for t in toks)
        tokinfo = store._prepare_search_tokens(q)
        con = None
        raw_hits: list[dict] = []
        try:
            con = store._connect_ro(db)
            with store._ro_snapshot(con):
                params: list = []
                proj_sql = ""
                if project is not None:
                    proj_sql = " AND s.project = ?"
                    params.append(project)
                rows: list[sqlite3.Row] = []
                seen_keys: set[tuple[str, str]] = set()

                def _append_rows(cand_rows: list[sqlite3.Row]) -> None:
                    for r in cand_rows:
                        key = (r["agent"], r["session_id"])
                        if key not in seen_keys:
                            seen_keys.add(key)
                            rows.append(r)
                            if len(rows) >= fetch_limit:
                                break

                def _fts_query(fts_expr: str) -> list[sqlite3.Row]:
                    return con.execute(
                        "SELECT s.agent, s.session_id, s.project, s.title, s.session_at, s.captured_at, "
                        "s.user_body, s.assistant_body "
                        "FROM transcripts_fts f "
                        "JOIN sessions s ON s.agent = f.agent AND s.session_id = f.session_id "
                        f"WHERE transcripts_fts MATCH ?{proj_sql} "
                        "ORDER BY bm25(transcripts_fts, 0.0, 0.0, 2.0, 1.5, 0.5) ASC, "
                        "s.session_at DESC, s.captured_at DESC LIMIT ?",
                        [fts_expr, *params, fetch_limit],
                    ).fetchall()

                def _like_and_query(tok_list: list[str]) -> list[sqlite3.Row]:
                    if not tok_list:
                        return []
                    like_clauses = []
                    like_params: list = []
                    for tok in tok_list:
                        pat = f"%{store._escape_like(tok)}%"
                        like_clauses.append(
                            "(LOWER(s.title) LIKE LOWER(?) ESCAPE '\\' "
                            "OR LOWER(s.user_body) LIKE LOWER(?) ESCAPE '\\' "
                            "OR LOWER(s.assistant_body) LIKE LOWER(?) ESCAPE '\\')"
                        )
                        like_params.extend([pat, pat, pat])
                    first_pat = f"%{store._escape_like(tok_list[0])}%"
                    where_sql = " AND ".join(like_clauses) + proj_sql
                    return con.execute(
                        "SELECT s.agent, s.session_id, s.project, s.title, s.session_at, s.captured_at, "
                        "s.user_body, s.assistant_body "
                        f"FROM sessions s WHERE {where_sql} "
                        "ORDER BY CASE WHEN LOWER(s.title) LIKE LOWER(?) ESCAPE '\\' THEN 0 "
                        "WHEN LOWER(s.user_body) LIKE LOWER(?) ESCAPE '\\' THEN 1 ELSE 2 END, "
                        "s.session_at DESC, s.captured_at DESC LIMIT ?",
                        [*like_params, *params, first_pat, first_pat, fetch_limit],
                    ).fetchall()

                # Stage 1: strict raw tokens (preserves short_like_escaped and exact lookups)
                if not has_short:
                    _append_rows(_fts_query(store._fts_literal(q)))
                else:
                    _append_rows(_like_and_query(toks))

                # Stage 2: cleaned non-stopword content-token AND
                if len(rows) < fetch_limit and tokinfo["non_stop"] != toks:
                    ge3_content = tokinfo["ge3_content"]
                    short_non_stop = tokinfo["short_non_stop"]
                    if ge3_content and not short_non_stop:
                        _append_rows(_fts_query(store._fts_and_literal(ge3_content)))
                    elif tokinfo["non_stop"]:
                        _append_rows(_like_and_query(tokinfo["non_stop"]))

                # Stage 3: natural-language BM25 OR fallback over >=3-char content tokens
                if len(rows) < fetch_limit and store._should_run_or_fallback(q, tokinfo) and tokinfo["ge3_content"]:
                    _append_rows(_fts_query(store._fts_or_literal(tokinfo["ge3_content"])))

                snip_toks = tokinfo["non_stop"] or toks
                raw_hits = [
                    {
                        "source": "transcripts_db",
                        "agent": r["agent"],
                        "session_id": r["session_id"],
                        "project": r["project"],
                        "title": r["title"],
                        "session_at": r["session_at"] or r["captured_at"],
                        "snippet": _excerpt_snippet(snip_toks, r["user_body"], r["assistant_body"], r["title"]),
                    }
                    for r in rows
                ]
        except sqlite3.DatabaseError:
            return []
        finally:
            if con is not None:
                con.close()

        if not trusted_only or not raw_hits:
            return raw_hits[:eff_limit]

        trust_map = _session_trust_map_ro(
            data_root,
            [(h["agent"], h["session_id"]) for h in raw_hits],
        )
        active_or_unlinked: list[dict] = []
        superseded_only: list[dict] = []
        for hit in raw_hits:
            info = trust_map.get((hit["agent"], hit["session_id"]))
            if info is None:
                active_or_unlinked.append(hit)
                continue
            if info["quarantine"]:
                continue
            sup_cnt = int(info["superseded_entries"])
            if sup_cnt > 0:
                hit["superseded_entries"] = sup_cnt
            if sup_cnt > 0 and int(info["active_confirmed"]) == 0:
                superseded_only.append(hit)
            else:
                active_or_unlinked.append(hit)
        return [*active_or_unlinked, *superseded_only][:eff_limit]

    return []


def _focused_window(text: str, query: str, max_chars: int = 500) -> str:
    """Return a bounded single-line window around the first query match in `text`."""
    clean = " ".join((text or "").split())
    if not clean:
        return ""
    limit = max(40, int(max_chars))
    if len(clean) <= limit:
        return clean
    toks = [t for t in (query or "").split() if len(t) >= 2]
    if not toks:
        toks = [t for t in (query or "").split() if t]
    low = clean.casefold()
    hit_idx = -1
    for tok in toks:
        pos = low.find(tok.casefold())
        if pos != -1:
            hit_idx = pos
            break
    if hit_idx == -1:
        return clean[: limit - 4].rstrip() + " ..."
    inner = max(20, limit - 8)
    start = max(0, hit_idx - inner // 3)
    end = min(len(clean), start + inner)
    if end == len(clean):
        start = max(0, end - inner)
    prefix = "... " if start > 0 else ""
    suffix = " ..." if end < len(clean) else ""
    return (prefix + clean[start:end].strip() + suffix).strip()


def fetch_entry_evidence_ro(
    root: Path | str | None,
    sources: list[dict] | None,
    *,
    query: str = "",
    max_chars: int = 500,
    allow_transcript_lookup: bool = True,
    quarantined_sessions: set[tuple[str, str]] | None = None,
) -> list[dict]:
    """Read-only L1->L2 episodic evidence lookup for a single entry's exact `(agent, session)` sources.

    Returns stored source excerpts plus (only when `allow_transcript_lookup=True` and
    `transcripts.db` exists) bounded windows from matching redacted session rows.
    Never creates `transcripts.db` and never scans unrelated or quarantined sessions.
    """
    if not sources:
        return []
    eff_max = max(80, min(int(max_chars), 1000))
    blocked_sess = quarantined_sessions or set()
    evidence: list[dict] = []
    session_keys: list[tuple[str, str]] = []
    seen_keys: set[tuple[str, str]] = set()
    for src in sources:
        if not isinstance(src, dict):
            continue
        agent = str(src.get("agent") or "").strip()
        session = str(src.get("session") or "").strip()
        excerpt = str(src.get("excerpt") or "").strip()
        if excerpt:
            evidence.append(
                {
                    "kind": "excerpt",
                    "agent": agent,
                    "session": session,
                    "snippet": _focused_window(excerpt, query, max_chars=eff_max),
                }
            )
        if (
            agent
            and session
            and (agent, session) not in blocked_sess
            and (agent, session) not in seen_keys
            and len(session_keys) < 4
        ):
            seen_keys.add((agent, session))
            session_keys.append((agent, session))

    if not allow_transcript_lookup or not session_keys:
        return evidence

    data_root = Path(root or store.default_data_root())
    db = transcripts_db_path(data_root)
    if not db.is_file():
        return evidence

    toks = [t.casefold() for t in (query or "").split() if len(t) >= 2]
    con = None
    try:
        trust = _session_trust_map_ro(data_root, session_keys)
        con = store._connect_ro(db)
        with store._ro_snapshot(con):
            for agent, session in session_keys:
                if trust.get((agent, session), {}).get("quarantine"):
                    continue
                row = con.execute(
                    "SELECT title, session_at, captured_at, user_body, assistant_body "
                    "FROM sessions WHERE agent = ? AND session_id = ?",
                    (agent, session),
                ).fetchone()
                if row is None:
                    norm_ag = _normalize_guard_agent(agent)
                    if norm_ag and norm_ag != agent:
                        row = con.execute(
                            "SELECT title, session_at, captured_at, user_body, assistant_body "
                            "FROM sessions WHERE agent = ? AND session_id = ?",
                            (norm_ag, session),
                        ).fetchone()
                    if row is None and norm_ag not in _NATIVE_TRANSCRIPT_AGENTS:
                        row = con.execute(
                            "SELECT title, session_at, captured_at, user_body, assistant_body "
                            "FROM sessions WHERE session_id = ? "
                            "ORDER BY session_at DESC, captured_at DESC LIMIT 1",
                            (session,),
                        ).fetchone()
                if row is None:
                    continue
                user_body = str(row["user_body"] or "")
                asst_body = str(row["assistant_body"] or "")
                body_parts: list[str] = []
                if user_body:
                    body_parts.append(user_body)
                if asst_body:
                    body_parts.append(asst_body)
                chosen = ""
                if toks:
                    for part in body_parts:
                        low = part.casefold()
                        if any(tok in low for tok in toks):
                            chosen = part
                            break
                if not chosen:
                    chosen = " ".join(body_parts)
                snippet = _focused_window(chosen, query, max_chars=eff_max)
                if not snippet:
                    continue
                evidence.append(
                    {
                        "kind": "transcript",
                        "agent": agent,
                        "session": session,
                        "title": str(row["title"] or ""),
                        "session_at": str(row["session_at"] or row["captured_at"] or ""),
                        "snippet": snippet,
                    }
                )
    except sqlite3.DatabaseError:
        return evidence
    finally:
        if con is not None:
            con.close()
    return evidence


def _log_capture_error(data_root: Path, message: str) -> None:
    try:
        ef = queue.errors_log(data_root)
        ef.parent.mkdir(parents=True, exist_ok=True)
        with ef.open("a", encoding="utf-8") as fh:
            fh.write(f"{ES.now_utc()} capture: {message}\n")
    except OSError:
        pass


def _reserve_claim_file(ss_dir: Path) -> Path:
    ss_dir.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(
        dir=str(ss_dir),
        prefix=f"queue.claim.{os.getpid()}.",
        suffix=".jsonl",
    )
    os.close(fd)
    return Path(name)


def _count_queue_preview(data_root: Path) -> tuple[int, int]:
    ss_dir = queue.queue_dir(data_root)
    qf = queue.queue_file(data_root)
    events = 0
    if qf.is_file():
        try:
            events += sum(1 for ln in qf.read_text(encoding="utf-8-sig", errors="replace").splitlines() if ln.strip())
        except OSError:
            pass
    claims = sorted(ss_dir.glob("queue.claim.*.jsonl")) if ss_dir.is_dir() else []
    for cl in claims:
        try:
            events += sum(1 for ln in cl.read_text(encoding="utf-8-sig", errors="replace").splitlines() if ln.strip())
        except OSError:
            pass
    return events, len(claims)


def _clean_and_redact(text: str, *, multiline: bool = True) -> str:
    if multiline:
        cleaned = "".join(
            ch for ch in (text or "").replace("\x00", "")
            if ch in ("\n", "\r", "\t") or unicodedata.category(ch) not in ("Cf", "Cc")
        )
        return redact.redact(cleaned)
    out = []
    for ch in (text or "").replace("\x00", ""):
        if ch in ("\n", "\r", "\t", "\u2028", "\u2029"):
            out.append(" ")
        elif unicodedata.category(ch) in ("Cf", "Cc"):
            continue
        else:
            out.append(ch)
    return redact.redact(" ".join("".join(out).split()))


def _parse_session_transcript(source: str, path: Path) -> dict | None:
    if source == "codex":
        return session_parsers.parse_codex(path) or session_parsers.parse_claude_code(path)
    return session_parsers.parse_claude_code(path) or session_parsers.parse_codex(path)


def capture_queue(
    root: Path | str | None,
    *,
    run: bool = True,
    now: str | None = None,
) -> dict:
    """Deterministically drain `queue/queue.jsonl` into redacted `transcripts.db`."""
    data_root = Path(root or store.default_data_root())
    now_ts = ES.normalize_utc(now) if now else ES.now_utc()
    ss_dir = queue.queue_dir(data_root)
    qf = queue.queue_file(data_root)
    db = transcripts_db_path(data_root)

    if not run:
        queued_lines, claim_count = _count_queue_preview(data_root)
        return {
            "dry_run": True,
            "captured": 0,
            "queued_events": queued_lines,
            "claim_files": claim_count,
            "missing_transcripts": 0,
            "errors": 0,
            "db_path": str(db),
        }

    # Avoid creating queue/ or worker.lock on uninitialized roots with no pending events.
    if not ss_dir.is_dir() or (not qf.exists() and not any(ss_dir.glob("queue.claim.*.jsonl"))):
        return {
            "dry_run": False,
            "captured": 0,
            "queued_events": 0,
            "claim_files": 0,
            "missing_transcripts": 0,
            "errors": 0,
            "db_path": str(db),
        }

    with store.write_lock(data_root):
        claim_paths: list[Path] = sorted(ss_dir.glob("queue.claim.*.jsonl")) if ss_dir.is_dir() else []
        if qf.is_file():
            snap = _reserve_claim_file(ss_dir)
            try:
                os.replace(str(qf), str(snap))
                claim_paths.append(snap)
            except OSError as exc:
                try:
                    snap.unlink()
                except OSError:
                    pass
                raise store.StoreError(f"failed to claim queue.jsonl: {exc}") from exc

        if not claim_paths:
            return {
                "dry_run": False,
                "captured": 0,
                "queued_events": 0,
                "claim_files": 0,
                "missing_transcripts": 0,
                "errors": 0,
                "db_path": str(db),
            }

        events: list[dict] = []
        malformed = 0
        for cpath in claim_paths:
            try:
                text = cpath.read_text(encoding="utf-8-sig", errors="replace")
            except OSError as exc:
                malformed += 1
                _log_capture_error(data_root, f"unreadable claim {cpath.name}: {exc!r}")
                continue
            for line_no, line in enumerate(text.splitlines(), start=1):
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    item = json.loads(stripped)
                except json.JSONDecodeError as exc:
                    malformed += 1
                    _log_capture_error(data_root, f"invalid JSON in {cpath.name}:{line_no}: {exc}")
                    continue
                if not isinstance(item, dict):
                    malformed += 1
                    _log_capture_error(data_root, f"non-object event in {cpath.name}:{line_no}")
                    continue
                events.append(item)

        missing = 0
        parse_errors = malformed
        rows_to_upsert: list[tuple] = []
        for ev in events:
            raw_source = str(ev.get("source") or "claude-code").strip()
            source = raw_source if raw_source in ("claude-code", "codex") else "claude-code"
            raw_tp = ev.get("transcript_path")
            if not isinstance(raw_tp, str) or not raw_tp.strip():
                missing += 1
                _log_capture_error(data_root, f"missing transcript_path for session={ev.get('session_id')!r}")
                continue
            tp = Path(raw_tp.strip())
            if not tp.is_file():
                missing += 1
                _log_capture_error(data_root, f"transcript file missing for session={ev.get('session_id')!r}")
                continue
            try:
                parsed = _parse_session_transcript(source, tp)
            except Exception as exc:
                parse_errors += 1
                _log_capture_error(data_root, f"failed parsing transcript for session={ev.get('session_id')!r}: {exc!r}")
                continue
            if not parsed or not parsed.get("messages"):
                missing += 1
                _log_capture_error(data_root, f"empty transcript for session={ev.get('session_id')!r}")
                continue

            raw_sid = ev.get("session_id") or parsed.get("session_id") or tp.stem
            try:
                clean_sid = store._clean_source_session(str(raw_sid), tp.stem[:128])
            except ES.EntryValidationError:
                clean_sid = hashlib.sha256(str(raw_sid).encode("utf-8", errors="replace")).hexdigest()[:24]

            proj = ev.get("project_id")
            if not isinstance(proj, str) or not proj.strip():
                proj = ""
                for cand in (parsed.get("project"), ev.get("cwd")):
                    if isinstance(cand, str) and cand.strip():
                        resolved = store.resolve_project(data_root, cand.strip())
                        if resolved:
                            proj = resolved
                            break
            else:
                proj = proj.strip()

            msgs = parsed["messages"]
            user_turns = [t for _, sender, t in msgs if sender == "human" and t]
            asst_turns = [t for _, sender, t in msgs if sender == "assistant" and t]
            title = _clean_and_redact(str(parsed.get("name") or "(untitled)"), multiline=False)[:240]
            user_body = _clean_and_redact("\n".join(user_turns), multiline=True)
            assistant_body = _clean_and_redact("\n".join(asst_turns), multiline=True)
            sha = hashlib.sha256(
                f"{title}\0{user_body}\0{assistant_body}".encode("utf-8")
            ).hexdigest()

            last_msg_ts = next((ts for ts, _, _ in reversed(msgs) if ts), "")
            ev_ts = ev.get("enqueued_at") or now_ts
            session_at = _normalize_capture_ts(last_msg_ts, _normalize_capture_ts(ev_ts, now_ts))

            rows_to_upsert.append(
                (
                    source,
                    clean_sid,
                    proj,
                    title,
                    now_ts,
                    session_at,
                    len(msgs),
                    user_body,
                    assistant_body,
                    sha,
                )
            )

        data_root.mkdir(parents=True, exist_ok=True)
        con = store._connect_rw(db)
        try:
            ensure_transcripts_schema(con)
            con.execute("BEGIN IMMEDIATE")
            for row in rows_to_upsert:
                con.execute(
                    "INSERT INTO sessions("
                    "agent, session_id, project, title, captured_at, session_at, "
                    "message_count, user_body, assistant_body, content_sha256"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT(agent, session_id) DO UPDATE SET "
                    "project = COALESCE(NULLIF(excluded.project, ''), sessions.project), "
                    "title = excluded.title, "
                    "captured_at = excluded.captured_at, "
                    "session_at = excluded.session_at, "
                    "message_count = excluded.message_count, "
                    "user_body = excluded.user_body, "
                    "assistant_body = excluded.assistant_body, "
                    "content_sha256 = excluded.content_sha256",
                    row,
                )
            con.execute(
                "INSERT INTO meta(k, v) VALUES ('last_captured_at', ?) "
                "ON CONFLICT(k) DO UPDATE SET v = excluded.v",
                (now_ts,),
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

        for cpath in claim_paths:
            try:
                cpath.unlink()
            except OSError:
                pass

        return {
            "dry_run": False,
            "captured": len(rows_to_upsert),
            "queued_events": len(events),
            "claim_files": len(claim_paths),
            "missing_transcripts": missing,
            "errors": parse_errors,
            "db_path": str(db),
        }


def _collect_draft_guards(entries_db: Path) -> tuple[set[tuple[str, str]], set[str], set[str]]:
    """Return `(exact_agent_session_refs, generic_sessions, sessionless_draft_projects)` via `?mode=ro`."""
    exact_refs: set[tuple[str, str]] = set()
    generic_sessions: set[str] = set()
    sessionless_projects: set[str] = set()
    if not entries_db.is_file():
        return exact_refs, generic_sessions, sessionless_projects

    con = None
    try:
        con = store._connect_ro(entries_db)
        with store._ro_snapshot(con):
            drafts = con.execute("SELECT id, project FROM entries WHERE state = 'draft'").fetchall()
            if not drafts:
                return exact_refs, generic_sessions, sessionless_projects
            proj_by_id = {d["id"]: d["project"] for d in drafts}
            sources_by_id: dict[str, list[sqlite3.Row]] = {eid: [] for eid in proj_by_id}
            src_rows = con.execute(
                "SELECT s.entry_id, s.agent, s.session "
                "FROM entry_sources s JOIN entries e ON e.id = s.entry_id "
                "WHERE e.state = 'draft'"
            ).fetchall()
            for sr in src_rows:
                sources_by_id.setdefault(sr["entry_id"], []).append(sr)

            for eid, proj in proj_by_id.items():
                srcs = sources_by_id.get(eid) or []
                if not srcs:
                    sessionless_projects.add(proj)
                    continue
                for sr in srcs:
                    sess = (sr["session"] or "").strip()
                    ag = _normalize_guard_agent(sr["agent"])
                    if not sess:
                        sessionless_projects.add(proj)
                    else:
                        exact_refs.add((ag, sess))
                        if ag not in _NATIVE_TRANSCRIPT_AGENTS:
                            generic_sessions.add(sess)
    except sqlite3.DatabaseError as exc:
        raise store.StoreError(f"cannot read draft guards from {entries_db}: {exc}") from exc
    finally:
        if con is not None:
            con.close()
    return exact_refs, generic_sessions, sessionless_projects


def prune_transcripts(
    root: Path | str | None,
    *,
    transcript_days: int = 30,
    now: str | None = None,
    run: bool = False,
    _locked: bool = False,
) -> dict:
    """Prune aged raw transcripts only when zero matching/project-sessionless drafts exist."""
    if isinstance(transcript_days, bool) or not isinstance(transcript_days, int) or transcript_days < 0:
        raise ES.EntryValidationError("transcript_days must be a non-negative integer")

    data_root = Path(root or store.default_data_root())
    now_ts = ES.normalize_utc(now) if now else ES.now_utc()
    cutoff_ts = ES._fmt_utc(_parse_utc(now_ts) - timedelta(days=transcript_days))
    tdb = transcripts_db_path(data_root)
    if not tdb.is_file():
        return {
            "dry_run": not run,
            "db_exists": False,
            "cutoff": cutoff_ts,
            "scanned": 0,
            "eligible": 0,
            "pruned": 0,
            "blocked": 0,
            "blocked_details": [],
            "reclaimable_bytes": 0,
        }

    def _evaluate_locked() -> dict:
        exact_refs, generic_sessions, sessionless_projects = _collect_draft_guards(store.db_path(data_root))
        ro_con = None
        try:
            ro_con = store._connect_ro(tdb)
            with store._ro_snapshot(ro_con):
                rows = [
                    dict(r)
                    for r in ro_con.execute(
                        "SELECT agent, session_id, project, title, captured_at, session_at, user_body, assistant_body "
                        "FROM sessions ORDER BY session_at ASC, agent ASC, session_id ASC"
                    ).fetchall()
                ]
        except sqlite3.DatabaseError:
            rows = []
        finally:
            if ro_con is not None:
                ro_con.close()

        eligible: list[dict] = []
        blocked_details: list[dict] = []
        reclaim_bytes = 0
        for row in rows:
            eff_ts = row["session_at"] or row["captured_at"]
            is_old = (eff_ts <= cutoff_ts) if transcript_days == 0 else (eff_ts < cutoff_ts)
            if not is_old:
                continue
            key = (_normalize_guard_agent(row["agent"]), row["session_id"])
            if key in exact_refs or row["session_id"] in generic_sessions:
                blocked_details.append(
                    {"agent": row["agent"], "session_id": row["session_id"], "reason": "draft_ref"}
                )
                continue
            if "" in sessionless_projects or row["project"] in sessionless_projects or (
                row["project"] == "" and sessionless_projects
            ):
                blocked_details.append(
                    {"agent": row["agent"], "session_id": row["session_id"], "reason": "sessionless_project_draft"}
                )
                continue
            eligible.append(row)
            reclaim_bytes += (
                len((row.get("title") or "").encode("utf-8"))
                + len((row.get("user_body") or "").encode("utf-8"))
                + len((row.get("assistant_body") or "").encode("utf-8"))
                + 128
            )

        pruned = 0
        if run and eligible:
            rw_con = store._connect_rw(tdb)
            try:
                ensure_transcripts_schema(rw_con)
                rw_con.execute("BEGIN IMMEDIATE")
                for row in eligible:
                    cur = rw_con.execute(
                        "DELETE FROM sessions WHERE agent = ? AND session_id = ?",
                        (row["agent"], row["session_id"]),
                    )
                    pruned += cur.rowcount
                rw_con.execute("COMMIT")
            except Exception:
                try:
                    rw_con.execute("ROLLBACK")
                except sqlite3.DatabaseError:
                    pass
                raise
            finally:
                rw_con.close()

        return {
            "dry_run": not run,
            "db_exists": True,
            "cutoff": cutoff_ts,
            "scanned": len(rows),
            "eligible": len(eligible),
            "pruned": pruned,
            "blocked": len(blocked_details),
            "blocked_details": blocked_details,
            "reclaimable_bytes": reclaim_bytes,
        }

    if run and not _locked:
        with store.write_lock(data_root):
            return _evaluate_locked()
    return _evaluate_locked()


def transcripts_stats_ro(root: Path | str | None = None) -> dict:
    """Read-only summary of captured session count and last capture timestamp."""
    data_root = Path(root or store.default_data_root())
    tdb = transcripts_db_path(data_root)
    if not tdb.is_file():
        return {"captured_sessions": 0, "last_captured_at": None}
    con = None
    try:
        con = store._connect_ro(tdb)
        with store._ro_snapshot(con):
            count = int(con.execute("SELECT COUNT(*) FROM sessions").fetchone()[0])
            row = con.execute("SELECT v FROM meta WHERE k = 'last_captured_at'").fetchone()
            last_cap = row["v"] if row is not None else None
            return {"captured_sessions": count, "last_captured_at": last_cap}
    except sqlite3.DatabaseError:
        return {"captured_sessions": 0, "last_captured_at": None}
    finally:
        if con is not None:
            con.close()


def list_unproposed_sessions(
    root: Path | str | None,
    *,
    project: str | None = None,
) -> list[dict]:
    """List captured sessions in `transcripts.db` that have zero matching `entry_sources` (?mode=ro)."""
    data_root = Path(root or store.default_data_root())
    tdb = transcripts_db_path(data_root)
    if not tdb.is_file():
        return []

    edb = store.db_path(data_root)
    proposed_exact: set[tuple[str, str]] = set()
    proposed_generic: set[str] = set()
    if edb.is_file():
        econ = None
        try:
            econ = store._connect_ro(edb)
            with store._ro_snapshot(econ):
                for row in econ.execute(
                    "SELECT DISTINCT agent, session FROM entry_sources WHERE session != ''"
                ).fetchall():
                    sess = (row["session"] or "").strip()
                    if not sess:
                        continue
                    ag = _normalize_guard_agent(row["agent"])
                    proposed_exact.add((ag, sess))
                    if ag not in _NATIVE_TRANSCRIPT_AGENTS:
                        proposed_generic.add(sess)
        except sqlite3.DatabaseError:
            return []
        finally:
            if econ is not None:
                econ.close()

    tcon = None
    try:
        tcon = store._connect_ro(tdb)
        with store._ro_snapshot(tcon):
            if project is not None:
                rows = tcon.execute(
                    "SELECT agent, session_id, project, title, captured_at, session_at, message_count "
                    "FROM sessions WHERE project = ? "
                    "ORDER BY session_at DESC, captured_at DESC, agent ASC, session_id ASC",
                    (project,),
                ).fetchall()
            else:
                rows = tcon.execute(
                    "SELECT agent, session_id, project, title, captured_at, session_at, message_count "
                    "FROM sessions "
                    "ORDER BY session_at DESC, captured_at DESC, agent ASC, session_id ASC"
                ).fetchall()
    except sqlite3.DatabaseError:
        return []
    finally:
        if tcon is not None:
            tcon.close()

    out: list[dict] = []
    for r in rows:
        key = (_normalize_guard_agent(r["agent"]), r["session_id"])
        if key in proposed_exact or r["session_id"] in proposed_generic:
            continue
        out.append(
            {
                "agent": r["agent"],
                "session_id": r["session_id"],
                "project": r["project"],
                "title": r["title"],
                "session_at": r["session_at"] or r["captured_at"],
                "captured_at": r["captured_at"],
                "message_count": int(r["message_count"] or 0),
            }
        )
    return out


def import_chat_archive(
    root: Path | str | None,
    archive_path: Path | str,
    *,
    project: str | None = None,
    provider: str | None = None,
    now: str | None = None,
) -> dict:
    """Import a Lydite Capture `.zip` or ChatGPT/Claude `.json`/`.jsonl` into redacted `transcripts.db`."""
    data_root = Path(root or store.default_data_root())
    now_ts = ES.normalize_utc(now) if now else ES.now_utc()
    src_path = Path(archive_path)
    parsed_list = session_parsers.load_chat_archive(src_path, provider=provider)
    db = transcripts_db_path(data_root)
    if not parsed_list:
        return {
            "archive": str(src_path),
            "imported": 0,
            "providers": [],
            "db_path": str(db),
        }

    explicit_proj = (project or "").strip()
    rows_to_upsert: list[tuple] = []
    providers_seen: set[str] = set()

    for idx, parsed in enumerate(parsed_list, start=1):
        msgs = parsed.get("messages") or []
        if not msgs:
            continue
        agent = _clean_and_redact(str(parsed.get("agent") or provider or "web-chat"), multiline=False)[:64] or "web-chat"
        raw_sid = parsed.get("session_id") or f"{src_path.stem}-{idx}"
        try:
            clean_sid = store._clean_source_session(str(raw_sid), f"chat-{idx}")
        except ES.EntryValidationError:
            clean_sid = hashlib.sha256(str(raw_sid).encode("utf-8", errors="replace")).hexdigest()[:24]

        eff_proj = explicit_proj
        if not eff_proj and isinstance(parsed.get("project"), str) and parsed["project"].strip():
            resolved = store.resolve_project(data_root, parsed["project"].strip())
            if resolved:
                eff_proj = resolved

        user_turns = [t for _, sender, t in msgs if sender == "human" and t]
        asst_turns = [t for _, sender, t in msgs if sender == "assistant" and t]
        title = _clean_and_redact(str(parsed.get("name") or "(untitled)"), multiline=False)[:240]
        user_body = _clean_and_redact("\n".join(user_turns), multiline=True)
        assistant_body = _clean_and_redact("\n".join(asst_turns), multiline=True)
        sha = hashlib.sha256(f"{title}\0{user_body}\0{assistant_body}".encode("utf-8")).hexdigest()

        last_msg_ts = next((ts for ts, _, _ in reversed(msgs) if ts), "")
        raw_session_at = str(parsed.get("session_at") or last_msg_ts or "").strip()
        session_at = _normalize_capture_ts(raw_session_at, now_ts)
        providers_seen.add(agent)
        rows_to_upsert.append(
            (
                agent,
                clean_sid,
                eff_proj,
                title,
                now_ts,
                session_at,
                len(msgs),
                user_body,
                assistant_body,
                sha,
            )
        )

    if not rows_to_upsert:
        return {
            "archive": str(src_path),
            "imported": 0,
            "providers": [],
            "db_path": str(db),
        }

    with store.write_lock(data_root):
        data_root.mkdir(parents=True, exist_ok=True)
        con = store._connect_rw(db)
        try:
            ensure_transcripts_schema(con)
            con.execute("BEGIN IMMEDIATE")
            for row in rows_to_upsert:
                con.execute(
                    "INSERT INTO sessions("
                    "agent, session_id, project, title, captured_at, session_at, "
                    "message_count, user_body, assistant_body, content_sha256"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT(agent, session_id) DO UPDATE SET "
                    "project = COALESCE(NULLIF(excluded.project, ''), sessions.project), "
                    "title = excluded.title, "
                    "captured_at = excluded.captured_at, "
                    "session_at = excluded.session_at, "
                    "message_count = excluded.message_count, "
                    "user_body = excluded.user_body, "
                    "assistant_body = excluded.assistant_body, "
                    "content_sha256 = excluded.content_sha256",
                    row,
                )
            con.execute(
                "INSERT INTO meta(k, v) VALUES ('last_captured_at', ?) "
                "ON CONFLICT(k) DO UPDATE SET v = excluded.v",
                (now_ts,),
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

    return {
        "archive": str(src_path),
        "imported": len(rows_to_upsert),
        "providers": sorted(providers_seen),
        "db_path": str(db),
    }


def store_immutable_episode(
    root: Path | str | None,
    *,
    episode_id: str,
    project: str,
    task_id: str,
    agent: str,
    session_id: str,
    boundary_kind: str,
    summary: str,
    raw_body: str,
    content_sha256: str,
    created_at: str,
    anchor_snapshot_json: str = "{}",
    _locked: bool = False,
) -> dict:
    """Persist an immutable, redacted cognitive-fold episode into `transcripts.db` (`INSERT OR IGNORE`)."""
    data_root = Path(root or store.default_data_root())

    def _write_locked() -> dict:
        data_root.mkdir(parents=True, exist_ok=True)
        tdb = transcripts_db_path(data_root)
        con = store._connect_rw(tdb)
        try:
            ensure_transcripts_schema(con)
            con.execute("BEGIN IMMEDIATE")
            cur = con.execute(
                "INSERT OR IGNORE INTO episodes("
                "episode_id, project, task_id, agent, session_id, boundary_kind, "
                "summary, raw_body, content_sha256, created_at, anchor_snapshot_json"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    episode_id,
                    project,
                    task_id,
                    agent,
                    session_id,
                    boundary_kind,
                    summary,
                    raw_body,
                    content_sha256,
                    created_at,
                    anchor_snapshot_json,
                ),
            )
            row = con.execute("SELECT * FROM episodes WHERE episode_id = ?", (episode_id,)).fetchone()
            con.execute("COMMIT")
            return {
                "episode_id": episode_id,
                "created": cur.rowcount == 1,
                "episode": dict(row) if row is not None else {},
                "db_path": str(tdb),
            }
        except Exception:
            try:
                con.execute("ROLLBACK")
            except sqlite3.DatabaseError:
                pass
            raise
        finally:
            con.close()

    if _locked:
        return _write_locked()
    with store.write_lock(data_root):
        return _write_locked()


@contextmanager
def _episode_reader_ro(root: Path | str | None):
    """Stream immutable episodes from one read snapshot. Missing data never certifies a fold."""
    tdb = transcripts_db_path(Path(root or store.default_data_root()))
    with ExitStack() as stack:
        con = None
        if tdb.is_file():
            try:
                db = stack.enter_context(closing(store._connect_ro(tdb)))
                stack.enter_context(store._ro_snapshot(db))
                if store._has_table_ro(db, "episodes"):
                    con = db
            except sqlite3.DatabaseError:
                pass

        def read(episode_id: str) -> dict | None:
            if con is None or not isinstance(episode_id, str) or not episode_id.strip():
                return None
            try:
                row = con.execute("SELECT * FROM episodes WHERE episode_id = ?", (episode_id.strip(),)).fetchone()
            except sqlite3.DatabaseError:
                return None
            return dict(row) if row is not None else None

        yield read


def get_episode_ro(root: Path | str | None, episode_id: str) -> dict | None:
    """Read an immutable folded episode by `episode_id` (`?mode=ro`)."""
    if not isinstance(episode_id, str) or not episode_id.strip():
        return None
    with _episode_reader_ro(root) as read:
        return read(episode_id)
