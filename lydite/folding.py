# -*- coding: utf-8 -*-
"""Cognitive-native active context folding (`fold_context`), grounded dead-end memory, and ContinuationFrame (M2)."""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import sqlite3
import unicodedata
from pathlib import Path, PurePosixPath

from lydite import anchors as ANC
from lydite import entry_schema as ES
from lydite import briefing, invalidation, redact, store, transcripts

BOUNDARY_KINDS = (
    "subgoal_verified",
    "dead_end_abandoned",
    "surprise_spike",
    "budget_watermark",
)
CHECKPOINT_STATUSES = ("ACTIVE", "RESOLVED", "ARCHIVED")
DEAD_END_STATUSES = ("ACTIVE", "RETEST_NEEDED", "RESOLVED", "ARCHIVED")
TOKEN_ESTIMATOR_ID = "lydite-conservative-v1"

DEFAULT_MAX_CONTINUATION_TOKENS = 1200
MIN_CONTINUATION_TOKENS = 64
MAX_CONTINUATION_TOKENS = 4000

MAX_EPISODE_BODY_CHARS = 65_536
MAX_SUMMARY_CHARS = 1200
MAX_FRONTIER_ITEMS = 12
MAX_FRONTIER_ITEM_CHARS = 240
MAX_DEAD_ENDS_PER_FOLD = 10
MAX_CANDIDATES_PER_FOLD = 20
MAX_DEAD_END_ANCHORS = 8
MAX_HYPOTHESIS_CHARS = 400
MAX_FAILURE_EVIDENCE_CHARS = 600

