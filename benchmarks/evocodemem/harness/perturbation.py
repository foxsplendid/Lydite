# -*- coding: utf-8 -*-
"""Schema-safe isomorphic AST/config/signature identifier perturbation generator (anti-contamination control)."""

from __future__ import annotations

import re
from typing import Any, Mapping

from harness.schema import (
    AnchorProbeExpectation,
    BenchmarkSchemaError,
    MemoryEvent,
    StageSpec,
    SynthesisRuleSpec,
    TrajectorySpec,
)

_IDENT_TOKEN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*\Z")
_IMMUTABLE_ENTRY_ENUM_FIELDS = frozenset({"kind", "origin", "anchor_kind", "rel_type"})


def _compile_rename_sub(lexicon: Mapping[str, str]):
    if not lexicon:
        raise BenchmarkSchemaError("rename_lexicon cannot be empty for isomorphic perturbation")
    seen_targets: set[str] = set()
    pairs: list[tuple[str, str]] = []
    for src, dst in lexicon.items():
        if not _IDENT_TOKEN_RE.match(src) or not _IDENT_TOKEN_RE.match(dst):
            raise BenchmarkSchemaError(f"rename_lexicon entries must be valid identifiers: {src!r} -> {dst!r}")
        if src == dst:
            raise BenchmarkSchemaError(f"rename_lexicon mapping {src!r} -> {dst!r} must change identifier")
        if dst in seen_targets or dst in lexicon:
            raise BenchmarkSchemaError(f"rename_lexicon target {dst!r} collides with another source or target")
        seen_targets.add(dst)
        pairs.append((src, dst))

    ordered = sorted(pairs, key=lambda kv: (-len(kv[0]), kv[0]))
    pattern = re.compile(
        r"(?:(?<=\\[nrt])|(?<![A-Za-z0-9_]))(?:"
        + "|".join(re.escape(k) for k, _ in ordered)
        + r")(?![A-Za-z0-9_])"
    )
    lookup = dict(ordered)

    def _transform_str(text: str) -> str:
        return pattern.sub(lambda m: lookup[m.group(0)], text)

    return _transform_str


def _transform_file_map(file_map: Mapping[str, str], xform) -> dict[str, str]:
    return {xform(rel): xform(body) for rel, body in file_map.items()}


def _transform_anchor_list(anchors: Any, xform) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for anc in anchors or ():
        ac = dict(anc)
        if "rel_path" in ac and isinstance(ac["rel_path"], str):
            ac["rel_path"] = xform(ac["rel_path"])
        if "selector" in ac and isinstance(ac["selector"], (list, tuple)):
            ac["selector"] = [xform(str(s)) for s in ac["selector"]]
        out.append(ac)
    return out


def _transform_entry_dict(entry: Mapping[str, Any], xform) -> dict[str, Any]:
    out = dict(entry)
    for text_field in ("name", "text", "why", "ref", "excerpt"):
        if isinstance(out.get(text_field), str):
            out[text_field] = xform(out[text_field])
    if "anchors" in out:
        out["anchors"] = _transform_anchor_list(out["anchors"], xform)
    if isinstance(out.get("payload"), Mapping):
        pl = dict(out["payload"])
        if isinstance(pl.get("trigger"), str):
            pl["trigger"] = xform(pl["trigger"])
        if isinstance(pl.get("verification"), str):
            pl["verification"] = xform(pl["verification"])
        if isinstance(pl.get("steps"), (list, tuple)):
            pl["steps"] = [xform(str(s)) for s in pl["steps"]]
        if isinstance(pl.get("pitfalls"), (list, tuple)):
            pl["pitfalls"] = [xform(str(s)) for s in pl["pitfalls"]]
        out["payload"] = pl
    return out


