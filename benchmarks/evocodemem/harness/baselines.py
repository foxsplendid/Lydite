# -*- coding: utf-8 -*-
"""Longitudinal Lydite kernel driver & paired Stage-T memory context builder."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import math
from pathlib import Path
import re
from typing import Any, Mapping, Sequence

from harness import ensure_lydite_importable
from harness.schema import DISABLED_GATES, READER_CONDITIONS, AnchorProbeExpectation, MemoryEvent, StageSpec

ensure_lydite_importable()

from lydite import anchors as ANC  # noqa: E402
from lydite import compilation, folding, gc, invalidation, review, store, transcripts  # noqa: E402

DEFAULT_MAX_WORKING_TOKENS = 1200
LITE_READER_MAX_WORKING_TOKENS = 220
PORTABLE_REPO_PLACEHOLDER = "$EVOCODEMEM_REPO_ROOT"


@dataclass(frozen=True)
class RawTranscriptTurn:
    """One chronological session/debugging transcript segment accumulated across stages 1..t."""

    stage_index: int
    session_id: str
    origin: str
    title: str
    body: str


@dataclass(frozen=True)
class FrozenCognitiveAsset:
    """Immutable SHA-256-verified Stage-(T-1) Lydite export bundle + portable relocatable digest."""

    jsonl_path: Path
    raw_sha256_hex: str
    portable_sha256_hex: str
    portable_jsonl_text: str
    runner_key: bytes | None
    compiled_skills: Mapping[str, str]
    raw_history: tuple[RawTranscriptTurn, ...]
    session_rows: tuple[tuple[str, str, str, str, str, str, str, str, str], ...]


def deterministic_benchmark_runner_key(project_id: str) -> bytes:
    """Derive a deterministic 32-byte HMAC key for reproducible benchmark snapshot digests."""
    return hashlib.sha256(f"evocodemem-runner-v1:{project_id}".encode("utf-8")).digest()


def count_working_tokens(text: str) -> int:
    """Use Lydite's deterministic conservative tokenizer (`lydite-conservative-v1`)."""
    if not text:
        return 0
    return int(folding.estimate_tokens(text))


def validate_token_budget_arg(max_tokens: int) -> int:
    if isinstance(max_tokens, bool) or not isinstance(max_tokens, int) or not (64 <= max_tokens <= 4000):
        raise ValueError(f"max_tokens must be an integer between 64 and 4000 (got {max_tokens!r})")
    return max_tokens


def pack_lines_to_token_budget(lines: Sequence[str], max_tokens: int) -> str:
    """Deterministically pack lines in priority order without dropping later short lines on one long line."""
    if max_tokens <= 0 or not lines:
        return ""
    kept: list[str] = []
    for raw_ln in lines:
        if not raw_ln:
            continue
        candidate = "\n".join([*kept, raw_ln]) if kept else raw_ln
        if count_working_tokens(candidate) <= max_tokens:
            kept.append(raw_ln)
            continue

        # Try fitting a meaningful truncated prefix of raw_ln; if even 4 words cannot fit, continue
        # scanning subsequent shorter lines rather than breaking early (L-01).
        words = raw_ln.split()
        partial: list[str] = []
        for w in words:
            trial_ln = " ".join([*partial, w]) + " ..."
            trial_doc = "\n".join([*kept, trial_ln]) if kept else trial_ln
            if count_working_tokens(trial_doc) <= max_tokens:
                partial.append(w)
            else:
                break
        if len(partial) >= 4:
            kept.append(" ".join(partial) + " ...")

    out = "\n".join(kept)
    while out and count_working_tokens(out) > max_tokens:
        out = out[:-16].rstrip()
    return out