_EPISODE_ID_RE = re.compile(r"^ep_[0-9a-f]{16}$")
_DEAD_END_ID_RE = re.compile(r"^de_[0-9a-f]{14}$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_TOKEN_PIECE_RE = re.compile(r"[A-Za-z0-9_]+|[^\sA-Za-z0-9_]")


class FoldConflictError(store.StoreError):
    """Raised when an existing `fold_key` is re-submitted with a different logical payload or closed task."""


def _has_surrogate(s: str) -> bool:
    return any(0xD800 <= ord(ch) <= 0xDFFF for ch in s)


def _reject_secret_in_meta(val: str, *, field: str) -> str:
    """Reject recognizable credentials or home-directory paths inside metadata identifiers."""
    if not val:
        return val
    if redact.redact(val) != val or "[redacted:" in val.casefold():
        raise ES.EntryValidationError(f"{field} must not contain secret or user-path material")
    return val


def _clean_id_token(raw: object, *, field: str, max_len: int = 128) -> str:
    if not isinstance(raw, str):
        raise ES.EntryValidationError(f"{field} must be a string")
    if "\x00" in raw or _has_surrogate(raw) or any(unicodedata.category(c) in ("Cc", "Cf") for c in raw):
        raise ES.EntryValidationError(f"{field} contains control or surrogate characters")
    norm = unicodedata.normalize("NFKC", raw).strip()
    if not norm or len(norm) > max_len:
        raise ES.EntryValidationError(f"{field} must be 1..{max_len} characters")
    return _reject_secret_in_meta(norm, field=field)


def _clean_project_meta(raw: object, *, field: str = "project") -> str:
    pid = store._clean_project_id(raw)
    return _reject_secret_in_meta(pid, field=field)


def _clean_agent_meta(raw: object, default: str = "cli", *, field: str = "agent") -> str:
    if isinstance(raw, str) and _has_surrogate(raw):
        raise ES.EntryValidationError(f"{field} contains surrogate characters")
    ag = store._clean_source_agent(raw, default)
    return _reject_secret_in_meta(ag, field=field)


def _clean_session_meta(raw: object, default: str = "", *, field: str = "session") -> str:
    if isinstance(raw, str) and _has_surrogate(raw):
        raise ES.EntryValidationError(f"{field} contains surrogate characters")
    sess = store._clean_source_session(raw, default)
    return _reject_secret_in_meta(sess, field=field)


def _validate_max_tokens(max_tokens: object) -> int:
    if (
        isinstance(max_tokens, bool)
        or not isinstance(max_tokens, int)
        or max_tokens < MIN_CONTINUATION_TOKENS
        or max_tokens > MAX_CONTINUATION_TOKENS
    ):
        raise ES.EntryValidationError(
            f"max_tokens must be an integer in {MIN_CONTINUATION_TOKENS}..{MAX_CONTINUATION_TOKENS}"
        )
    return max_tokens


def _repo_path_key(raw_path: str) -> str:
    """Platform-consistent canonical path comparison key matching `store._part_key`."""
    s = raw_path.strip().replace("\\", "/")
    if not s:
        return ""
    posix = PurePosixPath(s).as_posix().rstrip("/") or "/"
    if os.name == "nt":
        posix = posix.casefold()
    return posix


def _clean_redacted_text(
    raw: object,
    *,
    field: str,
    max_len: int,
    allow_empty: bool = False,
    multiline: bool = True,
) -> str:
    if raw is None and allow_empty:
        return ""
    if not isinstance(raw, str):
        raise ES.EntryValidationError(f"{field} must be a string")
    if "\x00" in raw or _has_surrogate(raw):
        raise ES.EntryValidationError(f"{field} contains NUL or unpaired surrogate characters")
    text = raw.replace("\r\n", "\n").replace("\r", "\n")
    for ch in text:
        if ch == "\n" and multiline:
            continue
        if ch == "\t" and multiline:
            continue
        if unicodedata.category(ch) in ("Cc", "Cf"):
            raise ES.EntryValidationError(f"{field} contains disallowed control characters")
    redacted = redact.redact(text).strip()
    if not multiline:
        redacted = " ".join(redacted.split())
    if not allow_empty and not redacted:
        raise ES.EntryValidationError(f"{field} must not be empty")
    if len(redacted) > max_len:
        raise ES.EntryValidationError(f"{field} exceeds {max_len} characters")
    return redacted


def normalize_hypothesis_key(hypothesis: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", hypothesis).casefold().split())


def compute_episode_id(
    project: str,
    task_id: str,
    boundary_kind: str,
    summary: str,
    raw_body: str,
) -> tuple[str, str]:
    """Return the legacy content-derived ID and the stable digest of the redacted body."""
    material = f"{project}\0{task_id}\0{boundary_kind}\0{summary}\0{raw_body}".encode("utf-8")
    sha = hashlib.sha256(material).hexdigest()
    return f"ep_{sha[:16]}", sha


def _fold_episode_id(fold_key: str) -> str:
    """Bind the recovery record to a unique request, even for identical episode text."""
    digest = hashlib.sha256(f"fold-v2\0{fold_key}".encode("utf-8")).hexdigest()
    return f"ep_{digest[:16]}"


def compute_dead_end_id(project: str, task_id: str, hypothesis_key: str) -> str:
    material = f"{project}\0{task_id}\0{hypothesis_key}".encode("utf-8")
    return f"de_{hashlib.sha256(material).hexdigest()[:14]}"


def estimate_tokens(text: str) -> int:
    """Estimate the frame text budget independently of the host model's tokenizer."""
    if not text:
        return 0
    byte_bound = math.ceil(len(text.encode("utf-8")) / 3)
    piece_count = 0
    for piece in _TOKEN_PIECE_RE.findall(text):
        if piece.isascii():
            piece_count += max(1, math.ceil(len(piece) / 4))
        else:
            piece_count += 2
    return max(byte_bound, piece_count)


def _canonical_json(obj: object) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _canonicalize_resolved_anchor_for_storage(anc: dict) -> dict:
    return {
        "anchor_hash": anc.get("anchor_hash") or "",
        "anchor_kind": anc["anchor_kind"],
        "analyzer_id": anc.get("analyzer_id") or "",
        "analyzer_version": anc.get("analyzer_version") or "",
        "body_hash": anc.get("body_hash") or "",
        "commit_sha": anc.get("commit_sha") or "",
        "file_sha256": anc.get("file_sha256") or "",
        "rel_path": anc["rel_path"],
        "repo_root": anc["repo_root"],
        "selector_json": anc.get("selector_json") or "[]",
        "sig_hash": anc.get("sig_hash") or "",
        "signature_json": anc.get("signature_json") or "",
        "verified_at": anc["verified_at"],
    }


def _sort_canonical_anchors(ancs: list[dict]) -> list[dict]:
    return sorted(
        (_canonicalize_resolved_anchor_for_storage(a) for a in ancs),
        key=lambda x: (
            store.normalize_path(x["repo_root"]),
            x["rel_path"].casefold(),
            x["anchor_kind"],
            x["selector_json"],
        ),
    )


def _is_task_closed_ro(con: sqlite3.Connection, project: str, task_id: str) -> str | None:
    """Return `'ARCHIVED'` or `'RESOLVED'` if `(project, task_id)` has reached a terminal lifecycle state."""
    statuses: set[str] = set()
    if store._has_table_ro(con, "fold_checkpoints"):
        for r in con.execute(
            "SELECT DISTINCT status FROM fold_checkpoints WHERE project = ? AND task_id = ? "
            "AND status IN ('RESOLVED', 'ARCHIVED')",
            (project, task_id),
        ).fetchall():
            statuses.add(r["status"])
    if store._has_table_ro(con, "dead_ends"):
        for r in con.execute(
            "SELECT DISTINCT status FROM dead_ends WHERE project = ? AND task_id = ? "
            "AND status IN ('RESOLVED', 'ARCHIVED')",
            (project, task_id),
        ).fetchall():
            statuses.add(r["status"])
    if "ARCHIVED" in statuses:
        return "ARCHIVED"
    if "RESOLVED" in statuses:
        return "RESOLVED"
    return None


def _closed_task_ids_for_project_ro(con: sqlite3.Connection, project: str) -> set[str]:
    closed: set[str] = set()
    if store._has_table_ro(con, "fold_checkpoints"):
        for r in con.execute(
            "SELECT DISTINCT task_id FROM fold_checkpoints WHERE project = ? AND status IN ('RESOLVED', 'ARCHIVED')",
            (project,),
        ).fetchall():
            closed.add(r["task_id"])
    if store._has_table_ro(con, "dead_ends"):
        for r in con.execute(
            "SELECT DISTINCT task_id FROM dead_ends WHERE project = ? AND status IN ('RESOLVED', 'ARCHIVED')",
            (project,),
        ).fetchall():
            closed.add(r["task_id"])
    return closed


def _validate_dead_end_input(raw_de: object, idx: int) -> dict:
    if not isinstance(raw_de, dict):
        raise ES.EntryValidationError(f"dead_ends[{idx}] must be an object")
    hypothesis = _clean_redacted_text(
        raw_de.get("hypothesis"),
        field=f"dead_ends[{idx}].hypothesis",
        max_len=MAX_HYPOTHESIS_CHARS,
        multiline=False,
    )
    failure_evidence = _clean_redacted_text(
        raw_de.get("failure_evidence"),
        field=f"dead_ends[{idx}].failure_evidence",
        max_len=MAX_FAILURE_EVIDENCE_CHARS,
        multiline=True,
    )
    raw_anchors = raw_de.get("anchors")
    if not isinstance(raw_anchors, list) or not raw_anchors:
        raise ES.EntryValidationError(
            f"dead_ends[{idx}].anchors must contain 1..{MAX_DEAD_END_ANCHORS} workspace anchors"
        )
    if len(raw_anchors) > MAX_DEAD_END_ANCHORS:
        raise ES.EntryValidationError(
            f"dead_ends[{idx}].anchors cannot exceed {MAX_DEAD_END_ANCHORS} anchors"
        )
    anchors = ES._validate_anchors(raw_anchors)
    if not anchors:
        raise ES.EntryValidationError(f"dead_ends[{idx}].anchors must not be empty")
    raw_origin = raw_de.get("origin", "tool_verified")
    if raw_origin not in ("tool_verified", "agent_inferred"):
        raise ES.EntryValidationError(
            f"dead_ends[{idx}].origin must be 'tool_verified' or 'agent_inferred' (got {raw_origin!r})"
        )
    hkey = normalize_hypothesis_key(hypothesis)
    if not hkey:
        raise ES.EntryValidationError(f"dead_ends[{idx}].hypothesis normalized to empty key")
    return {
        "hypothesis": hypothesis,
        "hypothesis_key": hkey,
        "failure_evidence": failure_evidence,
        "anchors": anchors,
        "origin": raw_origin,
    }


def _compute_fold_payload_sha256(
    *,
    project: str,
    task_id: str,
    boundary_kind: str,
    summary: str,
    active_frontier: list[str],
    candidate_specs: list[tuple[dict, dict]],
    dead_ends: list[dict],
    episode_sha256: str,
) -> str:
    """Compute time-independent logical request digest so timeout retries with identical args replay idempotently."""
    canon_candidates = []
    for raw_item, val_ent in candidate_specs:
        explicit_rec = ES.normalize_utc(raw_item["recorded_at"]) if raw_item.get("recorded_at") else ""
        explicit_vf = ES.normalize_utc(raw_item["valid_from"]) if raw_item.get("valid_from") else ""
        # Preserve raw relative `event_time` token (e.g. "yesterday") when `recorded_at` was omitted so UTC day rollover never breaks retry idempotency.
        raw_ev_input = raw_item.get("event_time")
        stable_ev = (
            val_ent.get("event_time", "")
            if explicit_rec
            else (" ".join(str(raw_ev_input).strip().casefold().split()) if isinstance(raw_ev_input, str) and raw_ev_input.strip() else "")
        )
        canon_ancs = [
            {
                "anchor_kind": a["anchor_kind"],
                "commit_sha": a["commit_sha"],
                "rel_path": a["rel_path"],
                "repo_root": _repo_path_key(a["repo_root"]),
                "selector_json": a["selector_json"],
            }
            for a in val_ent["anchors"]
        ]
        canon_candidates.append(
            {
                "action": val_ent.get("action", "propose"),
                "anchors": canon_ancs,
                "event_time": stable_ev,
                "excerpt": val_ent["excerpt"],
                "explicit_recorded_at": explicit_rec,
                "explicit_valid_from": explicit_vf,
                "id": val_ent["id"],
                "kind": val_ent["kind"],
                "links": val_ent["links"],
                "name": val_ent["name"],
                "origin": val_ent["origin"],
                "payload_json": val_ent["payload_json"],
                "project": val_ent["project"],
                "ref": val_ent["ref"],
                "tags": list(val_ent.get("tags", ())),
                "text": val_ent["text"],
                "valid_until": val_ent["valid_until"],
                "why": val_ent["why"],
            }
        )

    canon_dead_ends = [
        {
            "anchors": [
                {
                    "anchor_kind": a["anchor_kind"],
                    "commit_sha": a["commit_sha"],
                    "rel_path": a["rel_path"],
                    "repo_root": _repo_path_key(a["repo_root"]),
                    "selector_json": a["selector_json"],
                }
                for a in de["anchors"]
            ],
            "failure_evidence": de["failure_evidence"],
            "hypothesis": de["hypothesis"],
            "hypothesis_key": de["hypothesis_key"],
            "origin": de["origin"],
        }
        for de in dead_ends
    ]

    envelope = {
        "active_frontier": active_frontier,
        "boundary_kind": boundary_kind,
        "candidate_entries": canon_candidates,
        "dead_ends": canon_dead_ends,
        "episode_sha256": episode_sha256,
        "project": project,
        "summary": summary,
        "task_id": task_id,
    }
    return hashlib.sha256(_canonical_json(envelope).encode("utf-8")).hexdigest()


def validate_fold_candidates(
    raw_candidates: object, project: str, *, via_mcp: bool, limit: int = MAX_CANDIDATES_PER_FOLD
) -> list[tuple[dict, dict]]:
    """Share candidate validation between the read-only planner and the checkpoint writer."""
    if raw_candidates is None:
        raw_candidates = []
    if not isinstance(raw_candidates, list):
        raise ES.EntryValidationError("candidate_entries must be an array")
    if len(raw_candidates) > limit:
        raise ES.EntryValidationError(f"candidate_entries cannot exceed {limit} items per fold")

    candidate_specs: list[tuple[dict, dict]] = []
    for idx, c_item in enumerate(raw_candidates):
        if not isinstance(c_item, dict):
            raise ES.EntryValidationError(f"candidate_entries[{idx}] must be an object")
        merged_item = dict(c_item)
        item_proj = merged_item.get("project")
        if item_proj is None or item_proj == "":
            merged_item["project"] = project
        elif _clean_project_meta(item_proj, field=f"candidate_entries[{idx}].project") != project:
            raise ES.EntryValidationError(
                f"candidate_entries[{idx}].project ({item_proj!r}) must match fold project ({project!r})"
            )
        val_ent = ES.validate_entry_input(merged_item, via_mcp=via_mcp, redact_fn=redact.redact)
        if val_ent["origin"] == "external_doc":
            raise ES.EntryValidationError(
                f"candidate_entries[{idx}] cannot carry origin='external_doc' in fold_context; use propose_entries"
            )
        if val_ent.get("action") == "retract" or any(
            lk["rel_type"] in ("retracts", "contradicts") for lk in val_ent["links"]
        ):
            raise ES.EntryValidationError(
                f"candidate_entries[{idx}] cannot retract or contest existing entries in fold_context; use propose_entries"
            )
        candidate_specs.append((merged_item, val_ent))
    return candidate_specs


def fold_context(
    root: Path | str | None,
    payload: dict,
    *,
    agent: str = "cli",
    session: str = "",
    via_mcp: bool = False,
    now: str | None = None,
    max_tokens: int = DEFAULT_MAX_CONTINUATION_TOKENS,
) -> dict:
    """Persist the episode first, then commit its checkpoint and emit a continuation frame."""
    eff_max_tokens = _validate_max_tokens(max_tokens)
    if not isinstance(payload, dict):
        raise ES.EntryValidationError("fold_context payload must be a JSON object")

    data_root = Path(root or store.default_data_root())
    fold_key = _clean_id_token(payload.get("fold_key"), field="fold_key", max_len=128)
    project = _clean_project_meta(payload.get("project"), field="project")
    task_id = _clean_id_token(payload.get("task_id"), field="task_id", max_len=128)
    boundary_kind = payload.get("boundary_kind", "subgoal_verified")
    if not isinstance(boundary_kind, str) or boundary_kind not in BOUNDARY_KINDS:
        raise ES.EntryValidationError(
            f"boundary_kind must be one of {BOUNDARY_KINDS} (got {boundary_kind!r})"
        )

    summary = _clean_redacted_text(
        payload.get("summary"),
        field="summary",
        max_len=MAX_SUMMARY_CHARS,
        allow_empty=False,
        multiline=True,
    )
    raw_episode = _clean_redacted_text(
        payload.get("raw_episode", ""),
        field="raw_episode",
        max_len=MAX_EPISODE_BODY_CHARS,
        allow_empty=True,
        multiline=True,
    )

    raw_frontier = payload.get("active_frontier")
    if raw_frontier is None:
        active_frontier: list[str] = []
    elif not isinstance(raw_frontier, list):
        raise ES.EntryValidationError("active_frontier must be an array of strings")
    else:
        if len(raw_frontier) > MAX_FRONTIER_ITEMS:
            raise ES.EntryValidationError(f"active_frontier cannot exceed {MAX_FRONTIER_ITEMS} items")
        active_frontier = [
            _clean_redacted_text(
                item,
                field=f"active_frontier[{idx}]",
                max_len=MAX_FRONTIER_ITEM_CHARS,
                multiline=False,
            )
            for idx, item in enumerate(raw_frontier)
        ]

    candidate_specs = validate_fold_candidates(payload.get("candidate_entries"), project, via_mcp=via_mcp)

    raw_dead_ends = payload.get("dead_ends")
    if raw_dead_ends is None:
        raw_dead_ends = []
    if not isinstance(raw_dead_ends, list):
        raise ES.EntryValidationError("dead_ends must be an array")
    if len(raw_dead_ends) > MAX_DEAD_ENDS_PER_FOLD:
        raise ES.EntryValidationError(f"dead_ends cannot exceed {MAX_DEAD_ENDS_PER_FOLD} items per fold")

    validated_dead_ends: list[dict] = []
    seen_hkeys: set[str] = set()
    for idx, rde in enumerate(raw_dead_ends):
        vde = _validate_dead_end_input(rde, idx)
        if vde["hypothesis_key"] in seen_hkeys:
            raise ES.EntryValidationError(
                f"duplicate dead_end hypothesis in single fold: {vde['hypothesis']!r}"
            )
        seen_hkeys.add(vde["hypothesis_key"])
        validated_dead_ends.append(vde)

    clean_agent = _clean_agent_meta(
        payload.get("agent") if not via_mcp and payload.get("agent") else agent,
        agent,
        field="agent",
    )
    # A nonempty host session is authoritative for MCP, including its quarantine status.
    source_session = session if via_mcp and session else payload.get("session")
    clean_session = _clean_session_meta(source_session, session, field="session")
    ts_now = ES.normalize_utc(now) if now else ES.now_utc()

    episode_id = _fold_episode_id(fold_key)
    legacy_id, ep_sha256 = compute_episode_id(
        project,
        task_id,
        boundary_kind,
        summary,
        raw_episode or summary,
    )
    payload_sha256 = _compute_fold_payload_sha256(
        project=project,
        task_id=task_id,
        boundary_kind=boundary_kind,
        summary=summary,
        active_frontier=active_frontier,
        candidate_specs=candidate_specs,
        dead_ends=validated_dead_ends,
        episode_sha256=ep_sha256,
    )
    snapshot = {
        "version": 2,
        "fold_key": fold_key,
        "payload_sha256": payload_sha256,
        "candidate_anchors": [],
        "dead_ends": {},
    }

    data_root.mkdir(parents=True, exist_ok=True)
    edb = store.db_path(data_root)

    idempotent_replay = False
    proposed_results: list[dict] = []
    dead_end_ids: list[str] = []
    checkpoint_created_at = ts_now
    checkpoint_status = "ACTIVE"

    with store.write_lock(data_root):
        con = store._connect_rw(edb)
        try:
            store._ensure_schema(con)
            con.execute("BEGIN IMMEDIATE")

            proj_row = con.execute(
                "SELECT repo_roots_json FROM projects WHERE project_id = ?",
                (project,),
            ).fetchone()
            if proj_row is None:
                raise ES.EntryValidationError(
                    f"unknown project {project!r} (register project via 'lyd init' first)"
                )

            existing_cp = con.execute(
                "SELECT * FROM fold_checkpoints WHERE fold_key = ?",
                (fold_key,),
            ).fetchone()
            if existing_cp is not None:
                if (
                    existing_cp["payload_sha256"] != payload_sha256
                    or existing_cp["project"] != project
                    or existing_cp["task_id"] != task_id
                    or existing_cp["episode_id"] not in (episode_id, legacy_id)
                ):
                    raise FoldConflictError(
                        f"fold_key {fold_key!r} already committed with a different payload"
                    )
                idempotent_replay = True
                episode_id = existing_cp["episode_id"]
                checkpoint_created_at = existing_cp["created_at"]
                checkpoint_status = existing_cp["status"]
                proposed_ids = json.loads(existing_cp["proposed_entry_ids_json"])
                if proposed_ids != [entry["id"] for _, entry in candidate_specs]:
                    raise FoldConflictError(f"checkpoint proposals disagree with replay for fold_key {fold_key!r}")
                # If the episode is missing, preserve its arity without certifying today's files.
                # INSERT OR IGNORE leaves an existing snapshot untouched.
                snapshot["candidate_anchors"] = [[] for _ in proposed_ids]
                dead_end_ids = json.loads(existing_cp["dead_end_ids_json"])
                for pid in proposed_ids:
                    erow = con.execute("SELECT id, state, origin FROM entries WHERE id = ?", (pid,)).fetchone()
                    if erow is not None:
                        proposed_results.append(
                            {
                                "id": erow["id"],
                                "status": "idempotent_replay",
                                "state": erow["state"],
                                "origin": erow["origin"],
                            }
                        )
                    else:
                        trow = con.execute(
                            "SELECT id, final_state, origin FROM tombstones WHERE id = ?",
                            (pid,),
                        ).fetchone()
                        proposed_results.append(
                            {
                                "id": pid,
                                "status": "idempotent_replay",
                                "state": trow["final_state"] if trow is not None else "archived",
                                "origin": trow["origin"] if trow is not None else "agent_inferred",
                            }
                        )
                con.execute("ROLLBACK")
                transcripts.store_immutable_episode(
                    data_root,
                    episode_id=episode_id,
                    project=project,
                    task_id=task_id,
                    agent=existing_cp["agent"],
                    session_id=existing_cp["session_id"],
                    boundary_kind=boundary_kind,
                    summary=summary,
                    raw_body=raw_episode or summary,
                    content_sha256=ep_sha256,
                    created_at=checkpoint_created_at,
                    anchor_snapshot_json="{}" if episode_id == legacy_id else _canonical_json(snapshot),
                    _locked=True,
                )
            else:
                closed_status = _is_task_closed_ro(con, project, task_id)
                if closed_status is not None:
                    raise FoldConflictError(
                        f"task {task_id!r} in project {project!r} is already {closed_status}; open a new task_id"
                    )

                eff_session = clean_session or f"fold:{fold_key}"[:128]
                saved = transcripts.get_episode_ro(data_root, episode_id)
                if saved is None:
                    # A pre-v2 interrupted write has no fold key. Never reuse a committed
                    # legacy snapshot for a different fold with the same summary.
                    legacy = transcripts.get_episode_ro(data_root, legacy_id)
                    if legacy is not None and con.execute(
                        "SELECT 1 FROM fold_checkpoints WHERE episode_id = ? LIMIT 1", (legacy_id,)
                    ).fetchone() is None:
                        saved = legacy
                        episode_id = legacy_id

                if saved is None:
                    # Resolve every anchor before the first durable write. Both candidates and
                    # failed hypotheses must describe this workspace, even after a retry.
                    def _snapshot_anchors(item: dict) -> list[dict]:
                        resolved = [store._resolve_and_hash_anchor(con, project, a) for a in item["anchors"]]
                        return _sort_canonical_anchors(store._dedup_resolved_anchors(resolved))

                    snapshot["candidate_anchors"] = [_snapshot_anchors(ent) for _, ent in candidate_specs]
                    snapshot["dead_ends"] = {
                        de["hypothesis_key"]: _snapshot_anchors(de) for de in validated_dead_ends
                    }
                    ep_res = transcripts.store_immutable_episode(
                        data_root,
                        episode_id=episode_id,
                        project=project,
                        task_id=task_id,
                        agent=clean_agent,
                        session_id=eff_session,
                        boundary_kind=boundary_kind,
                        summary=summary,
                        raw_body=raw_episode or summary,
                        content_sha256=ep_sha256,
                        created_at=ts_now,
                        anchor_snapshot_json=_canonical_json(snapshot),
                        _locked=True,
                    )
                    if not ep_res["created"]:
                        saved = ep_res["episode"]

                if saved is not None:
                    record = validate_imported_fold_episode(saved)
                    if record["content_sha256"] != ep_sha256:
                        raise FoldConflictError(f"fold_key {fold_key!r} already recorded with different content")
                    stored = json.loads(record["anchor_snapshot_json"])
                    if episode_id == legacy_id:
                        # Old episodes stored only dead-end evidence. An anchored candidate
                        # cannot safely be reconstructed from the current workspace.
                        snapshot["candidate_anchors"] = [[] for _ in candidate_specs]
                        snapshot["dead_ends"] = stored
                    else:
                        if stored["fold_key"] != fold_key or stored["payload_sha256"] != payload_sha256:
                            raise FoldConflictError(f"fold_key {fold_key!r} already recorded with a different payload")
                        snapshot = stored
                    if (
                        [len(group) for group in snapshot["candidate_anchors"]]
                        != [len(ent["anchors"]) for _, ent in candidate_specs]
                        or set(snapshot["dead_ends"]) != seen_hkeys
                    ):
                        raise FoldConflictError(f"incomplete original anchor snapshot for fold_key {fold_key!r}")
                    clean_agent, eff_session = record["agent"], record["session_id"]

                # Step B: Single atomic commit point in `entries.db`.
                proposed_ids_out: list[str] = []
                for (_raw_item, val_ent), pre_ancs in zip(candidate_specs, snapshot["candidate_anchors"], strict=True):
                    ent_copy = dict(val_ent)
                    if not ent_copy.get("ref"):
                        ent_copy["ref"] = f"episode://{episode_id}"
                    res = store._propose_validated_tx(
                        con,
                        ent_copy,
                        agent=clean_agent,
                        session=eff_session,
                        ts_now=ts_now,
                        from_fold=True,
                        pre_resolved_anchors=pre_ancs,
                    )
                    proposed_results.append(res)
                    proposed_ids_out.append(res["id"])

                for vde in validated_dead_ends:
                    hkey = vde["hypothesis_key"]
                    ancs_json = _canonical_json(snapshot["dead_ends"][hkey])
                    de_id = compute_dead_end_id(project, task_id, hkey)
                    con.execute(
                        "INSERT INTO dead_ends("
                        "dead_end_id, project, task_id, hypothesis_key, hypothesis, failure_evidence, "
                        "episode_id, agent, session_id, origin, status, anchors_json, created_at, updated_at"
                        ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                        "ON CONFLICT(project, task_id, hypothesis_key) DO UPDATE SET "
                        "hypothesis = excluded.hypothesis, "
                        "failure_evidence = excluded.failure_evidence, "
                        "episode_id = excluded.episode_id, "
                        "agent = excluded.agent, "
                        "session_id = excluded.session_id, "
                        "origin = excluded.origin, "
                        "status = excluded.status, "
                        "anchors_json = excluded.anchors_json, "
                        "updated_at = excluded.updated_at",
                        (
                            de_id,
                            project,
                            task_id,
                            hkey,
                            vde["hypothesis"],
                            vde["failure_evidence"],
                            episode_id,
                            clean_agent,
                            eff_session,
                            vde["origin"],
                            "ACTIVE",
                            ancs_json,
                            ts_now,
                            ts_now,
                        ),
                    )
                    dead_end_ids.append(de_id)

                con.execute(
                    "INSERT INTO fold_checkpoints("
                    "fold_key, project, task_id, boundary_kind, payload_sha256, episode_id, "
                    "agent, session_id, summary, active_frontier_json, proposed_entry_ids_json, "
                    "dead_end_ids_json, status, created_at, resolved_at"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'ACTIVE', ?, NULL)",
                    (
                        fold_key,
                        project,
                        task_id,
                        boundary_kind,
                        payload_sha256,
                        episode_id,
                        clean_agent,
                        eff_session,
                        summary,
                        _canonical_json(active_frontier),
                        _canonical_json(proposed_ids_out),
                        _canonical_json(dead_end_ids),
                        ts_now,
                    ),
                )
                con.execute("COMMIT")
        except Exception:
            if con.in_transaction:
                try:
                    con.execute("ROLLBACK")
                except sqlite3.DatabaseError:
                    pass
            raise
        finally:
            con.close()

    frame = build_continuation_frame_ro(
        data_root,
        project=project,
        task_id=task_id,
        max_tokens=eff_max_tokens,
        now=now,
    )
    return {
        "fold_key": fold_key,
        "project": project,
        "task_id": task_id,
        "boundary_kind": boundary_kind,
        "episode_id": episode_id,
        "payload_sha256": payload_sha256,
        "idempotent_replay": idempotent_replay,
        "checkpoint_status": checkpoint_status,
        "proposed_entries": proposed_results,
        "dead_end_ids": dead_end_ids,
        "continuation_frame": frame,
    }


def evaluate_dead_ends_ro(
    con: sqlite3.Connection,
    *,
    project: str,
    task_id: str | None = None,
    cache: ANC.VerificationCache | None = None,
) -> dict:
    """Evaluate open dead-ends live (`?mode=ro`) into `ACTIVE`, `RETEST_NEEDED` (confirmed drift), and `ANCHOR_UNKNOWN`."""
    if not store._has_table_ro(con, "dead_ends"):
        return {"active": [], "retest_needed": [], "unknown": [], "all": []}

    closed_tasks = _closed_task_ids_for_project_ro(con, project)
    if task_id is not None and task_id in closed_tasks:
        return {"active": [], "retest_needed": [], "unknown": [], "all": []}

    proj_row = con.execute(
        "SELECT repo_roots_json FROM projects WHERE project_id = ?",
        (project,),
    ).fetchone()
    roots: list[str] = json.loads(proj_row["repo_roots_json"]) if proj_row is not None else []
    eff_cache = cache if cache is not None else ANC.VerificationCache()

    if task_id is not None:
        rows = con.execute(
            "SELECT * FROM dead_ends WHERE project = ? AND task_id = ? AND status IN ('ACTIVE', 'RETEST_NEEDED') "
            "ORDER BY updated_at DESC, dead_end_id ASC",
            (project, task_id),
        ).fetchall()
    else:
        rows = con.execute(
            "SELECT * FROM dead_ends WHERE project = ? AND status IN ('ACTIVE', 'RETEST_NEEDED') "
            "ORDER BY updated_at DESC, dead_end_id ASC",
            (project,),
        ).fetchall()

    active_list: list[dict] = []
    retest_list: list[dict] = []
    unknown_list: list[dict] = []
    all_list: list[dict] = []

    for r in rows:
        d = dict(r)
        if d["task_id"] in closed_tasks:
            continue
        try:
            ancs = json.loads(d.get("anchors_json") or "[]")
        except json.JSONDecodeError:
            ancs = []

        changed_targets: list[dict] = []
        saw_confirmed_drift = False
        saw_unknown = not bool(ancs)

        for anc in ancs:
            det = invalidation.verify_anchor_detailed(anc, roots, cache=eff_cache)
            if det["verdict"] == "VALID":
                continue
            try:
                sel = ANC.decode_selector_json(anc.get("selector_json") or "[]")
            except ValueError:
                sel = []
            disp = ANC.format_selector_display(sel)
            target_label = f"{anc.get('rel_path', '')}#{disp}" if disp else anc.get("rel_path", "")
            changed_targets.append(
                {
                    "target": target_label,
                    "anchor_kind": anc.get("anchor_kind", ""),
                    "verdict": det["verdict"],
                    "reason": det["reason"],
                }
            )
            if det["verdict"] in ("BODY_DRIFT", "CONTRACT_BROKEN"):
                saw_confirmed_drift = True
            else:
                saw_unknown = True

        if saw_confirmed_drift or (d["status"] == "RETEST_NEEDED" and not ancs):
            eff_status = "RETEST_NEEDED"
        elif saw_unknown:
            eff_status = "ANCHOR_UNKNOWN"
        else:
            eff_status = "ACTIVE"

        item = {
            "dead_end_id": d["dead_end_id"],
            "project": d["project"],
            "task_id": d["task_id"],
            "hypothesis": d["hypothesis"],
            "failure_evidence": d["failure_evidence"],
            "episode_id": d["episode_id"],
            "stored_status": d["status"],
            "effective_status": eff_status,
            "unblocked_by": changed_targets,
            "updated_at": d["updated_at"],
        }
        all_list.append(item)
        if eff_status == "ACTIVE":
            active_list.append(item)
        elif eff_status == "RETEST_NEEDED":
            retest_list.append(item)
        else:
            unknown_list.append(item)

    return {
        "active": active_list,
        "retest_needed": retest_list,
        "unknown": unknown_list,
        "all": all_list,
    }


def _build_whole_field_header(
    *,
    project_label: str,
    suffix_note: str = "",
    task_id: str | None = None,
    fold_key: str | None = None,
    episode_id: str | None = None,
    max_tokens: int = DEFAULT_MAX_CONTINUATION_TOKENS,
) -> str:
    """Construct header dropping whole `key=value` fields if needed (never slicing `project` mid-identifier)."""
    candidates: list[str] = []
    full_parts = [f"[Lydite ContinuationFrame] project={project_label}"]
    if task_id:
        full_parts.append(f"task={task_id}")
    if fold_key:
        full_parts.append(f"checkpoint={fold_key}")
    if episode_id:
        full_parts.append(f"episode={episode_id}")
    if suffix_note:
        full_parts.append(suffix_note)
    candidates.append(" ".join(full_parts))

    if episode_id:
        p2 = [p for p in full_parts if not p.startswith("episode=")]
        candidates.append(" ".join(p2))
    if fold_key:
        p3 = [p for p in full_parts if not p.startswith(("episode=", "checkpoint="))]
        candidates.append(" ".join(p3))
    if task_id:
        p4 = [p for p in full_parts if not p.startswith(("episode=", "checkpoint=", "task="))]
        candidates.append(" ".join(p4))
    candidates.append(f"[Lydite ContinuationFrame] project={project_label}")
    candidates.append("[Lydite ContinuationFrame]")

    for cand in candidates:
        if estimate_tokens(cand + "\n") <= max_tokens:
            return cand
    return "[Lydite ContinuationFrame]"


def _render_frame_sections(
    header: str,
    summary_line: str,
    frontier_lines: list[str],
    active_de_lines: list[str],
    retest_de_lines: list[str],
    unknown_de_lines: list[str],
    committed_lines: list[str],
    draft_line: str,
) -> str:
    blocks = [header]
    if summary_line:
        blocks.append(f"Last Fold Summary:\n{summary_line}")
    if frontier_lines:
        blocks.append("Active Frontier:\n" + "\n".join(frontier_lines))
    if active_de_lines:
        blocks.append("Avoid Active Dead-Ends (workspace still matches failed state):\n" + "\n".join(active_de_lines))
    if retest_de_lines:
        blocks.append("Retest Eligible (underlying code/config changed since failure):\n" + "\n".join(retest_de_lines))
    if unknown_de_lines:
        blocks.append("Verification Paused (anchor temporarily unparseable/unknown):\n" + "\n".join(unknown_de_lines))
    if committed_lines:
        blocks.append("Confirmed Project Memory:\n" + "\n".join(committed_lines))
    if draft_line:
        blocks.append(draft_line)
    return "\n\n".join(blocks) + "\n"


def _enforce_token_budget_with_counts(
    header_kwargs: dict,
    summary_line: str,
    frontier_lines: list[str],
    active_de_lines: list[str],
    retest_de_lines: list[str],
    unknown_de_lines: list[str],
    committed_lines: list[str],
    draft_line: str,
    *,
    max_tokens: int,
) -> tuple[str, int, int, int, int, bool]:
    """Return `(text, kept_front, kept_active_de, kept_retest_de, kept_unknown_de, lines_truncated)`."""
    header = _build_whole_field_header(**header_kwargs, max_tokens=max_tokens)
    sum_l = summary_line
    front_l = list(frontier_lines)
    act_de_l = list(active_de_lines)
    ret_de_l = list(retest_de_lines)
    unk_de_l = list(unknown_de_lines)
    comm_l = list(committed_lines)
    dr_l = draft_line
    truncated_items = False

    def _cur() -> str:
        return _render_frame_sections(header, sum_l, front_l, act_de_l, ret_de_l, unk_de_l, comm_l, dr_l)

    text = _cur()
    if estimate_tokens(text) <= max_tokens:
        return text, len(front_l), len(act_de_l), len(ret_de_l), len(unk_de_l), False

    if dr_l:
        dr_l = ""
        text = _cur()
    while comm_l and estimate_tokens(text) > max_tokens:
        comm_l.pop()
        text = _cur()
    while unk_de_l and estimate_tokens(text) > max_tokens:
        unk_de_l.pop()
        text = _cur()
    while ret_de_l and estimate_tokens(text) > max_tokens:
        ret_de_l.pop()
        text = _cur()
    if sum_l and estimate_tokens(text) > max_tokens:
        sum_l = (sum_l[:160].rstrip() + "...") if len(sum_l) > 163 else ""
        text = _cur()
        if sum_l and estimate_tokens(text) > max_tokens:
            sum_l = ""
            text = _cur()
    while len(act_de_l) > 1 and estimate_tokens(text) > max_tokens:
        act_de_l.pop()
        text = _cur()
    while len(front_l) > 1 and estimate_tokens(text) > max_tokens:
        front_l.pop()
        text = _cur()

    if estimate_tokens(text) > max_tokens:
        truncated_items = True
        act_de_l = [ln[:96].rstrip() + "..." if len(ln) > 99 else ln for ln in act_de_l]
        front_l = [ln[:96].rstrip() + "..." if len(ln) > 99 else ln for ln in front_l]
        text = _cur()

    if estimate_tokens(text) > max_tokens:
        act_de_l = []
        text = _cur()
    if estimate_tokens(text) > max_tokens:
        front_l = []
        text = _cur()
    if estimate_tokens(text) > max_tokens:
        header = _build_whole_field_header(
            project_label=header_kwargs["project_label"],
            max_tokens=max_tokens,
        )
        text = header + "\n"
    return text, len(front_l), len(act_de_l), len(ret_de_l), len(unk_de_l), truncated_items


def _compact_de_for_frame(item: dict, *, truncate_items: bool) -> dict:
    hyp = item["hypothesis"]
    ev = item["failure_evidence"]
    if truncate_items:
        hyp = (hyp[:72].rstrip() + "...") if len(hyp) > 75 else hyp
        ev = (ev[:72].rstrip() + "...") if len(ev) > 75 else ev
    return {
        "dead_end_id": item["dead_end_id"],
        "project": item["project"],
        "task_id": item["task_id"],
        "hypothesis": hyp,
        "failure_evidence": ev,
        "episode_id": item["episode_id"],
        "stored_status": item["stored_status"],
        "effective_status": item["effective_status"],
        "unblocked_by": item["unblocked_by"],
        "updated_at": item["updated_at"],
    }


def build_continuation_frame_ro(
    root: Path | str | None = None,
    *,
    project: str | None = None,
    cwd: Path | str | None = None,
    task_id: str | None = None,
    max_tokens: int = DEFAULT_MAX_CONTINUATION_TOKENS,
    now: str | None = None,
) -> dict:
    """Build deterministic, lock-free (`?mode=ro`) `ContinuationFrame` bounded to `max_tokens` (default 1,200)."""
    eff_max = _validate_max_tokens(max_tokens)
    explicit_proj = _clean_project_meta(project, field="project") if project is not None else None
    clean_task = _clean_id_token(task_id, field="task_id", max_len=128) if task_id is not None else None

    data_root = Path(root or store.default_data_root())
    edb = store.db_path(data_root)

    if not edb.is_file():
        text, _, _, _, _, _ = _enforce_token_budget_with_counts(
            {"project_label": explicit_proj or "uninitialized", "suffix_note": "(store not initialized)"},
            "",
            [],
            [],
            [],
            [],
            [],
            "",
            max_tokens=eff_max,
        )
        return {
            "db_exists": False,
            "project": explicit_proj,
            "task_id": clean_task,
            "checkpoint": None,
            "active_frontier": [],
            "active_dead_ends": [],
            "retest_needed_dead_ends": [],
            "unknown_dead_ends": [],
            "token_estimator": TOKEN_ESTIMATOR_ID,
            "token_estimate": estimate_tokens(text),
            "max_tokens": eff_max,
            "chars": len(text),
            "text": text,
        }

    eff_cwd = Path(cwd) if cwd is not None else Path.cwd()
    con = store._connect_ro(edb)
    try:
        with store._ro_snapshot(con):
            resolved_proj = explicit_proj if explicit_proj is not None else store.resolve_project(data_root, eff_cwd)
            if resolved_proj is None:
                text, _, _, _, _, _ = _enforce_token_budget_with_counts(
                    {"project_label": "unknown", "suffix_note": "(unregistered cwd)"},
                    "",
                    [],
                    [],
                    [],
                    [],
                    [],
                    "",
                    max_tokens=eff_max,
                )
                return {
                    "db_exists": True,
                    "project": None,
                    "task_id": clean_task,
                    "checkpoint": None,
                    "active_frontier": [],
                    "active_dead_ends": [],
                    "retest_needed_dead_ends": [],
                    "unknown_dead_ends": [],
                    "token_estimator": TOKEN_ESTIMATOR_ID,
                    "token_estimate": estimate_tokens(text),
                    "max_tokens": eff_max,
                    "chars": len(text),
                    "text": text,
                }

            cache = ANC.VerificationCache()
            closed_tasks = _closed_task_ids_for_project_ro(con, resolved_proj)
            latest_cp: dict | None = None
            eff_task_id = clean_task
            if store._has_table_ro(con, "fold_checkpoints"):
                if eff_task_id is not None:
                    if eff_task_id not in closed_tasks:
                        cp_row = con.execute(
                            "SELECT * FROM fold_checkpoints WHERE project = ? AND task_id = ? AND status = 'ACTIVE' "
                            "ORDER BY created_at DESC, fold_key DESC LIMIT 1",
                            (resolved_proj, eff_task_id),
                        ).fetchone()
                        if cp_row is not None:
                            latest_cp = dict(cp_row)
                else:
                    for cand_cp in con.execute(
                        "SELECT * FROM fold_checkpoints WHERE project = ? AND status = 'ACTIVE' "
                        "ORDER BY created_at DESC, fold_key DESC",
                        (resolved_proj,),
                    ).fetchall():
                        if cand_cp["task_id"] not in closed_tasks:
                            latest_cp = dict(cand_cp)
                            eff_task_id = latest_cp["task_id"]
                            break

            de_eval = evaluate_dead_ends_ro(
                con,
                project=resolved_proj,
                task_id=eff_task_id,
                cache=cache,
            )
            eval_res = invalidation.evaluate_active_entries_ro(
                con,
                project=resolved_proj,
                include_global_preferences=False,
                now=now,
            )
            valid_ids: set[str] = eval_res["valid_ids"]
            contested_ids = briefing._find_contested_ids_ro(con, valid_ids)
            valid_entries = [e for e in eval_res["entries"] if e["id"] in valid_ids]

            frontier: list[str] = []
            summary_line = ""
            draft_line = ""
            cp_meta: dict | None = None
            if latest_cp is not None:
                try:
                    frontier = list(json.loads(latest_cp.get("active_frontier_json") or "[]"))
                except json.JSONDecodeError:
                    frontier = []
                summary_line = (latest_cp.get("summary") or "").replace("\n", " ").strip()
                try:
                    prop_ids = list(json.loads(latest_cp.get("proposed_entry_ids_json") or "[]"))
                except json.JSONDecodeError:
                    prop_ids = []
                if prop_ids:
                    ph = ", ".join("?" for _ in prop_ids)
                    pending_drafts = [
                        r["id"]
                        for r in con.execute(
                            f"SELECT id FROM entries WHERE id IN ({ph}) AND state = 'draft' AND origin != 'external_doc' "
                            f"ORDER BY id ASC",
                            prop_ids,
                        ).fetchall()
                    ]
                    if pending_drafts:
                        draft_line = f"Pending Task Drafts ({len(pending_drafts)}): {', '.join(pending_drafts[:8])}"
                cp_meta = {
                    "fold_key": latest_cp["fold_key"],
                    "boundary_kind": latest_cp["boundary_kind"],
                    "episode_id": latest_cp["episode_id"],
                    "created_at": latest_cp["created_at"],
                }

            frontier_lines = [f"- {item}" for item in frontier]
            active_de_lines = [
                f"- [{de['dead_end_id']}] {de['hypothesis']} (failed: {de['failure_evidence'].replace(chr(10), ' ')[:180]})"
                for de in de_eval["active"]
            ]
            retest_de_lines = [
                f"- [{de['dead_end_id']}] {de['hypothesis']} "
                f"(changed: {', '.join(u['target'] for u in de['unblocked_by'][:3])})"
                for de in de_eval["retest_needed"]
            ]
            unknown_de_lines = []
            for de in de_eval["unknown"]:
                unver_summary = ", ".join(f"{u['target']}={u['reason']}" for u in de["unblocked_by"][:3])
                unknown_de_lines.append(f"- [{de['dead_end_id']}] {de['hypothesis']} (unverified: {unver_summary})")

            committed_lines: list[str] = []
            for ent in valid_entries:
                if ent["kind"] in ("state", "decision", "fact", "todo"):
                    prefix = f"{ent['kind']}:{ent['name']}" if ent["name"] else ent["kind"]
                    warning = " [contested]" if ent["id"] in contested_ids else ""
                    committed_lines.append(f"- [{prefix}]{warning} {ent['text']}")

            text, k_front, k_act_de, k_ret_de, k_unk_de, trunc_items = _enforce_token_budget_with_counts(
                {
                    "project_label": resolved_proj,
                    "task_id": eff_task_id,
                    "fold_key": cp_meta["fold_key"] if cp_meta else None,
                    "episode_id": cp_meta["episode_id"] if cp_meta else None,
                },
                summary_line,
                frontier_lines,
                active_de_lines,
                retest_de_lines,
                unknown_de_lines,
                committed_lines,
                draft_line,
                max_tokens=eff_max,
            )

            kept_frontiers = [
                ((f[:88].rstrip() + "...") if trunc_items and len(f) > 91 else f)
                for f in frontier[:k_front]
            ]
            kept_active_de = [_compact_de_for_frame(d, truncate_items=trunc_items) for d in de_eval["active"][:k_act_de]]
            kept_retest_de = [_compact_de_for_frame(d, truncate_items=trunc_items) for d in de_eval["retest_needed"][:k_ret_de]]
            kept_unknown_de = [_compact_de_for_frame(d, truncate_items=trunc_items) for d in de_eval["unknown"][:k_unk_de]]

            tok_est = estimate_tokens(text)
            return {
                "db_exists": True,
                "project": resolved_proj,
                "task_id": eff_task_id,
                "checkpoint": cp_meta if (k_front or k_act_de or k_ret_de or k_unk_de or "checkpoint=" in text) else None,
                "active_frontier": kept_frontiers,
                "active_dead_ends": kept_active_de,
                "retest_needed_dead_ends": kept_retest_de,
                "unknown_dead_ends": kept_unknown_de,
                "token_estimator": TOKEN_ESTIMATOR_ID,
                "token_estimate": tok_est,
                "max_tokens": eff_max,
                "chars": len(text),
                "text": text,
            }
    finally:
        con.close()


def resolve_task_folds(
    root: Path | str | None,
    *,
    project: str,
    task_id: str,
    status: str = "RESOLVED",
    now: str | None = None,
) -> dict:
    """Close (`RESOLVED` or `ARCHIVED`) all checkpoints and dead-ends for `(project, task_id)`."""
    if status not in ("RESOLVED", "ARCHIVED"):
        raise ES.EntryValidationError(f"resolve status must be 'RESOLVED' or 'ARCHIVED' (got {status!r})")
    data_root = Path(root or store.default_data_root())
    edb = store.db_path(data_root)
    if not edb.is_file():
        raise store.StoreError(f"entries.db is not initialized under {data_root}")
    clean_proj = _clean_project_meta(project, field="project")
    clean_task = _clean_id_token(task_id, field="task_id", max_len=128)
    ts_now = ES.normalize_utc(now) if now else ES.now_utc()

    with store.write_lock(data_root):
        con = store._connect_rw(edb)
        try:
            store._ensure_schema(con)
            con.execute("BEGIN IMMEDIATE")
            cur_cp = con.execute(
                "UPDATE fold_checkpoints SET status = ?, resolved_at = COALESCE(resolved_at, ?) "
                "WHERE project = ? AND task_id = ? AND status != ?",
                (status, ts_now, clean_proj, clean_task, status),
            )
            cur_de = con.execute(
                "UPDATE dead_ends SET status = ?, updated_at = ? "
                "WHERE project = ? AND task_id = ? AND status != ?",
                (status, ts_now, clean_proj, clean_task, status),
            )
            con.execute("COMMIT")
            return {
                "project": clean_proj,
                "task_id": clean_task,
                "status": status,
                "checkpoints_updated": cur_cp.rowcount,
                "dead_ends_updated": cur_de.rowcount,
            }
        except Exception:
            try:
                con.execute("ROLLBACK")
            except sqlite3.DatabaseError:
                pass
            raise
        finally:
            con.close()


def sync_dead_ends(
    root: Path | str | None,
    *,
    project: str | None = None,
    task_id: str | None = None,
    run: bool = False,
    now: str | None = None,
) -> dict:
    """Preview or persist (`run=True`) confirmed anchor-drift transitions (`ACTIVE` <-> `RETEST_NEEDED`).

    Temporary syntax/parse abstentions (`ANCHOR_UNKNOWN`) are intentionally NOT persisted as `RETEST_NEEDED`.
    """
    clean_proj = _clean_project_meta(project, field="project") if project is not None else None
    clean_task = _clean_id_token(task_id, field="task_id", max_len=128) if task_id is not None else None

    data_root = Path(root or store.default_data_root())
    edb = store.db_path(data_root)
    if not edb.is_file():
        return {"dry_run": not run, "db_exists": False, "transitions": []}
    ts_now = ES.normalize_utc(now) if now else ES.now_utc()

    def _compute_transitions(con: sqlite3.Connection) -> list[dict]:
        if not store._has_table_ro(con, "dead_ends"):
            return []
        if clean_proj is not None:
            proj_ids = [clean_proj]
        else:
            proj_ids = [
                r["project"]
                for r in con.execute(
                    "SELECT DISTINCT project FROM dead_ends WHERE status IN ('ACTIVE', 'RETEST_NEEDED') ORDER BY project ASC"
                ).fetchall()
            ]
        cache = ANC.VerificationCache()
        transitions: list[dict] = []
        for pid in proj_ids:
            ev = evaluate_dead_ends_ro(con, project=pid, task_id=clean_task, cache=cache)
            for item in ev["all"]:
                eff_st = item["effective_status"]
                if eff_st not in ("ACTIVE", "RETEST_NEEDED"):
                    # Do NOT persist temporary `ANCHOR_UNKNOWN` syntax/dialect abstentions as confirmed drift!
                    continue
                if item["stored_status"] != eff_st:
                    transitions.append(
                        {
                            "dead_end_id": item["dead_end_id"],
                            "project": item["project"],
                            "task_id": item["task_id"],
                            "from_status": item["stored_status"],
                            "to_status": eff_st,
                            "unblocked_by": item["unblocked_by"],
                        }
                    )
        return transitions

    if not run:
        con = store._connect_ro(edb)
        try:
            with store._ro_snapshot(con):
                trans = _compute_transitions(con)
                return {"dry_run": True, "db_exists": True, "transitions": trans}
        finally:
            con.close()

    with store.write_lock(data_root):
        con = store._connect_rw(edb)
        try:
            store._ensure_schema(con)
            con.execute("BEGIN IMMEDIATE")
            trans = _compute_transitions(con)
            for tr in trans:
                con.execute(
                    "UPDATE dead_ends SET status = ?, updated_at = ? WHERE dead_end_id = ? AND status = ?",
                    (tr["to_status"], ts_now, tr["dead_end_id"], tr["from_status"]),
                )
            con.execute("COMMIT")
            return {"dry_run": False, "db_exists": True, "transitions": trans}
        except Exception:
            try:
                con.execute("ROLLBACK")
            except sqlite3.DatabaseError:
                pass
            raise
        finally:
            con.close()


# ---------------------------------------------------------------------------
# Strict Export/Import Validation Helpers for `store._parse_export_lines`
# ---------------------------------------------------------------------------

def validate_imported_fold_checkpoint(rec: dict) -> dict:
    fold_key = _clean_id_token(rec.get("fold_key"), field="fold_checkpoint.fold_key", max_len=128)
    project = _clean_project_meta(rec.get("project"), field="fold_checkpoint.project")
    task_id = _clean_id_token(rec.get("task_id"), field="fold_checkpoint.task_id", max_len=128)
    boundary_kind = rec.get("boundary_kind")
    if boundary_kind not in BOUNDARY_KINDS:
        raise ES.EntryValidationError(f"invalid fold_checkpoint.boundary_kind: {boundary_kind!r}")
    payload_sha = rec.get("payload_sha256")
    if not isinstance(payload_sha, str) or not _SHA256_RE.match(payload_sha):
        raise ES.EntryValidationError(f"invalid fold_checkpoint.payload_sha256: {payload_sha!r}")
    ep_id = rec.get("episode_id")
    if not isinstance(ep_id, str) or not _EPISODE_ID_RE.match(ep_id):
        raise ES.EntryValidationError(f"invalid fold_checkpoint.episode_id: {ep_id!r}")
    agent_val = store._check_clean_imported_str(
        rec.get("agent", ""),
        field="fold_checkpoint.agent",
        redact_check=True,
        allow_newlines=False,
        allow_tabs=False,
    ).strip()
    if len(agent_val) > 64:
        raise ES.EntryValidationError("fold_checkpoint.agent exceeds 64 characters")
    sess_val = store._check_clean_imported_str(
        rec.get("session_id", ""),
        field="fold_checkpoint.session_id",
        redact_check=True,
        allow_newlines=False,
        allow_tabs=False,
    )
    if len(sess_val) > 128:
        raise ES.EntryValidationError("fold_checkpoint.session_id exceeds 128 characters")
    summary = store._check_clean_imported_str(
        rec.get("summary", ""), field="fold_checkpoint.summary", redact_check=True
    )
    if not summary.strip() or len(summary) > MAX_SUMMARY_CHARS:
        raise ES.EntryValidationError(f"fold_checkpoint.summary must be 1..{MAX_SUMMARY_CHARS} characters")

    af_raw = store._check_clean_imported_str(
        rec.get("active_frontier_json", "[]"),
        field="fold_checkpoint.active_frontier_json",
        redact_check=True,
        allow_newlines=False,
        allow_tabs=False,
    )
    try:
        af_list = json.loads(af_raw)
    except json.JSONDecodeError as exc:
        raise ES.EntryValidationError("invalid fold_checkpoint.active_frontier_json") from exc
    if (
        not isinstance(af_list, list)
        or len(af_list) > MAX_FRONTIER_ITEMS
        or not all(isinstance(x, str) and 0 < len(x.strip()) <= MAX_FRONTIER_ITEM_CHARS for x in af_list)
    ):
        raise ES.EntryValidationError("invalid fold_checkpoint.active_frontier_json items")
    store._validate_decoded_json_strings(af_list, path="fold_checkpoint.active_frontier_json")
    if af_raw != _canonical_json(af_list):
        raise ES.EntryValidationError("non-canonical fold_checkpoint.active_frontier_json")

    prop_raw = store._check_clean_imported_str(
        rec.get("proposed_entry_ids_json", "[]"),
        field="fold_checkpoint.proposed_entry_ids_json",
        allow_newlines=False,
        allow_tabs=False,
    )
    try:
        prop_list = json.loads(prop_raw)
    except json.JSONDecodeError as exc:
        raise ES.EntryValidationError("invalid fold_checkpoint.proposed_entry_ids_json") from exc
    if (
        not isinstance(prop_list, list)
        or len(prop_list) > 20
        or not all(isinstance(x, str) and bool(ES._ENTRY_ID_RE.match(x)) for x in prop_list)
    ):
        raise ES.EntryValidationError("invalid fold_checkpoint.proposed_entry_ids_json items")
    if prop_raw != _canonical_json(prop_list):
        raise ES.EntryValidationError("non-canonical fold_checkpoint.proposed_entry_ids_json")

    de_raw = store._check_clean_imported_str(
        rec.get("dead_end_ids_json", "[]"),
        field="fold_checkpoint.dead_end_ids_json",
        allow_newlines=False,
        allow_tabs=False,
    )
    try:
        de_list = json.loads(de_raw)
    except json.JSONDecodeError as exc:
        raise ES.EntryValidationError("invalid fold_checkpoint.dead_end_ids_json") from exc
    if (
        not isinstance(de_list, list)
        or len(de_list) > MAX_DEAD_ENDS_PER_FOLD
        or not all(isinstance(x, str) and bool(_DEAD_END_ID_RE.match(x)) for x in de_list)
    ):
        raise ES.EntryValidationError("invalid fold_checkpoint.dead_end_ids_json items")
    if de_raw != _canonical_json(de_list):
        raise ES.EntryValidationError("non-canonical fold_checkpoint.dead_end_ids_json")

    status = rec.get("status")
    if status not in CHECKPOINT_STATUSES:
        raise ES.EntryValidationError(f"invalid fold_checkpoint.status: {status!r}")
    created_at = ES.normalize_utc(rec.get("created_at", ""))
    res_raw = rec.get("resolved_at")
    if status == "ACTIVE":
        if res_raw is not None:
            raise ES.EntryValidationError("ACTIVE fold_checkpoint must have null resolved_at")
        resolved_at = None
    else:
        if res_raw is None:
            raise ES.EntryValidationError(f"{status} fold_checkpoint requires resolved_at")
        resolved_at = ES.normalize_utc(res_raw)

    return {
        "fold_key": fold_key,
        "project": project,
        "task_id": task_id,
        "boundary_kind": boundary_kind,
        "payload_sha256": payload_sha,
        "episode_id": ep_id,
        "agent": agent_val,
        "session_id": sess_val,
        "summary": summary,
        "active_frontier_json": af_raw,
        "proposed_entry_ids_json": prop_raw,
        "dead_end_ids_json": de_raw,
        "status": status,
        "created_at": created_at,
        "resolved_at": resolved_at,
    }


def _validate_anchor_item_for_import(item: object, *, field_prefix: str) -> dict:
    if not isinstance(item, dict):
        raise ES.EntryValidationError(f"{field_prefix} must be an object")
    kind = item.get("anchor_kind")
    if kind not in ES.ANCHOR_KINDS:
        raise ES.EntryValidationError(f"invalid {field_prefix}.anchor_kind: {kind!r}")
    rel_path = ES.validate_rel_path(item.get("rel_path"))
    # Note: `repo_root` is a filesystem path (e.g. `/Users/<owner>/Workspace/...` on macOS), so validate
    # strictly with path constraints rather than free-text `redact_check` which replaces `/Users/<owner>/`.
    repo_root = store._check_clean_imported_str(
        item.get("repo_root", ""),
        field=f"{field_prefix}.repo_root",
        redact_check=False,
        allow_newlines=False,
        allow_tabs=False,
    ).strip()
    if not repo_root or store._is_unc_or_traversal_path(repo_root):
        raise ES.EntryValidationError(f"invalid {field_prefix}.repo_root: {repo_root!r}")
    sel_json = store._check_clean_imported_str(
        item.get("selector_json", "[]"),
        field=f"{field_prefix}.selector_json",
        redact_check=True,
        allow_newlines=False,
        allow_tabs=False,
    )
    try:
        decoded_sel = json.loads(sel_json)
    except json.JSONDecodeError as exc:
        raise ES.EntryValidationError(f"invalid {field_prefix}.selector_json") from exc
    if not isinstance(decoded_sel, list):
        raise ES.EntryValidationError(f"{field_prefix}.selector_json must encode an array")
    _, norm_sel_json = ANC.normalize_selector(decoded_sel, anchor_kind=kind)
    if sel_json != norm_sel_json:
        raise ES.EntryValidationError(f"non-canonical {field_prefix}.selector_json")
    commit_sha = item.get("commit_sha", "")
    if not isinstance(commit_sha, str) or (commit_sha and not ES._COMMIT_SHA_RE.match(commit_sha)):
        raise ES.EntryValidationError(f"invalid {field_prefix}.commit_sha: {commit_sha!r}")
    anchor_hash = store._check_clean_imported_str(
        item.get("anchor_hash", ""), field=f"{field_prefix}.anchor_hash", allow_newlines=False, allow_tabs=False
    )
    file_sha256 = store._check_clean_imported_str(
        item.get("file_sha256", ""), field=f"{field_prefix}.file_sha256", allow_newlines=False, allow_tabs=False
    )
    sig_hash = store._check_clean_imported_str(
        item.get("sig_hash", ""), field=f"{field_prefix}.sig_hash", allow_newlines=False, allow_tabs=False
    )
    body_hash = store._check_clean_imported_str(
        item.get("body_hash", ""), field=f"{field_prefix}.body_hash", allow_newlines=False, allow_tabs=False
    )
    analyzer_id = store._check_clean_imported_str(
        item.get("analyzer_id", ""), field=f"{field_prefix}.analyzer_id", allow_newlines=False, allow_tabs=False
    ).strip()
    analyzer_version = store._check_clean_imported_str(
        item.get("analyzer_version", ""),
        field=f"{field_prefix}.analyzer_version",
        allow_newlines=False,
        allow_tabs=False,
    ).strip()
    signature_json = store._check_clean_imported_str(
        item.get("signature_json", ""),
        field=f"{field_prefix}.signature_json",
        redact_check=True,
        allow_newlines=False,
        allow_tabs=False,
    )
    if kind == "path_exists":
        if any((anchor_hash, file_sha256, sig_hash, body_hash)):
            raise ES.EntryValidationError(f"path_exists {field_prefix} hashes must be empty")
    elif kind == "file_blob":
        if not store._ANCHOR_HASH_RE.match(anchor_hash):
            raise ES.EntryValidationError(f"invalid file_blob {field_prefix}.anchor_hash")
        if file_sha256 and not store._SHA256_HEX_RE.match(file_sha256):
            raise ES.EntryValidationError(f"invalid file_blob {field_prefix}.file_sha256")
    else:
        if not store._ANCHOR_HASH_RE.match(anchor_hash):
            raise ES.EntryValidationError(f"invalid structural {field_prefix}.anchor_hash")
        if not analyzer_id or not analyzer_version:
            raise ES.EntryValidationError(f"structural {field_prefix} requires analyzer_id and analyzer_version")
        if not (
            store._SHA256_HEX_RE.match(file_sha256)
            and store._SHA256_HEX_RE.match(sig_hash)
            and store._SHA256_HEX_RE.match(body_hash)
        ):
            raise ES.EntryValidationError(f"structural {field_prefix} requires 64-hex digests")
        if signature_json:
            if len(signature_json) > ANC.MAX_SIGNATURE_JSON_CHARS:
                raise ES.EntryValidationError(f"{field_prefix}.signature_json exceeds length limit")
            try:
                sig_obj = json.loads(signature_json, object_pairs_hook=store._reject_duplicate_json_keys)
            except json.JSONDecodeError as exc:
                raise ES.EntryValidationError(f"invalid {field_prefix}.signature_json") from exc
            if not isinstance(sig_obj, dict):
                raise ES.EntryValidationError(f"{field_prefix}.signature_json must encode a JSON object")
            store._validate_decoded_json_strings(sig_obj, path=f"{field_prefix}.signature_json")
    verified_at = ES.normalize_utc(item.get("verified_at", ""))
    return _canonicalize_resolved_anchor_for_storage(
        {
            "anchor_hash": anchor_hash,
            "anchor_kind": kind,
            "analyzer_id": analyzer_id,
            "analyzer_version": analyzer_version,
            "body_hash": body_hash,
            "commit_sha": commit_sha.lower() if commit_sha else "",
            "file_sha256": file_sha256,
            "rel_path": rel_path,
            "repo_root": repo_root,
            "selector_json": norm_sel_json,
            "sig_hash": sig_hash,
            "signature_json": signature_json,
            "verified_at": verified_at,
        }
    )


def validate_imported_dead_end(rec: dict) -> dict:
    de_id = rec.get("dead_end_id")
    if not isinstance(de_id, str) or not _DEAD_END_ID_RE.match(de_id):
        raise ES.EntryValidationError(f"invalid dead_end.dead_end_id: {de_id!r}")
    project = _clean_project_meta(rec.get("project"), field="dead_end.project")
    task_id = _clean_id_token(rec.get("task_id"), field="dead_end.task_id", max_len=128)
    hypothesis = store._check_clean_imported_str(
        rec.get("hypothesis"),
        field="dead_end.hypothesis",
        redact_check=True,
        allow_newlines=False,
        allow_tabs=False,
    ).strip()
    if not hypothesis or len(hypothesis) > MAX_HYPOTHESIS_CHARS:
        raise ES.EntryValidationError(f"dead_end.hypothesis must be 1..{MAX_HYPOTHESIS_CHARS} characters")
    expected_hkey = normalize_hypothesis_key(hypothesis)
    raw_hkey = rec.get("hypothesis_key")
    if raw_hkey != expected_hkey:
        raise ES.EntryValidationError(f"dead_end.hypothesis_key mismatch: expected {expected_hkey!r}")
    expected_id = compute_dead_end_id(project, task_id, expected_hkey)
    if de_id != expected_id:
        raise ES.EntryValidationError(f"dead_end_id mismatch for {de_id!r}: expected {expected_id!r}")

    failure_ev = store._check_clean_imported_str(
        rec.get("failure_evidence"),
        field="dead_end.failure_evidence",
        redact_check=True,
    ).strip()
    if not failure_ev or len(failure_ev) > MAX_FAILURE_EVIDENCE_CHARS:
        raise ES.EntryValidationError(f"dead_end.failure_evidence must be 1..{MAX_FAILURE_EVIDENCE_CHARS} characters")

    ep_id = rec.get("episode_id", "")
    if not isinstance(ep_id, str) or (ep_id != "" and not _EPISODE_ID_RE.match(ep_id)):
        raise ES.EntryValidationError(f"invalid dead_end.episode_id: {ep_id!r}")
    agent_val = store._check_clean_imported_str(
        rec.get("agent", ""),
        field="dead_end.agent",
        redact_check=True,
        allow_newlines=False,
        allow_tabs=False,
    ).strip()
    if len(agent_val) > 64:
        raise ES.EntryValidationError("dead_end.agent exceeds 64 characters")
    sess_val = store._check_clean_imported_str(
        rec.get("session_id", ""),
        field="dead_end.session_id",
        redact_check=True,
        allow_newlines=False,
        allow_tabs=False,
    )
    if len(sess_val) > 128:
        raise ES.EntryValidationError("dead_end.session_id exceeds 128 characters")
    origin = rec.get("origin")
    if origin not in ("tool_verified", "agent_inferred"):
        raise ES.EntryValidationError(f"invalid dead_end.origin: {origin!r}")
    status = rec.get("status")
    if status not in DEAD_END_STATUSES:
        raise ES.EntryValidationError(f"invalid dead_end.status: {status!r}")

    # Do NOT run free-text `redact_check=True` on raw `anchors_json` (which contains real macOS `/Users/<owner>/...`
    # `repo_root` paths); validate each anchor field individually in `_validate_anchor_item_for_import`.
    anc_raw = store._check_clean_imported_str(
        rec.get("anchors_json"),
        field="dead_end.anchors_json",
        redact_check=False,
        allow_newlines=False,
        allow_tabs=False,
    )
    try:
        anc_list = json.loads(anc_raw, object_pairs_hook=store._reject_duplicate_json_keys)
    except json.JSONDecodeError as exc:
        raise ES.EntryValidationError("invalid dead_end.anchors_json") from exc
    if not isinstance(anc_list, list) or not (1 <= len(anc_list) <= MAX_DEAD_END_ANCHORS):
        raise ES.EntryValidationError(f"dead_end.anchors_json must encode 1..{MAX_DEAD_END_ANCHORS} anchors")

    canon_checked: list[dict] = []
    seen_pks: set[tuple[str, str, str, str]] = set()
    for idx, item in enumerate(anc_list):
        checked = _validate_anchor_item_for_import(item, field_prefix=f"dead_end.anchors_json[{idx}]")
        pk = (store.normalize_path(checked["repo_root"]), checked["rel_path"].casefold(), checked["anchor_kind"], checked["selector_json"])
        if pk in seen_pks:
            raise ES.EntryValidationError("duplicate anchor in dead_end.anchors_json")
        seen_pks.add(pk)
        canon_checked.append(checked)

    canon_sorted = _sort_canonical_anchors(canon_checked)
    if anc_raw != _canonical_json(canon_sorted):
        raise ES.EntryValidationError("non-canonical dead_end.anchors_json")

    created_at = ES.normalize_utc(rec.get("created_at", ""))
    updated_at = ES.normalize_utc(rec.get("updated_at", ""))
    return {
        "dead_end_id": de_id,
        "project": project,
        "task_id": task_id,
        "hypothesis_key": expected_hkey,
        "hypothesis": hypothesis,
        "failure_evidence": failure_ev,
        "episode_id": ep_id,
        "agent": agent_val,
        "session_id": sess_val,
        "origin": origin,
        "status": status,
        "anchors_json": anc_raw,
        "created_at": created_at,
        "updated_at": updated_at,
    }


def validate_imported_fold_episode(rec: dict) -> dict:
    ep_id = rec.get("episode_id")
    if not isinstance(ep_id, str) or not _EPISODE_ID_RE.match(ep_id):
        raise ES.EntryValidationError(f"invalid fold_episode.episode_id: {ep_id!r}")
    project = _clean_project_meta(rec.get("project"), field="fold_episode.project")
    task_id = _clean_id_token(rec.get("task_id"), field="fold_episode.task_id", max_len=128)
    boundary_kind = rec.get("boundary_kind")
    if boundary_kind not in BOUNDARY_KINDS:
        raise ES.EntryValidationError(f"invalid fold_episode.boundary_kind: {boundary_kind!r}")
    agent_val = store._check_clean_imported_str(
        rec.get("agent", ""),
        field="fold_episode.agent",
        redact_check=True,
        allow_newlines=False,
        allow_tabs=False,
    ).strip()
    if len(agent_val) > 64:
        raise ES.EntryValidationError("fold_episode.agent exceeds 64 characters")
    sess_val = store._check_clean_imported_str(
        rec.get("session_id", ""),
        field="fold_episode.session_id",
        redact_check=True,
        allow_newlines=False,
        allow_tabs=False,
    )
    if len(sess_val) > 128:
        raise ES.EntryValidationError("fold_episode.session_id exceeds 128 characters")
    summary = store._check_clean_imported_str(
        rec.get("summary", ""),
        field="fold_episode.summary",
        redact_check=True,
    )
    if not summary.strip() or len(summary) > MAX_SUMMARY_CHARS:
        raise ES.EntryValidationError(f"fold_episode.summary must be 1..{MAX_SUMMARY_CHARS} characters")
    raw_body = store._check_clean_imported_str(
        rec.get("raw_body", ""),
        field="fold_episode.raw_body",
        redact_check=True,
    )
    if not raw_body.strip() or len(raw_body) > MAX_EPISODE_BODY_CHARS:
        raise ES.EntryValidationError(f"fold_episode.raw_body must be 1..{MAX_EPISODE_BODY_CHARS} characters")

    expected_ep_id, expected_sha = compute_episode_id(project, task_id, boundary_kind, summary, raw_body)
    if rec.get("content_sha256") != expected_sha:
        raise ES.EntryValidationError("fold_episode.content_sha256 mismatch")

    snap_raw = store._check_clean_imported_str(
        rec.get("anchor_snapshot_json", "{}"),
        field="fold_episode.anchor_snapshot_json",
        redact_check=False,
        allow_newlines=False,
        allow_tabs=False,
    )
    try:
        snap_obj = json.loads(snap_raw, object_pairs_hook=store._reject_duplicate_json_keys)
    except json.JSONDecodeError as exc:
        raise ES.EntryValidationError("invalid fold_episode.anchor_snapshot_json") from exc
    if not isinstance(snap_obj, dict):
        raise ES.EntryValidationError("fold_episode.anchor_snapshot_json must encode an object")
    versioned = snap_obj.get("version") == 2
    if versioned:
        fold_key = _clean_id_token(snap_obj.get("fold_key"), field="fold_episode.fold_key")
        expected_ep_id = _fold_episode_id(fold_key)
        digest = snap_obj.get("payload_sha256")
        if not isinstance(digest, str) or not _SHA256_RE.fullmatch(digest):
            raise ES.EntryValidationError("invalid fold_episode.payload_sha256")
        groups = snap_obj.get("candidate_anchors")
        if not isinstance(groups, list) or len(groups) > MAX_CANDIDATES_PER_FOLD:
            raise ES.EntryValidationError("invalid fold_episode.candidate_anchors")
        candidates = []
        for idx, group in enumerate(groups):
            if not isinstance(group, list):
                raise ES.EntryValidationError("invalid candidate anchor group")
            checked = [
                _validate_anchor_item_for_import(a, field_prefix=f"fold_episode.candidate_anchors[{idx}][{i}]")
                for i, a in enumerate(group)
            ]
            candidates.append(_sort_canonical_anchors(store._dedup_resolved_anchors(checked)))
        snap_obj = snap_obj.get("dead_ends")
    if ep_id != expected_ep_id:
        raise ES.EntryValidationError(
            f"fold_episode.episode_id mismatch for {ep_id!r}: expected {expected_ep_id!r}"
        )
    if not isinstance(snap_obj, dict) or len(snap_obj) > MAX_DEAD_ENDS_PER_FOLD:
        raise ES.EntryValidationError("fold_episode.anchor_snapshot_json must encode a bounded mapping")
    canon_snap: dict = {}
    for hkey, alist in snap_obj.items():
        if not isinstance(hkey, str) or not hkey or redact.redact(hkey) != hkey:
            raise ES.EntryValidationError("invalid hypothesis key in fold_episode.anchor_snapshot_json")
        if not isinstance(alist, list) or not (1 <= len(alist) <= MAX_DEAD_END_ANCHORS):
            raise ES.EntryValidationError("invalid anchor list in fold_episode.anchor_snapshot_json")
        checked_items = [
            _validate_anchor_item_for_import(item, field_prefix=f"fold_episode.anchor_snapshot_json[{hkey!r}][{i}]")
            for i, item in enumerate(alist)
        ]
        canon_snap[hkey] = _sort_canonical_anchors(checked_items)
    if versioned:
        canon_snap = {
            "version": 2,
            "fold_key": fold_key,
            "payload_sha256": digest,
            "candidate_anchors": candidates,
            "dead_ends": canon_snap,
        }
    if snap_raw != _canonical_json(canon_snap):
        raise ES.EntryValidationError("non-canonical fold_episode.anchor_snapshot_json")

    created_at = ES.normalize_utc(rec.get("created_at", ""))
    return {
        "episode_id": ep_id,
        "project": project,
        "task_id": task_id,
        "agent": agent_val,
        "session_id": sess_val,
        "boundary_kind": boundary_kind,
        "summary": summary,
        "raw_body": raw_body,
        "content_sha256": expected_sha,
        "created_at": created_at,
        "anchor_snapshot_json": snap_raw,
    }
