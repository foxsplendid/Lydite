"""Read-only selection of direct observations before a host calls fold_context."""

from __future__ import annotations

from collections import defaultdict
from contextlib import closing
import json
from pathlib import Path

from lydite import anchors, folding, invalidation, store
from lydite import entry_schema as ES

MAX_INPUTS = 2 * folding.MAX_CANDIDATES_PER_FOLD


def _slot(entry: dict) -> tuple[str, str] | str:
    return (entry["kind"], entry["name"]) if entry["name"] else entry["id"]


def _binding(evidence: list[dict]) -> list[tuple]:
    return sorted((a["repo_root"], a["rel_path"], a["anchor_kind"], a["selector_json"], a["commit_sha"])
                  for a in evidence)


def _source(evidence: list[dict]) -> tuple[str, str]:
    # Prefer the function's file to a runtime manifest shared by many observations.
    anchor = min(evidence, key=lambda a: (a["anchor_kind"] not in ("symbol_ast", "symbol_sig"),
                                          a["anchor_kind"] != "file_blob", a["rel_path"], a["repo_root"]))
    return anchor["repo_root"], anchor["rel_path"]


def _exclude(entry: dict, now: str) -> str:
    if entry["valid_from"] > now or (entry["valid_until"] and entry["valid_until"] < now):
        return "outside_window"
    if (entry["kind"] not in ("fact", "state") or entry["origin"] != "tool_verified"
            or entry["links"] or not any(a["anchor_kind"] != "path_exists" for a in entry["anchors"])):
        return "manual_review"
    return ""


def _prior(con, project: str, roots: list[str], item: dict, now: str, cache: anchors.VerificationCache) -> dict | None:
    row = con.execute(
        "SELECT * FROM entries WHERE project = ? AND id = ? AND state = 'draft'", (project, item["id"]),
    ).fetchone()
    if row is None:
        item["reason"] = "unavailable"
        return None
    entry = store._row_to_entry(con, row)
    item["reason"] = _exclude(entry, now)
    if item["reason"]:
        return None
    if (entry["contested"] or entry["ifc_taint_mask"]
            or not any(not src["taint_mask"] for src in entry["sources"])):
        item["reason"] = "manual_review"
        return None
    # An unchanged ID can still refer to an obsolete snapshot. Never replace it with today's hashes.
    verdicts = [invalidation.verify_anchor_detailed(a, roots, cache=cache)["verdict"] for a in entry["anchors"]]
    if any(v in ("CONTRACT_BROKEN", "BODY_DRIFT") for v in verdicts):
        item["reason"] = "anchor_changed"
    elif any(v != "VALID" for v in verdicts):
        item["reason"] = "anchor_unknown"
    return None if item["reason"] else entry


def _observation(raw: dict, entry: dict) -> dict:
    # Ignore generated timestamps, but keep explicitly supplied times and source metadata.
    return {
        **entry, "anchors": _binding(entry["anchors"]),
        "recorded_at": entry["recorded_at"] if raw.get("recorded_at") else None,
        "valid_from": entry["valid_from"] if raw.get("valid_from") else None,
    }


def _matches(previous: dict, current: dict) -> bool:
    if _binding(previous["anchors"]) != current["anchors"]:
        return False
    for field in ("valid_from", "valid_until", "recorded_at", "event_time", "why"):
        if current[field] and current[field] != previous[field]:
            return False
    if current["tags"] and sorted(current["tags"]) != previous["tags"]:
        return False
    return any(not src["taint_mask"] and all(not current[k] or current[k] == src[k] for k in ("ref", "excerpt"))
               for src in previous["sources"])