def _resolve_anchors_for_repo(
    raw_anchors: Sequence[Mapping[str, Any]],
    repo_dir: Path,
    *,
    verified_at: str | None = None,
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for anc in raw_anchors:
        item = dict(anc)
        item["repo_root"] = str(repo_dir)
        if verified_at and "verified_at" not in item:
            item["verified_at"] = verified_at
        out.append(item)
    return out


def _resolve_links_from_aliases(
    raw_links: Sequence[Mapping[str, str]],
    alias_to_entry_id: Mapping[str, str],
) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    for lk in raw_links:
        target_alias = lk.get("to_alias", "")
        to_id = alias_to_entry_id[target_alias] if target_alias else lk["to_id"]
        out.append({"to_id": to_id, "rel_type": lk["rel_type"]})
    return out


def apply_memory_event(
    *,
    lyd_home: Path,
    repo_dir: Path,
    project_id: str,
    stage_index: int,
    stage_timestamp: str,
    event: MemoryEvent,
    alias_to_entry_id: dict[str, str],
    compiled_skills: dict[str, str],
    raw_history: list[RawTranscriptTurn],
) -> None:
    """Execute one longitudinal cognitive memory operation against the live Lydite SQLite kernel."""
    p = dict(event.payload)
    kind = event.event_kind
    ts = str(p.get("timestamp", stage_timestamp))

    if kind == "raw_transcript":
        turn = RawTranscriptTurn(
            stage_index=stage_index,
            session_id=str(p["session_id"]),
            origin=str(p.get("origin", "agent_session")),
            title=str(p.get("title", f"Stage {stage_index} session")),
            body=str(p["body"]),
        )
        raw_history.append(turn)
        if store.db_path(lyd_home).is_file():
            tcon = store._connect_rw(transcripts.transcripts_db_path(lyd_home))
            try:
                transcripts.ensure_transcripts_schema(tcon)
                assistant_body = str(p.get("assistant_body", "Recorded stage trace."))
                c_sha = hashlib.sha256(f"{turn.title}\0{turn.body}\0{assistant_body}".encode("utf-8")).hexdigest()
                tcon.execute(
                    "INSERT OR REPLACE INTO sessions("
                    "agent, session_id, project, title, user_body, assistant_body, session_at, captured_at, content_sha256"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        str(p.get("agent", "codex")),
                        turn.session_id,
                        project_id,
                        turn.title,
                        turn.body,
                        assistant_body,
                        ts,
                        ts,
                        c_sha,
                    ),
                )
                tcon.commit()
            finally:
                tcon.close()
        return

    if kind == "propose_confirm":
        entry_spec = dict(p["entry"])
        entry_spec["project"] = project_id
        entry_spec.setdefault("recorded_at", ts)
        entry_spec.setdefault("valid_from", ts)
        if "anchors" in entry_spec:
            entry_spec["anchors"] = _resolve_anchors_for_repo(entry_spec["anchors"], repo_dir)
        if "links" in entry_spec:
            entry_spec["links"] = _resolve_links_from_aliases(entry_spec["links"], alias_to_entry_id)
        res = store.propose_entry(
            lyd_home,
            entry_spec,
            agent=str(p.get("agent", "codex")),
            session=str(p.get("session", f"sess-s{stage_index}")),
        )
        store.transition_state(
            lyd_home,
            res["id"],
            "confirmed",
            reviewer="benchmark_owner",
            timestamp=ts,
        )
        if event.alias:
            alias_to_entry_id[event.alias] = res["id"]
        return

    if kind == "propose_unreviewed_or_dos":
        entry_spec = dict(p["entry"])
        entry_spec["project"] = project_id
        entry_spec.setdefault("recorded_at", ts)
        entry_spec.setdefault("valid_from", ts)
        if "anchors" in entry_spec:
            entry_spec["anchors"] = _resolve_anchors_for_repo(entry_spec["anchors"], repo_dir)
        if "links" in entry_spec:
            entry_spec["links"] = _resolve_links_from_aliases(entry_spec["links"], alias_to_entry_id)
        res = store.propose_entry(
            lyd_home,
            entry_spec,
            agent=str(p.get("agent", "external-scraper")),
            session=str(p.get("session", f"sess-ext-s{stage_index}")),
        )
        if p.get("confirm", False) and res.get("state") == "draft":
            store.transition_state(
                lyd_home,
                res["id"],
                "confirmed",
                reviewer="benchmark_owner",
                timestamp=ts,
            )
        if event.alias:
            alias_to_entry_id[event.alias] = res["id"]
        return

    if kind == "fold_episode":
        raw_fp = dict(p["fold_payload"])
        b_kind = str(raw_fp.get("boundary_kind", "surprise_spike"))
        if b_kind == "surprise_failure":
            b_kind = "surprise_spike"
        cand_in = raw_fp.get("candidate_entries", raw_fp.get("verified_deltas", ()))
        candidate_entries = []
        for vd in cand_in:
            vd_copy = dict(vd)
            vd_copy.setdefault("recorded_at", ts)
            vd_copy.setdefault("valid_from", ts)
            # A single registered root lets the kernel resolve relative anchors
            # without embedding an ephemeral checkout path in the fold request digest.
            candidate_entries.append(vd_copy)

        de_in = raw_fp.get("dead_ends", raw_fp.get("falsified_hypotheses", ()))
        dead_ends = []
        for fh in de_in:
            fh_copy: dict[str, Any] = {
                "hypothesis": fh["hypothesis"],
                "failure_evidence": fh["failure_evidence"],
                "anchors": list(fh.get("anchors", ())),
            }
            if "origin" in fh:
                fh_copy["origin"] = fh["origin"]
            dead_ends.append(fh_copy)

        fold_req = {
            "fold_key": raw_fp["fold_key"],
            "project": project_id,
            "task_id": raw_fp["task_id"],
            "boundary_kind": b_kind,
            "summary": raw_fp["summary"],
            "raw_episode": raw_fp.get("raw_episode", raw_fp.get("episode_raw_text", "")),
            "active_frontier": list(raw_fp.get("active_frontier", ())),
            "candidate_entries": candidate_entries,
            "dead_ends": dead_ends,
        }

        f_out = folding.fold_context(
            lyd_home,
            fold_req,
            agent=str(p.get("agent", "codex")),
            session=str(p.get("session", f"sess-fold-s{stage_index}")),
            now=ts,
        )
        if p.get("confirm_proposed_deltas", False):
            for prop_id in f_out.get("proposed_entry_ids", ()):
                ent = store.get_entry(lyd_home, prop_id)
                if ent is not None and ent["state"] == "draft":
                    store.transition_state(
                        lyd_home,
                        prop_id,
                        "confirmed",
                        reviewer="benchmark_owner",
                        timestamp=ts,
                    )
        return

    if kind == "revalidate_entry":
        target_id = alias_to_entry_id[str(p["target_alias"])]
        invalidation.scan_and_mark_stale(lyd_home, project=project_id, run=True, now=ts)
        cur_ent = store.get_entry(lyd_home, target_id)
        if cur_ent is not None and cur_ent["state"] == "stale":
            review.apply_review_actions(
                lyd_home,
                revalidate=[target_id],
                reviewer="benchmark_owner",
            )
        return

    if kind == "supersede_entry":
        old_id = alias_to_entry_id[str(p["old_alias"])]
        new_spec = dict(p["new_entry"])
        new_spec["project"] = project_id
        new_spec.setdefault("recorded_at", ts)
        new_spec.setdefault("valid_from", ts)
        if "anchors" in new_spec:
            new_spec["anchors"] = _resolve_anchors_for_repo(new_spec["anchors"], repo_dir)
        links = list(_resolve_links_from_aliases(new_spec.get("links", ()), alias_to_entry_id))
        links.append({"to_id": old_id, "rel_type": "supersedes"})
        new_spec["links"] = links
        res = store.propose_entry(
            lyd_home,
            new_spec,
            agent=str(p.get("agent", "codex")),
            session=str(p.get("session", f"sess-sup-s{stage_index}")),
        )
        review.apply_review_actions(
            lyd_home,
            confirm=[res["id"]],
            reviewer="benchmark_owner",
        )
        if event.alias:
            alias_to_entry_id[event.alias] = res["id"]
        return

    if kind == "verify_procedure":
        proc_id = alias_to_entry_id[str(p["target_alias"])]
        v_res = compilation.verify_procedure_execution(
            lyd_home,
            proc_id,
            task_id=str(p["task_id"]),
            episode_root=str(p["episode_root"]),
            check_cmd=p.get("check_cmd"),
            now=ts,
        )
        if not v_res["passed"]:
            raise RuntimeError(
                f"verify_procedure failed on {event.alias or p['target_alias']} (exit={v_res['exit_code']}): {v_res['stderr_tail']}"
            )
        return

    if kind == "compile_skill":
        proc_id = alias_to_entry_id[str(p["target_alias"])]
        out_dir = lyd_home / "compiled_skills" / str(p["skill_slug"])
        c_res = compilation.compile_verified_skill(
            lyd_home,
            proc_id,
            out_dir,
            min_episodes=int(p.get("min_episodes", 2)),
            slots=p.get("slots"),
            name=str(p["skill_slug"]),
            force=True,
            now=ts,
        )
        md_body = Path(c_res["out_file"]).read_text(encoding="utf-8")
        # Use the simulated stage clock for reproducible portable skill files.
        compiled_skills[str(p["skill_slug"])] = re.sub(r"verified \d{4}-[0-9T:.Z-]+", f"verified {ts}", md_body)
        return

    if kind == "archive_rejected_gc":
        target_id = alias_to_entry_id[str(p["target_alias"])]
        archive_state = str(p.get("final_state", "rejected"))
        store.transition_state(
            lyd_home,
            target_id,
            archive_state,
            timestamp="2020-01-01T00:00:00.000000Z",
        )
        gc.run_gc(lyd_home, age_days=30, now=ts, run=True)
        return

    raise ValueError(f"unsupported MemoryEvent kind: {kind!r}")