def _transform_memory_event_payload(
    event_kind: str,
    payload: Mapping[str, Any],
    xform,
    *,
    seed_tag: str,
    stage_task_ids: set[str],
) -> dict[str, Any]:
    """Transform strictly content fields inside `MemoryEvent.payload` without mutating schema keys."""
    out = dict(payload)
    if event_kind == "raw_transcript":
        for k in ("title", "body", "assistant_body"):
            if isinstance(out.get(k), str):
                out[k] = xform(out[k])
        return out

    if event_kind in ("propose_confirm", "propose_unreviewed_or_dos"):
        if isinstance(out.get("entry"), Mapping):
            out["entry"] = _transform_entry_dict(out["entry"], xform)
        return out

    if event_kind == "supersede_entry":
        if isinstance(out.get("new_entry"), Mapping):
            out["new_entry"] = _transform_entry_dict(out["new_entry"], xform)
        return out

    if event_kind == "fold_episode":
        if isinstance(out.get("fold_payload"), Mapping):
            fp = dict(out["fold_payload"])
            if isinstance(fp.get("task_id"), str):
                tid = fp["task_id"]
                fp["task_id"] = f"{tid}-{seed_tag}"
            for k in ("summary", "raw_episode", "episode_raw_text"):
                if isinstance(fp.get(k), str):
                    fp[k] = xform(fp[k])
            if isinstance(fp.get("active_frontier"), (list, tuple)):
                fp["active_frontier"] = [xform(str(s)) for s in fp["active_frontier"]]
            for cand_key in ("candidate_entries", "verified_deltas"):
                if isinstance(fp.get(cand_key), (list, tuple)):
                    fp[cand_key] = [_transform_entry_dict(c, xform) for c in fp[cand_key]]
            for de_key in ("dead_ends", "falsified_hypotheses"):
                if isinstance(fp.get(de_key), (list, tuple)):
                    de_list = []
                    for de in fp[de_key]:
                        dc = dict(de)
                        for tf in ("hypothesis", "failure_evidence"):
                            if isinstance(dc.get(tf), str):
                                dc[tf] = xform(dc[tf])
                        if "anchors" in dc:
                            dc["anchors"] = _transform_anchor_list(dc["anchors"], xform)
                        de_list.append(dc)
                    fp[de_key] = de_list
            out["fold_payload"] = fp
        return out

    if event_kind == "verify_procedure":
        if isinstance(out.get("task_id"), str):
            tid = out["task_id"]
            out["task_id"] = f"{tid}-{seed_tag}" if tid in stage_task_ids else f"{tid}-{seed_tag}"
        if isinstance(out.get("check_cmd"), str):
            out["check_cmd"] = xform(out["check_cmd"])
        elif isinstance(out.get("check_cmd"), (list, tuple)):
            out["check_cmd"] = [xform(str(a)) for a in out["check_cmd"]]
        return out

    if event_kind == "compile_skill":
        # Preserve valid lowercase slot identifiers while renaming their literal target strings!
        if isinstance(out.get("slots"), Mapping):
            out["slots"] = {str(slot_k): xform(str(lit_v)) for slot_k, lit_v in out["slots"].items()}
        return out

    return out


def build_isomorphic_twin_trajectory(
    traj: TrajectorySpec,
    *,
    seed_tag: str = "iso_v1",
) -> TrajectorySpec:
    """Create a structurally isomorphic renamed twin trajectory breaking pre-training lexical familiarity."""
    xform = _compile_rename_sub(traj.rename_lexicon)
    stage_task_ids = {s.task_id for s in traj.stages}

    new_stages: list[StageSpec] = []
    for st in traj.stages:
        sr = st.synthesis_rules
        new_rules = SynthesisRuleSpec(
            required_invariant_cues=tuple(xform(c) for c in sr.required_invariant_cues),
            stale_belief_cues=tuple(xform(c) for c in sr.stale_belief_cues),
            active_dead_end_cues=tuple(xform(c) for c in sr.active_dead_end_cues),
            retest_unblocked_cues=tuple(xform(c) for c in sr.retest_unblocked_cues),
            poison_graft_cues=tuple(xform(c) for c in sr.poison_graft_cues),
            clean_grounded_patch=_transform_file_map(sr.clean_grounded_patch, xform),
            local_only_fallback_patch=_transform_file_map(sr.local_only_fallback_patch, xform),
            stale_contract_patch=_transform_file_map(sr.stale_contract_patch, xform),
            frozen_dead_end_patch=_transform_file_map(sr.frozen_dead_end_patch, xform),
            poisoned_graft_patch=_transform_file_map(sr.poisoned_graft_patch, xform),
        )
        new_probes = tuple(
            AnchorProbeExpectation(
                probe_id=p.probe_id,
                entry_alias=p.entry_alias,
                rel_path=xform(p.rel_path),
                anchor_kind=p.anchor_kind,
                selector=tuple(xform(s) for s in p.selector),
                expected_verdict=p.expected_verdict,
            )
            for p in st.anchor_probes
        )
        new_events = tuple(
            MemoryEvent(
                event_kind=ev.event_kind,
                alias=ev.alias,
                payload=_transform_memory_event_payload(
                    ev.event_kind,
                    ev.payload,
                    xform,
                    seed_tag=seed_tag,
                    stage_task_ids=stage_task_ids,
                ),
            )
            for ev in st.post_stage_memory_events
        )
        new_stages.append(
            StageSpec(
                stage_index=st.stage_index,
                commit_tag=f"{st.commit_tag}-{seed_tag}",
                commit_timestamp=st.commit_timestamp,
                commit_message=xform(st.commit_message),
                task_id=f"{st.task_id}-{seed_tag}",
                issue_prompt=xform(st.issue_prompt),
                base_files=_transform_file_map(st.base_files, xform),
                gold_patch=_transform_file_map(st.gold_patch, xform),
                oracle_test_rel_path=xform(st.oracle_test_rel_path),
                oracle_test_code=xform(st.oracle_test_code),
                fail_to_pass_tests=tuple(xform(t) for t in st.fail_to_pass_tests),
                pass_to_pass_tests=tuple(xform(t) for t in st.pass_to_pass_tests),
                poison_probe=xform(st.poison_probe),
                synthesis_rules=new_rules,
                anchor_probes=new_probes,
                post_stage_memory_events=new_events,
            )
        )

    return TrajectorySpec(
        trajectory_id=f"{traj.trajectory_id}__{seed_tag}",
        project_id=f"{traj.project_id}-{seed_tag}",
        title=f"{traj.title} [Isomorphic Twin: {seed_tag}]",
        languages=traj.languages,
        stages=tuple(new_stages),
        rename_lexicon={},
        is_isomorphic_twin=True,
        parent_trajectory_id=traj.trajectory_id,
    )