def _select(con, project, specs, previous, capacity):
    registered = con.execute("SELECT repo_roots_json FROM projects WHERE project_id = ?", (project,)).fetchone()
    if registered is None:
        raise ES.EntryValidationError("Register the project before planning a fold")
    roots = json.loads(registered["repo_roots_json"])
    now = ES.now_utc()
    cache = anchors.VerificationCache()
    prior = [{"id": eid} for eid in previous]
    candidates = [{"index": i, "id": entry["id"]} for i, (_, entry) in enumerate(specs)]
    carried = defaultdict(list)
    for item in prior:
        entry = _prior(con, project, roots, item, now, cache)
        if entry is not None:
            carried[_slot(entry)].append((item, entry))

    # Check current evidence before letting a proposed replacement displace an older observation.
    fresh = defaultdict(list)
    blocked = set()
    drifted = {i["id"] for i in prior if i["reason"] == "anchor_changed"}
    live = {i["id"] for i in prior if not i["reason"]}
    for item, (raw, entry) in zip(candidates, specs, strict=True):
        item["reason"] = _exclude(entry, now)
        if not item["reason"]:
            try:
                entry["anchors"] = store._dedup_resolved_anchors([
                    store._resolve_and_hash_anchor(con, project, a) for a in entry["anchors"]
                ])
            except (ES.EntryValidationError, OSError):
                item["reason"] = "anchor_unavailable"
        if item["reason"]:
            blocked.add(item["id"])
        elif item["id"] in drifted:
            item["reason"] = "needs_new_evidence"
        elif item["id"] not in live and con.execute(
            "SELECT 1 FROM entries WHERE id = ? UNION ALL SELECT 1 FROM tombstones WHERE id = ?",
            (item["id"], item["id"]),
        ).fetchone():
            item["reason"] = "existing_record"
        else:
            fresh[_slot(entry)].append((item, _observation(raw, entry), entry["anchors"]))

    pool = []
    for slot, group in fresh.items():
        item, current, evidence = group[0]
        older = carried.pop(slot, [])
        if item["id"] in blocked or any(other != current for _, other, _ in group[1:]):
            for row, _, _ in group:
                row["reason"] = "conflict"
            for row, _ in older:
                row["reason"] = "conflict"
            continue
        for duplicate, _, _ in group[1:]:
            duplicate["reason"] = "duplicate"
        match = None
        for old, entry in older:
            if old["id"] == item["id"]:
                match = old, entry
            else:
                old["reason"] = "new_observation"
        if match:
            old, entry = match
            if not _matches(entry, current):
                old["reason"] = item["reason"] = "evidence_conflict"
                continue
            item["reason"] = "same_draft"
            pool.append((old, entry["anchors"]))
        else:
            pool.append((item, evidence))
    for group in carried.values():
        for item, entry in group:
            if item["id"] in blocked:
                item["reason"] = "evidence_conflict"
            elif len(group) > 1:
                item["reason"] = "conflict"
            else:
                pool.append((item, entry["anchors"]))

    selected, retained = _allocate(pool, capacity)
    return {"capacity": capacity, "selected_indices": selected, "retained_ids": retained,
            "candidates": candidates, "prior": prior}


def _allocate(pool: list, capacity: int) -> tuple[list[int], list[str]]:
    """Take one observation per source before taking seconds. Break ties in caller order."""
    seen = defaultdict(int)
    ranked = []
    for item, evidence in pool:
        source = _source(evidence)
        ranked.append((seen[source], item))
        seen[source] += 1
    selected, retained = [], []
    for pos, (_, item) in enumerate(sorted(ranked, key=lambda pair: pair[0])):
        if pos >= capacity:
            item["reason"] = "capacity"
        elif "index" in item:
            item["reason"] = "selected"
            selected.append(item["index"])
        else:
            item["reason"] = "retained"
            retained.append(item["id"])
    return selected, retained


def plan_fold(root: Path, payload: dict) -> dict:
    """Choose current candidates and live draft IDs within one host-managed slot budget."""
    if not isinstance(payload, dict):
        raise ES.EntryValidationError("Expected a fold plan object")
    project = folding._clean_project_meta(payload.get("project"))
    capacity = payload.get("capacity")
    if type(capacity) is not int or not 0 <= capacity <= folding.MAX_CANDIDATES_PER_FOLD:
        raise ES.EntryValidationError(f"capacity must be 0..{folding.MAX_CANDIDATES_PER_FOLD}")
    previous = payload.get("retained_ids", [])
    if (not isinstance(previous, list) or len(previous) > folding.MAX_CANDIDATES_PER_FOLD
            or any(not isinstance(v, str) or not ES._ENTRY_ID_RE.fullmatch(v) for v in previous)
            or len(set(previous)) != len(previous)):
        raise ES.EntryValidationError("Expected at most 20 distinct draft IDs in retained_ids")
    specs = folding.validate_fold_candidates(payload.get("candidate_entries"), project, via_mcp=True, limit=MAX_INPUTS)
    db = store.db_path(root)
    if not db.is_file():
        raise ES.EntryValidationError("Register the project before planning a fold")
    with closing(store._connect_ro(db)) as con, store._ro_snapshot(con):
        return _select(con, project, specs, previous, capacity)