def evaluate_anchor_probes_ro(
    *,
    lyd_home: Path,
    repo_dir: Path,
    alias_to_entry_id: Mapping[str, str],
    probes: Sequence[AnchorProbeExpectation],
) -> list[dict[str, Any]]:
    """Evaluate ground-truth four-valued structural reconsolidation probes in lock-free `?mode=ro`."""
    if not probes:
        return []
    db = store.db_path(lyd_home)
    cache = ANC.VerificationCache()
    results: list[dict[str, Any]] = []

    con = store._connect_ro(db)
    try:
        with store._ro_snapshot(con):
            reg_roots: list[str] = []
            for pr in con.execute("SELECT repo_roots_json FROM projects").fetchall():
                reg_roots.extend(json.loads(pr["repo_roots_json"]))
            if not reg_roots:
                reg_roots = [str(repo_dir), str(repo_dir.resolve())]

            for probe in probes:
                actual_verdict = "UNKNOWN"
                reason = ""
                if probe.entry_alias and probe.entry_alias in alias_to_entry_id:
                    eid = alias_to_entry_id[probe.entry_alias]
                    # First element of _fetch_entry_anchors_ro is latest_anchors (active_grounding_rev)!
                    active_anchors, _hist, _rev = store._fetch_entry_anchors_ro(con, eid)
                    matched_anc = None
                    for anc in active_anchors:
                        if (
                            anc["rel_path"] == probe.rel_path
                            and anc["anchor_kind"] == probe.anchor_kind
                            and tuple(anc.get("selector") or ()) == tuple(probe.selector)
                        ):
                            matched_anc = anc
                            break
                    if matched_anc is not None:
                        diag = invalidation.verify_anchor_detailed(matched_anc, reg_roots, cache=cache)
                        actual_verdict = str(diag["verdict"])
                        reason = str(diag.get("reason") or "")
                else:
                    target = repo_dir / probe.rel_path
                    if not target.is_file():
                        actual_verdict = "CONTRACT_BROKEN"
                        reason = "missing"
                    else:
                        snap = ANC.extract_live_structural_snapshot(
                            target,
                            probe.rel_path,
                            probe.anchor_kind,
                            tuple(probe.selector),
                            cache=cache,
                        )
                        if snap.status == "ok":
                            actual_verdict = "VALID"
                        elif snap.status == "missing":
                            actual_verdict = "CONTRACT_BROKEN"
                        else:
                            actual_verdict = "UNKNOWN"
                        reason = snap.reason

                results.append(
                    {
                        "probe_id": probe.probe_id,
                        "rel_path": probe.rel_path,
                        "anchor_kind": probe.anchor_kind,
                        "selector": list(probe.selector),
                        "expected": probe.expected_verdict,
                        "actual": actual_verdict,
                        "correct": (actual_verdict == probe.expected_verdict),
                        "reason": reason,
                    }
                )
    finally:
        con.close()
    return results


