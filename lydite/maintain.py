# -*- coding: utf-8 -*-
"""Deterministic daily maintenance report: queue capture, tri-axis scan, duplicates, failure check & GC preview (P3.3)."""

from __future__ import annotations

import re
from pathlib import Path

from lydite import entry_schema as ES
from lydite import gc, invalidation, store, transcripts

_DUP_THRESHOLD = 0.6


def _shingles(text: str) -> set[str]:
    norm = ES.canonicalize_text(text)
    if not norm:
        return set()
    tokens: set[str] = set()
    for word in norm.split():
        clean = re.sub(r"^[^\w\u4e00-\u9fff]+|[^\w\u4e00-\u9fff]+$", "", word)
        if not clean:
            continue
        if len(clean) <= 3 or clean.isascii():
            tokens.add(clean)
        if any("\u4e00" <= ch <= "\u9fff" for ch in clean) or len(clean) >= 4:
            for idx in range(len(clean) - 1):
                tokens.add(clean[idx : idx + 2])
    return tokens


def _jaccard(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    union = len(a | b)
    return (len(a & b) / union) if union else 0.0


def _detect_duplicates_and_failures(root: Path, *, project: str | None = None) -> tuple[list[dict], list[dict]]:
    db = store.db_path(root)
    if not db.is_file():
        return [], []
    con = store._connect_ro(db)
    try:
        with store._ro_snapshot(con):
            if project is not None:
                rows = con.execute(
                    "SELECT id, kind, project, text, used_count, helped_count, failed_count "
                    "FROM entries WHERE state = 'confirmed' AND project = ? ORDER BY id ASC",
                    (project,),
                ).fetchall()
            else:
                rows = con.execute(
                    "SELECT id, kind, project, text, used_count, helped_count, failed_count "
                    "FROM entries WHERE state = 'confirmed' ORDER BY id ASC"
                ).fetchall()
    finally:
        con.close()

    by_bucket: dict[tuple[str, str], list[tuple[dict, set[str]]]] = {}
    low_utility: list[dict] = []
    for row in rows:
        ent = dict(row)
        if ent["kind"] == "procedure":
            failed = int(ent["failed_count"] or 0)
            helped = int(ent["helped_count"] or 0)
            if failed >= 2 and failed > helped:
                low_utility.append(
                    {
                        "id": ent["id"],
                        "project": ent["project"],
                        "text": ent["text"],
                        "used_count": int(ent["used_count"] or 0),
                        "helped_count": helped,
                        "failed_count": failed,
                    }
                )
        if ent["kind"] == "state":
            continue
        sh = _shingles(ent["text"])
        if len(sh) >= 2:
            by_bucket.setdefault((ent["project"], ent["kind"]), []).append((ent, sh))

    duplicates: list[dict] = []
    for (proj, kind), items in sorted(by_bucket.items()):
        if len(items) < 2:
            continue
        for i in range(len(items)):
            ent_a, sh_a = items[i]
            for j in range(i + 1, len(items)):
                ent_b, sh_b = items[j]
                sim = _jaccard(sh_a, sh_b)
                if sim >= _DUP_THRESHOLD:
                    duplicates.append(
                        {
                            "project": proj,
                            "kind": kind,
                            "similarity": round(sim, 3),
                            "ids": [ent_a["id"], ent_b["id"]],
                            "texts": [ent_a["text"], ent_b["text"]],
                        }
                    )
    duplicates.sort(key=lambda d: (-d["similarity"], d["ids"][0], d["ids"][1]))
    return duplicates, low_utility


def run_maintain(
    root: Path | str | None,
    *,
    capture: bool = True,
    project: str | None = None,
    age_days: int = 90,
    prune_transcripts: bool = False,
    transcript_days: int = 30,
    now: str | None = None,
    embed: bool | None = None,
    embed_fn=None,
    embed_model: str | None = None,
) -> dict:
    """Execute deterministic maintenance: capture -> stale scan -> duplicates/failures -> gc preview -> embeddings."""
    if isinstance(age_days, bool) or not isinstance(age_days, int) or age_days < 0:
        raise ES.EntryValidationError("age_days must be a non-negative integer")
    if isinstance(transcript_days, bool) or not isinstance(transcript_days, int) or transcript_days < 0:
        raise ES.EntryValidationError("transcript_days must be a non-negative integer")
    data_root = Path(root or store.default_data_root())
    now_ts = ES.normalize_utc(now) if now else ES.now_utc()

    cap_res = transcripts.capture_queue(data_root, run=capture, now=now_ts)
    stale_res = invalidation.scan_and_mark_stale(data_root, project=project, now=now_ts, run=True)
    duplicates, low_utility = _detect_duplicates_and_failures(data_root, project=project)
    gc_preview = gc.run_gc(
        data_root,
        age_days=age_days,
        prune_transcripts=prune_transcripts,
        transcript_days=transcript_days,
        now=now_ts,
        run=False,
    )

    emb_res = None
    if embed is not False:
        from lydite import vector_plugin

        run_embed = (
            embed is True
            or embed_fn is not None
            or vector_plugin.should_auto_sync(data_root)
        )
        if run_embed:
            emb_res = vector_plugin.sync_embeddings(
                data_root,
                project=project,
                embed_fn=embed_fn,
                model=embed_model,
            )

    out = {
        "now": now_ts,
        "capture_enabled": capture,
        "capture": cap_res,
        "invalidation": stale_res,
        "duplicate_candidates": duplicates,
        "low_utility_procedures": low_utility,
        "gc_preview": gc_preview,
    }
    if emb_res is not None:
        out["embeddings"] = emb_res
    return out


def format_maintain_report(report: dict) -> str:
    cap = report["capture"]
    inv = report["invalidation"]
    dups = report["duplicate_candidates"]
    low = report["low_utility_procedures"]
    gcp = report["gc_preview"]

    lines = [
        f"Maintain report ({report['now']}):",
        f"- Capture: {'enabled' if report['capture_enabled'] else 'skipped'} "
        f"(captured={cap['captured']}, queued={cap['queued_events']}, missing={cap['missing_transcripts']})",
        f"- Invalidation scan: checked={inv['checked']}, newly_stale={len(inv['newly_stale'])}",
    ]
    for item in inv["newly_stale"][:10]:
        lines.append(f"  * {item['id']} [{item['stale_reason']}] {item['text']}")
    lines.append(f"- Duplicate candidates: {len(dups)}")
    for d in dups[:10]:
        lines.append(
            f"  * ({d['project'] or 'global'}/{d['kind']}, sim={d['similarity']}) "
            f"{d['ids'][0]} <-> {d['ids'][1]}: {d['texts'][0]} | {d['texts'][1]}"
        )
    lines.append(f"- High-failure procedures: {len(low)}")
    for p in low[:10]:
        lines.append(
            f"  * {p['id']} (failed={p['failed_count']}, helped={p['helped_count']}, used={p['used_count']}) "
            f"{p['text']} -> consider `lyd review --reject {p['id']}`"
        )
    txp = gcp.get("transcripts_pruning")
    tx_note = (
        f", transcripts_eligible={txp['eligible']} ({txp['reclaimable_bytes']} bytes, blocked={txp['blocked']})"
        if txp is not None
        else ""
    )
    lines.append(
        f"- GC preview (>={gcp['age_days']}d): candidates={gcp['candidates']} "
        f"({gcp['reclaimable_bytes']} bytes{tx_note}); pass `lyd gc --run` to archive."
    )
    emb = report.get("embeddings")
    if emb is not None:
        if not emb.get("enabled"):
            lines.append(
                "- Embeddings: skipped (configure via `lyd config embed --url ... --model ...` or LYDITE_EMBED_*)"
            )
        else:
            err_note = (
                f", fell_back_to_fts5=true, error={emb['error_message']}"
                if emb.get("errors")
                else ""
            )
            lines.append(
                f"- Embeddings ({emb['model']}): checked={emb['checked']}, embedded={emb['embedded']}, "
                f"unchanged={emb['skipped_unchanged']}, pruned={emb['pruned']}, errors={emb['errors']}{err_note}"
            )
    return "\n".join(lines) + "\n"
