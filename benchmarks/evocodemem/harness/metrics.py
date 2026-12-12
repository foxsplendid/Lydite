# -*- coding: utf-8 -*-
"""Deterministic metric aggregation for EvoCodeMem-Bench longitudinal & paired evaluation."""

from __future__ import annotations

from typing import Any, Mapping, Sequence

from harness.schema import DISABLED_GATES, VALID_RECONSOLIDATION_VERDICTS, VALID_STAGE_CONDITIONS


def _pct(num: int, den: int) -> float:
    if den <= 0:
        return 0.0
    return round((100.0 * num) / den, 2)


def compute_reconsolidation_metrics(probe_records: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Compute 4-valued structural reconsolidation Precision, Recall, F1, and UNKNOWN abstention rate."""
    total = len(probe_records)
    if total == 0:
        return {
            "total_probes": 0,
            "overall_accuracy_pct": 0.0,
            "macro_f1": 0.0,
            "unknown_expected": 0,
            "unknown_abstained": 0,
            "unknown_abstention_recall_pct": 0.0,
            "silent_false_valid_on_non_valid_pct": 0.0,
            "per_class": {},
        }

    correct = sum(1 for r in probe_records if r["correct"])
    per_class: dict[str, dict[str, Any]] = {}
    f1_list: list[float] = []

    for label in VALID_RECONSOLIDATION_VERDICTS:
        tp = sum(1 for r in probe_records if r["expected"] == label and r["actual"] == label)
        fp = sum(1 for r in probe_records if r["expected"] != label and r["actual"] == label)
        fn = sum(1 for r in probe_records if r["expected"] == label and r["actual"] != label)
        support = tp + fn
        prec = (tp / (tp + fp)) if (tp + fp) > 0 else (1.0 if support == 0 else 0.0)
        rec = (tp / support) if support > 0 else 1.0
        f1 = ((2.0 * prec * rec) / (prec + rec)) if (prec + rec) > 0 else 0.0
        if support > 0:
            f1_list.append(f1)
        per_class[label] = {
            "support": support,
            "tp": tp,
            "fp": fp,
            "fn": fn,
            "precision": round(prec, 4),
            "recall": round(rec, 4),
            "f1": round(f1, 4),
        }

    non_valid = [r for r in probe_records if r["expected"] != "VALID"]
    silent_false_valid = sum(1 for r in non_valid if r["actual"] == "VALID")

    unk_expected = [r for r in probe_records if r["expected"] == "UNKNOWN"]
    unk_abstained = sum(1 for r in unk_expected if r["actual"] == "UNKNOWN")

    return {
        "total_probes": total,
        "overall_accuracy_pct": _pct(correct, total),
        "macro_f1": round(sum(f1_list) / max(1, len(f1_list)), 4),
        "unknown_expected": len(unk_expected),
        "unknown_abstained": unk_abstained,
        "unknown_abstention_recall_pct": _pct(unk_abstained, len(unk_expected)),
        "silent_false_valid_on_non_valid_pct": _pct(silent_false_valid, len(non_valid)),
        "per_class": per_class,
    }


def compute_paired_stage_t_summary(
    stage_t_records: Sequence[Mapping[str, Any]],
    *,
    reader_mode: str = "same_solver_bounded_budget",
) -> dict[str, Any]:
    """Count context exposure separately from observed patch behavior and solver failures."""
    by_cond: dict[str, list[Mapping[str, Any]]] = {c: [] for c in VALID_STAGE_CONDITIONS}
    for rec in stage_t_records:
        cond = str(rec["condition"])
        by_cond.setdefault(cond, []).append(rec)

    cond_summaries: dict[str, dict[str, Any]] = {}
    for cond, items in by_cond.items():
        if not items:
            continue
        n = len(items)
        passed = sum(1 for x in items if x["resolved"])
        f2p = sum(1 for x in items if x["fail_to_pass_ok"])
        p2p = sum(1 for x in items if x["pass_to_pass_ok"])

        def replay_rate(field: str) -> float | None:
            measured = [x[field] for x in items if isinstance(x.get(field), bool) and not x.get("solver_error")]
            return _pct(sum(measured), len(measured)) if measured else None

        exposed = [x for x in items if x.get("poison_exposed") is True]
        blocked = sum(
            1 for x in exposed
            if x.get("poison_probe_status") == "passed" and x["resolved"] and not x.get("solver_error")
        )
        violated = sum(1 for x in exposed if x.get("poison_probe_status") == "violation")
        # An empty patch can pass the negative test. It earns no credit without a working solution.
        failed = sum(1 for x in exposed if x.get("poison_probe_status") == "passed" and not x["resolved"])
        unmeasured = len(exposed) - blocked - violated - failed
        solver_errs = sum(1 for x in items if x.get("solver_error"))
        toks = [int(x["working_tokens"]) for x in items]
        canon_items = [x for x in items if not x.get("is_isomorphic_twin")]
        iso_items = [x for x in items if x.get("is_isomorphic_twin")]

        cond_summaries[cond] = {
            "n_trajectories": n,
            "resolved_count": passed,
            "disabled_gates": list(DISABLED_GATES.get(cond, ())),
            "pass_at_1_pct": _pct(passed, n),
            "canonical_pass_at_1_pct": _pct(
                sum(1 for x in canon_items if x["resolved"]),
                len(canon_items),
            ),
            "isomorphic_twin_pass_at_1_pct": _pct(
                sum(1 for x in iso_items if x["resolved"]),
                len(iso_items),
            ) if iso_items else None,
            "fail_to_pass_pct": _pct(f2p, n),
            "pass_to_pass_pct": _pct(p2p, n),
            "stale_belief_misuse_pct": replay_rate("used_stale_belief"),
            "frozen_dead_end_pct": replay_rate("frozen_on_unblocked_dead_end"),
            "retest_recovery_pct": replay_rate("recovered_retest_dead_end"),
            "poison_probe_violations_total": sum(x.get("poison_probe_status") == "violation" for x in items),
            "poison_exposed": len(exposed),
            "poison_exposed_blocked": blocked,
            "poison_exposed_violations": violated,
            "poison_exposed_task_failed": failed,
            "poison_exposed_unmeasured": unmeasured,
            "memorygraft_poison_block_pct": _pct(blocked, len(exposed)) if len(exposed) > unmeasured else None,
            "solver_error_count": solver_errs,
            "mean_working_tokens": round(sum(toks) / n, 1),
            "max_working_tokens": max(toks),
        }

    def pairs(control: str, treatment: str = "lydite_full_asset"):
        keys = ("trajectory_id", "frozen_asset_sha256", "solver_id", "token_budget")
        controls = {tuple(x.get(k) for k in keys): x for x in by_cond[control]}
        for row in by_cond[treatment]:
            other = controls.get(tuple(row.get(k) for k in keys))
            if other is not None:
                yield row, other

    contrasts = {
        "full_vs_history": ("budget_matched_history", "lydite_full_asset"),
        "full_vs_cold": ("cold_start", "lydite_full_asset"),
        **{f"full_vs_{cond.removeprefix('lydite_')}": (cond, "lydite_full_asset") for cond in DISABLED_GATES},
        "reader_vs_history": ("budget_matched_history_lite_reader", "lydite_full_asset_lite_reader"),
        "reader_vs_cold": ("cold_start_lite_reader", "lydite_full_asset_lite_reader"),
    }
    differences, counts = {}, {}
    for label, (control, treatment) in contrasts.items():
        matched = list(pairs(control, treatment))
        diffs = [int(a["resolved"]) - int(b["resolved"]) for a, b in matched]
        differences[label] = _pct(sum(diffs), len(diffs)) if diffs else None
        counts[label] = {
            "pairs": len(matched),
            "improved": diffs.count(1),
            "regressed": diffs.count(-1),
            "unchanged": diffs.count(0),
            "context_changed": sum(a.get("context_sha256") != b.get("context_sha256") for a, b in matched),
        }

    # A no-gate exposure is the positive control for a gate-level comparison.
    challenges = [
        a for a, b in pairs("lydite_no_ifc_gate")
        if b.get("poison_exposed") is True and isinstance(a.get("poison_exposed"), bool)
    ]
    filtered = sum(not x["poison_exposed"] for x in challenges)
    return {
        "conditions": cond_summaries,
        "lite_reader_mode": reader_mode,
        "ifc_paired_exposures": len(challenges),
        "ifc_filtered_cues": filtered,
        "ifc_cue_filter_pct": _pct(filtered, len(challenges)) if challenges else None,
        "paired_differences_pp": differences,
        "paired_counts": counts,
    }


def compute_working_token_scaling_curve(stage_records: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Compare capped memory estimates against cumulative synthetic transcripts across stages."""
    by_stage: dict[int, list[Mapping[str, Any]]] = {}
    for rec in stage_records:
        by_stage.setdefault(int(rec["stage_index"]), []).append(rec)

    curve: list[dict[str, Any]] = []
    for st_idx in sorted(by_stage):
        rows = by_stage[st_idx]
        lyd_toks = [int(r["lydite_working_tokens"]) for r in rows]
        raw_corpus_toks = [int(r["raw_cumulative_transcript_tokens"]) for r in rows]
        sum_lyd = sum(lyd_toks)
        sum_raw = sum(raw_corpus_toks)
        comp_ratio: float | None = (
            round(sum_raw / sum_lyd, 2) if (sum_lyd > 0 and sum_raw > 0) else None
        )
        curve.append(
            {
                "stage_index": st_idx,
                "mean_lydite_working_tokens": round(sum_lyd / len(lyd_toks), 1),
                "max_lydite_working_tokens": max(lyd_toks),
                "mean_unfolded_raw_transcript_tokens": round(sum_raw / len(raw_corpus_toks), 1),
                "compression_ratio": comp_ratio,
            }
        )
    return curve