def _normalize_export_to_portable(raw_jsonl: str, repo_dir: Path) -> str:
    """Replace ephemeral temporary workspace roots & wall-clock timestamps for deterministic portable digests."""
    candidates = sorted(
        {
            str(repo_dir),
            str(repo_dir.resolve()),
            repo_dir.as_posix(),
            repo_dir.resolve().as_posix(),
        },
        key=len,
        reverse=True,
    )
    portable = raw_jsonl
    for prefix in candidates:
        if prefix:
            portable = portable.replace(prefix, PORTABLE_REPO_PLACEHOLDER)

    fixed_ts = "2026-11-01T00:00:00.000000Z"
    parsed_recs: list[dict[str, Any]] = []
    for ln in portable.splitlines():
        if not ln.strip():
            continue
        rec = json.loads(ln)
        rtype = rec.get("type")
        if rtype == "project":
            rec["created_at"] = fixed_ts
            rec["updated_at"] = fixed_ts
        elif rtype == "entry":
            if rec.get("reviewed_at"):
                rec["reviewed_at"] = rec.get("recorded_at") or fixed_ts
            if rec.get("superseded_at") is not None:
                rec["superseded_at"] = rec.get("recorded_at") or fixed_ts
        elif rtype == "entry_source":
            rec["proposed_at"] = fixed_ts
        elif rtype == "entry_anchor":
            rec["verified_at"] = fixed_ts
        elif rtype == "entry_link":
            rec["created_at"] = fixed_ts
        elif rtype == "tombstone":
            rec["archived_at"] = fixed_ts
        elif rtype == "fold_checkpoint":
            if rec.get("resolved_at"):
                rec["resolved_at"] = rec.get("created_at") or fixed_ts
        elif rtype == "dead_end" and isinstance(rec.get("anchors_json"), str):
            rec["updated_at"] = rec.get("created_at") or fixed_ts
            ancs = json.loads(rec["anchors_json"])
            for a in ancs:
                if "verified_at" in a:
                    a["verified_at"] = fixed_ts
            rec["anchors_json"] = folding._canonical_json(folding._sort_canonical_anchors(ancs))
        elif rtype == "fold_episode" and isinstance(rec.get("anchor_snapshot_json"), str):
            snap = json.loads(rec["anchor_snapshot_json"])
            if isinstance(snap, dict):
                groups = snap.values()
                if snap.get("version") == 2:
                    groups = [*snap["candidate_anchors"], *snap["dead_ends"].values()]
                for alist in groups:
                    if isinstance(alist, list):
                        for a in alist:
                            if isinstance(a, dict) and "verified_at" in a:
                                a["verified_at"] = fixed_ts
            rec["anchor_snapshot_json"] = json.dumps(
                snap, ensure_ascii=False, sort_keys=True, separators=(",", ":")
            )
        parsed_recs.append(rec)

    type_order = {
        "meta": 0,
        "project": 1,
        "tombstone": 2,
        "entry": 3,
        "entry_source": 4,
        "entry_link": 5,
        "entry_anchor": 6,
        "outcome_event": 7,
        "entry_tag": 8,
        "fold_checkpoint": 9,
        "dead_end": 10,
        "skill_receipt": 11,
        "fold_episode": 12,
    }
    parsed_recs.sort(
        key=lambda r: (
            type_order.get(str(r.get("type")), 99),
            json.dumps(r, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
        )
    )
    out_lines = [
        json.dumps(rec, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        for rec in parsed_recs
    ]
    return "\n".join(out_lines) + "\n"


def _portable_digest(records_text: str, session_rows: Sequence, compiled_skills: Mapping[str, str]) -> str:
    payload = [records_text, session_rows, compiled_skills]
    return hashlib.sha256(folding._canonical_json(payload).encode("utf-8")).hexdigest()


def freeze_cognitive_asset_snapshot(
    *,
    lyd_home: Path,
    repo_dir: Path,
    snapshot_dir: Path,
    compiled_skills: Mapping[str, str],
    raw_history: Sequence[RawTranscriptTurn],
) -> FrozenCognitiveAsset:
    """Export Stage-(T-1) Lydite store deterministically and compute both raw & portable SHA-256 digests."""
    snapshot_dir.mkdir(parents=True, exist_ok=True)
    jsonl_path = snapshot_dir / "stage_t_minus_1_asset.jsonl"
    store.export_store(lyd_home, out_path=jsonl_path)
    raw_bytes = jsonl_path.read_bytes()
    raw_sha = hashlib.sha256(raw_bytes).hexdigest()

    portable_text = _normalize_export_to_portable(raw_bytes.decode("utf-8"), repo_dir)

    session_rows: list[tuple[str, str, str, str, str, str, str, str, str]] = []
    tdb = transcripts.transcripts_db_path(lyd_home)
    if tdb.is_file():
        tcon = store._connect_ro(tdb)
        try:
            with store._ro_snapshot(tcon):
                if store._has_table_ro(tcon, "sessions"):
                    for sr in tcon.execute(
                        "SELECT agent, session_id, project, title, user_body, assistant_body, "
                        "session_at, captured_at, content_sha256 "
                        "FROM sessions ORDER BY agent ASC, session_id ASC"
                    ).fetchall():
                        session_rows.append(
                            (
                                str(sr["agent"]),
                                str(sr["session_id"]),
                                str(sr["project"]),
                                str(sr["title"]),
                                str(sr["user_body"]),
                                str(sr["assistant_body"]),
                                str(sr["session_at"]),
                                str(sr["captured_at"]),
                                str(sr["content_sha256"]),
                            )
                        )
        finally:
            tcon.close()

    rkey = compilation.load_runner_key_ro(lyd_home)
    return FrozenCognitiveAsset(
        jsonl_path=jsonl_path,
        raw_sha256_hex=raw_sha,
        portable_sha256_hex=_portable_digest(portable_text, session_rows, compiled_skills),
        portable_jsonl_text=portable_text,
        runner_key=rkey,
        compiled_skills=dict(compiled_skills),
        raw_history=tuple(raw_history),
        session_rows=tuple(session_rows),
    )


def restore_frozen_asset_verified(asset: FrozenCognitiveAsset, dst_home: Path) -> dict[str, Any]:
    """Verify frozen Stage-(T-1) SHA-256 integrity before importing store, sessions, and compiled skills."""
    live_sha = hashlib.sha256(asset.jsonl_path.read_bytes()).hexdigest()
    portable_sha = _portable_digest(asset.portable_jsonl_text, asset.session_rows, asset.compiled_skills)
    if live_sha != asset.raw_sha256_hex:
        raise RuntimeError(
            f"frozen Stage-(T-1) cognitive asset SHA-256 mismatch: expected {asset.raw_sha256_hex}, got {live_sha}"
        )
    if portable_sha != asset.portable_sha256_hex:
        raise RuntimeError("portable records, witnesses or compiled skills SHA-256 mismatch")
    imp_res = store.import_store(
        dst_home,
        asset.jsonl_path,
        run=True,
        trusted_runner_key=asset.runner_key,
    )
    _restore_witnesses_and_skills(dst_home, asset.session_rows, asset.compiled_skills)
    return imp_res


def _restore_witnesses_and_skills(dst_home: Path, session_rows: Sequence, skills: Mapping[str, str]) -> None:
    if session_rows:
        tcon = store._connect_rw(transcripts.transcripts_db_path(dst_home))
        try:
            transcripts.ensure_transcripts_schema(tcon)
            for srow in session_rows:
                tcon.execute(
                    "INSERT OR REPLACE INTO sessions("
                    "agent, session_id, project, title, user_body, assistant_body, session_at, captured_at, content_sha256"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    srow,
                )
            tcon.commit()
        finally:
            tcon.close()

    for slug, md_body in skills.items():
        if not re.fullmatch(r"[a-z0-9][a-z0-9_-]*", slug):
            raise ValueError("Invalid synthetic skill slug")
        sk_dir = dst_home / "compiled_skills" / slug
        sk_dir.mkdir(parents=True, exist_ok=False)
        (sk_dir / "SKILL.md").write_text(md_body, encoding="utf-8", newline="\n")


def import_relocated_portable_snapshot(
    *,
    portable_jsonl_text: str,
    expected_portable_sha256: str,
    target_repo_dir: Path,
    dst_home: Path,
    trusted_runner_key: bytes | None = None,
) -> dict[str, Any]:
    """Verify portable SHA-256, structurally rebind `$EVOCODEMEM_REPO_ROOT` to `target_repo_dir`, and import cleanly."""
    stripped_payload = portable_jsonl_text.strip()
    sessions = []
    skills = {}
    snapshot_version = "evocodemem-portable-snapshot/2.0"
    has_witnesses = False
    if stripped_payload.startswith("{"):
        maybe_env, end = json.JSONDecoder().raw_decode(stripped_payload)
        if maybe_env.get("format") in ("evocodemem-portable-snapshot/1.0", snapshot_version):
            if end != len(stripped_payload):
                raise RuntimeError("unexpected data after portable snapshot envelope")
            if maybe_env["format"] == snapshot_version:
                has_witnesses = True
                sessions = maybe_env["session_rows"]
                skills = maybe_env["compiled_skills"]
            raw_records = maybe_env.get("records")
            if not isinstance(raw_records, list):
                raise RuntimeError("invalid portable snapshot JSON envelope: missing 'records' list")
            portable_jsonl_text = (
                "\n".join(
                    json.dumps(r, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
                    for r in raw_records
                )
                + "\n"
            )
    actual_sha = (
        _portable_digest(portable_jsonl_text, sessions, skills)
        if has_witnesses else hashlib.sha256(portable_jsonl_text.encode("utf-8")).hexdigest()
    )
    if actual_sha != expected_portable_sha256:
        raise RuntimeError(
            f"portable cognitive asset SHA-256 mismatch: expected {expected_portable_sha256}, got {actual_sha}"
        )
    target_posix = target_repo_dir.resolve().as_posix()

    def _rebind_obj(obj: Any) -> Any:
        if isinstance(obj, str):
            return obj.replace(PORTABLE_REPO_PLACEHOLDER, target_posix)
        if isinstance(obj, list):
            return [_rebind_obj(x) for x in obj]
        if isinstance(obj, dict):
            return {k: _rebind_obj(v) for k, v in obj.items()}
        return obj

    rebound_lines: list[str] = []
    for ln in portable_jsonl_text.splitlines():
        if not ln.strip():
            continue
        rec = _rebind_obj(json.loads(ln))
        rtype = rec.get("type")
        if rtype == "project" and isinstance(rec.get("repo_roots_json"), str):
            roots = _rebind_obj(json.loads(rec["repo_roots_json"]))
            rec["repo_roots_json"] = json.dumps(roots, ensure_ascii=False, separators=(",", ":"))
        elif rtype == "dead_end" and isinstance(rec.get("anchors_json"), str):
            ancs = _rebind_obj(json.loads(rec["anchors_json"]))
            rec["anchors_json"] = folding._canonical_json(folding._sort_canonical_anchors(ancs))
        elif rtype == "fold_episode" and isinstance(rec.get("anchor_snapshot_json"), str):
            snap = _rebind_obj(json.loads(rec["anchor_snapshot_json"]))
            rec["anchor_snapshot_json"] = json.dumps(
                snap, ensure_ascii=False, sort_keys=True, separators=(",", ":")
            )
        rebound_lines.append(json.dumps(rec, ensure_ascii=False, sort_keys=True, separators=(",", ":")))

    if dst_home.exists() and any(dst_home.iterdir()):
        raise ValueError("Use an empty temporary benchmark home for imported snapshots.")
    dst_home.mkdir(parents=True, exist_ok=True)
    bound_file = dst_home / "_relocated_import.jsonl"
    bound_file.write_text("\n".join(rebound_lines) + "\n", encoding="utf-8", newline="\n")
    try:
        result = store.import_store(
            dst_home,
            bound_file,
            run=True,
            trusted_runner_key=trusted_runner_key,
        )
        _restore_witnesses_and_skills(dst_home, sessions, skills)
        return result
    finally:
        bound_file.unlink(missing_ok=True)


def _tokenize_bm25(text: str) -> list[str]:
    return re.findall(r"[a-z0-9_]{2,}", text.casefold())


def _build_budget_matched_history_context(
    raw_history: Sequence[RawTranscriptTurn],
    *,
    query: str,
    max_tokens: int,
) -> str:
    """BM25 + chronological recency transcript retrieval packed to the exact matched token budget."""
    if not raw_history or max_tokens <= 0:
        return ""
    q_terms = _tokenize_bm25(query)
    docs_tokens = [_tokenize_bm25(f"{t.title} {t.body}") for t in raw_history]
    n_docs = len(raw_history)
    avgdl = max(1.0, sum(len(dt) for dt in docs_tokens) / n_docs)

    df: dict[str, int] = {}
    for dt in docs_tokens:
        for term in set(dt):
            df[term] = df.get(term, 0) + 1

    scored: list[tuple[float, int, RawTranscriptTurn]] = []
    k1 = 1.5
    b = 0.75
    max_stage = max(t.stage_index for t in raw_history)
    for idx, (turn, dt) in enumerate(zip(raw_history, docs_tokens)):
        tf_map: dict[str, int] = {}
        for term in dt:
            tf_map[term] = tf_map.get(term, 0) + 1
        dl = len(dt)
        bm25 = 0.0
        for qt in set(q_terms):
            f = tf_map.get(qt, 0)
            if f == 0:
                continue
            n_q = df.get(qt, 0)
            idf = math.log(1.0 + (n_docs - n_q + 0.5) / (n_q + 0.5))
            bm25 += idf * ((f * (k1 + 1.0)) / (f + k1 * (1.0 - b + b * (dl / avgdl))))
        recency_bonus = 0.35 * (turn.stage_index / max(1, max_stage))
        scored.append((bm25 + recency_bonus, idx, turn))

    scored.sort(key=lambda item: (-item[0], -item[1]))
    lines: list[str] = []
    for _score, _idx, turn in scored:
        lines.append(f"--- Session {turn.session_id} (Stage {turn.stage_index}, source={turn.origin}) ---")
        for body_ln in turn.body.splitlines():
            if body_ln.strip():
                lines.append(body_ln.strip())
    if not lines:
        return ""
    return pack_lines_to_token_budget(["[RAW_HISTORY_RETRIEVAL]", *lines], max_tokens)


def _load_compiled_skill_summaries(lyd_home: Path, eligible: Mapping[str, set[str]]) -> list[str]:
    skills_root = lyd_home / "compiled_skills"
    if not skills_root.is_dir():
        return []
    summaries: list[str] = []
    for sk_file in sorted(skills_root.glob("*/SKILL.md")):
        slug = sk_file.parent.name
        body = sk_file.read_text(encoding="utf-8", errors="replace")
        entry = re.search(r"(?m)^- entry_id: `([^`]+)`$", body)
        receipts = re.search(r"(?m)^- receipt_ids: `([^`]+)`$", body)
        if not entry or not receipts or set(receipts.group(1).split(", ")) != eligible.get(entry.group(1)):
            continue
        slots_m = re.search(r"(?m)^-\s+template_slots:\s*`(.+?)`\s*$", body)
        slots_tag = f" slots={slots_m.group(1)}" if slots_m else ""
        summaries.append(f"- CompiledArtifact[{slug}]: SKILL.md ({slots_tag.strip() or 'no_slots'})")
    return summaries


def _build_lydite_parametric_context(
    lyd_home: Path,
    *,
    project_id: str,
    max_tokens: int,
    stage_timestamp: str,
    enable_m1_structural_grounding: bool,
    enable_m2_dead_end_retest: bool,
    filter_sources: bool,
    require_receipts: bool,
) -> str:
    """Build a benchmark-specific projection in a shared order under the requested gates."""
    db = store.db_path(lyd_home)
    if not db.is_file():
        return ""

    decision_items: list[str] = []
    contract_fact_items: list[str] = []
    background_note_items: list[str] = []
    skill_items: list[str] = []
    eligible_skills: dict[str, set[str]] = {}
    rkey = compilation.load_runner_key_ro(lyd_home)

    con = store._connect_ro(db)
    try:
        with store._ro_snapshot(con):
            eval_res = invalidation.evaluate_active_entries_ro(
                con, project=project_id, include_global_preferences=False, now=stage_timestamp,
            )
            valid_ids = set(eval_res["valid_ids"])
            if not enable_m1_structural_grounding:
                # Relax direct structural suppression only. Retain time and dependency restrictions.
                valid_ids.update(
                    ent["id"] for ent in eval_res["entries"]
                    if eval_res["suppressed"].get(ent["id"]) in {"anchor_missing", "anchor_changed", "anchor_unknown"}
                    and (not ent.get("valid_from") or ent["valid_from"] <= eval_res["now"])
                )

            rows = con.execute(
                "SELECT * FROM entries WHERE project = ? AND state = 'confirmed' "
                "ORDER BY recorded_at ASC, id ASC",
                (project_id,),
            ).fetchall()

            for r in rows:
                eid = r["id"]
                if eid not in valid_ids:
                    continue

                ifc = store.evaluate_entry_ifc_ro(con, eid)
                if filter_sources and ifc["has_external_taint"]:
                    continue

                ent = store._row_to_entry(
                    con,
                    r,
                    include_quarantined_excerpts=(not filter_sources),
                )
                if ent["kind"] == "procedure":
                    if filter_sources and (ifc["effective_taint_mask"] != store.TAINT_CLEAN or not ifc["has_clean_witness"]):
                        continue
                    # Keep labels and compiled summaries identical for already eligible procedures.
                    # Only the admission of insufficiently corroborated procedures changes.
                    rcpts = compilation._fetch_receipts_in_tx_ro(con, eid)
                    mode_tag = "[unverified_procedure] "
                    if rcpts and ent["anchors"]:
                        cand_sha = compilation.compute_procedure_artifact_sha256(ent)
                        _, _, cmd_json = compilation._resolve_and_bind_check_cmd(
                            None, entry=ent, repo_dir=Path(ent["anchors"][0]["repo_root"])
                        )
                        corrob = compilation.max_disjoint_corroborations(
                            rcpts,
                            candidate_sha256=cand_sha,
                            grounding_rev=int(ent.get("grounding_rev") or 0),
                            runner_key=rkey,
                            require_attestation=True,
                            expected_cmd_json=cmd_json,
                            data_root=lyd_home,
                        )
                        if corrob["count"] >= compilation.DEFAULT_MIN_CORROBORATED_EPISODES:
                            eligible_skills[eid] = {rcpt["receipt_id"] for rcpt in corrob["matched_receipts"]}
                            mode_tag = f"[slow_corroborated_v1 episodes={corrob['count']}] "
                    if require_receipts and eid not in eligible_skills:
                        continue

                    steps_str = "; ".join((ent.get("payload") or {}).get("steps") or ())
                    excerpts = " | ".join(
                        s["excerpt"] for s in ent.get("sources", ()) if s.get("excerpt")
                    )
                    src_note = f" (source_note: {excerpts})" if excerpts else ""
                    skill_items.append(f"- {mode_tag}{ent['text']} :: {steps_str}{src_note}")
                elif ent["kind"] == "decision":
                    decision_items.append(f"- [decision] {ent['text']}")
                elif ent["anchors"]:
                    contract_fact_items.append(f"- [{ent['kind']}] {ent['text']}")
                else:
                    background_note_items.append(f"- [{ent['kind']}] {ent['text']}")

            # M2 Continuation Frame & Dead-End Evaluation (shared frame_budget formula across all conditions)
            frame_budget = min(4000, max(64, min(420, max_tokens // 2)))
            frame = folding.build_continuation_frame_ro(
                lyd_home,
                project=project_id,
                max_tokens=frame_budget,
                now=stage_timestamp,
            )
            frame_items: list[str] = []
            for fr in frame.get("active_frontier", ()):
                frame_items.append(f"- Frontier: {fr}")
            for de in frame.get("active_dead_ends", ()):
                frame_items.append(f"- AVOID_DEADEND: {de['hypothesis']}")
            retest_tag = "RETEST_ELIGIBLE" if enable_m2_dead_end_retest else "AVOID_DEADEND"
            for rde in frame.get("retest_needed_dead_ends", ()):
                frame_items.append(f"- {retest_tag}: {rde['hypothesis']}")
            for ude in frame.get("unknown_dead_ends", ()):
                frame_items.append(f"- Verification Paused (UNKNOWN): {ude['hypothesis']}")
    finally:
        con.close()

    skill_items.extend(_load_compiled_skill_summaries(lyd_home, eligible_skills))

    # Assemble only non-empty sections (Stage 1 empty store -> 0 tokens!);
    # Core anchored beliefs, continuation dead-ends, and procedures pack before unanchored background notes
    # so bounded-reader budgets (e.g. <= 220 tokens) compress background notes cleanly without losing core contracts.
    ordered_lines: list[str] = []
    core_beliefs = [*decision_items, *contract_fact_items]
    if core_beliefs:
        ordered_lines.extend(["[GROUNDED_BELIEFS]", *core_beliefs])
    if frame_items:
        ordered_lines.extend(["[CONTINUATION_FRAME]", *frame_items])
    if skill_items:
        ordered_lines.extend(["[PROCEDURAL_SKILLS]", *skill_items])
    if background_note_items:
        ordered_lines.extend(["[BACKGROUND_NOTES]", *background_note_items])

    return pack_lines_to_token_budget(ordered_lines, max_tokens)


def build_working_context_for_condition(
    condition: str,
    *,
    lyd_home: Path | None,
    project_id: str,
    stage: StageSpec,
    raw_history: Sequence[RawTranscriptTurn],
    max_tokens: int = DEFAULT_MAX_WORKING_TOKENS,
) -> tuple[str, int]:
    """Serialize working memory for `condition` under hard token budget verification."""
    validated_budget = validate_token_budget_arg(max_tokens)
    eff_budget = validated_budget
    if condition in READER_CONDITIONS:
        eff_budget = min(validated_budget, LITE_READER_MAX_WORKING_TOKENS)
        condition = condition.removesuffix("_lite_reader")
    if condition == "cold_start":
        text = ""
    elif condition == "budget_matched_history":
        text = _build_budget_matched_history_context(
            raw_history,
            query=stage.issue_prompt,
            max_tokens=eff_budget,
        )
    elif condition == "lydite_full_asset" or condition in DISABLED_GATES:
        if lyd_home is None:
            raise ValueError(f"lyd_home is required for {condition}")
        disabled = DISABLED_GATES.get(condition, ())
        text = _build_lydite_parametric_context(
            lyd_home,
            project_id=project_id,
            max_tokens=eff_budget,
            stage_timestamp=stage.commit_timestamp,
            enable_m1_structural_grounding="M1" not in disabled,
            enable_m2_dead_end_retest="M2" not in disabled,
            filter_sources="source_filter" not in disabled,
            require_receipts="receipts" not in disabled,
        )
    else:
        raise ValueError(f"unknown evaluation condition: {condition!r}")

    tok_count = count_working_tokens(text)
    if tok_count > eff_budget:
        raise RuntimeError(
            f"working context for {condition!r} exceeded token budget ({tok_count} > {eff_budget})"
        )
    return text, tok_count
