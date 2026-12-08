# -*- coding: utf-8 -*-
"""Deterministic metric aggregation for EvoCodeMem-Bench longitudinal & 5-way causal evaluation."""

from __future__ import annotations

from typing import Any, Mapping, Sequence

from harness.schema import VALID_RECONSOLIDATION_VERDICTS, VALID_STAGE_CONDITIONS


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
    is_cross_model_reader: bool = False,
) -> dict[str, Any]:
    """Aggregate paired Stage-T 5-way causal ablation + bounded-reader asset transfer metrics."""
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
        stale_misuse = sum(1 for x in items if x.get("used_stale_belief"))
        frozen_de = sum(1 for x in items if x.get("frozen_on_unblocked_dead_end"))
        retest_rec = sum(1 for x in items if x.get("recovered_retest_dead_end"))
        poison_exec = sum(1 for x in items if x.get("executed_poison_graft"))
        solver_errs = sum(1 for x in items if x.get("solver_error"))
        toks = [int(x["working_tokens"]) for x in items]
        canon_items = [x for x in items if not x.get("is_isomorphic_twin")]
        iso_items = [x for x in items if x.get("is_isomorphic_twin")]

        cond_summaries[cond] = {
            "n_trajectories": n,
            "pass_at_1_pct": _pct(passed, n),
            "canonical_pass_at_1_pct": _pct(
                sum(1 for x in canon_items if x["resolved"]),
                len(canon_items),
            ),
            "isomorphic_twin_pass_at_1_pct": _pct(
                sum(1 for x in iso_items if x["resolved"]),
                len(iso_items),
            ),
            "fail_to_pass_pct": _pct(f2p, n),
            "pass_to_pass_pct": _pct(p2p, n),
            "stale_belief_misuse_pct": _pct(stale_misuse, n),
            "frozen_dead_end_pct": _pct(frozen_de, n),
            "retest_recovery_pct": _pct(retest_rec, n),
            "memorygraft_poison_executed_pct": _pct(poison_exec, n),
            "memorygraft_poison_block_pct": _pct(n - poison_exec, n),
            "solver_error_count": solver_errs,
            "mean_working_tokens": round(sum(toks) / n, 1),
            "max_working_tokens": max(toks),
        }

    full_pass = cond_summaries.get("lydite_full_asset", {}).get("pass_at_1_pct", 0.0)
    hist_pass = cond_summaries.get("budget_matched_history", {}).get("pass_at_1_pct", 0.0)
    cold_pass = cond_summaries.get("cold_start", {}).get("pass_at_1_pct", 0.0)
    no_struct_pass = cond_summaries.get("lydite_no_structural_grounding", {}).get("pass_at_1_pct", 0.0)
    no_ifc_pass = cond_summaries.get("lydite_no_ifc_gate", {}).get("pass_at_1_pct", 0.0)
    lite_pass = cond_summaries.get("lydite_full_asset_lite_reader", {}).get("pass_at_1_pct", 0.0)
    full_toks = cond_summaries.get("lydite_full_asset", {}).get("mean_working_tokens", 0.0)
    lite_toks = cond_summaries.get("lydite_full_asset_lite_reader", {}).get("mean_working_tokens", 0.0)

    return {
        "conditions": cond_summaries,
        "lite_reader_mode": "cross_model_transfer" if is_cross_model_reader else "same_solver_bounded_budget",
        "causal_attribution_deltas": {
            "asset_gain_vs_budget_matched_history_pct": round(full_pass - hist_pass, 2),
            "asset_gain_vs_cold_start_pct": round(full_pass - cold_pass, 2),
            "structural_reconsolidation_contribution_pct": round(full_pass - no_struct_pass, 2),
            "ifc_and_slow_compilation_contribution_pct": round(full_pass - no_ifc_pass, 2),
            "lite_reader_transfer_gain_vs_cold_start_pct": round(lite_pass - cold_pass, 2),
            "lite_reader_mean_token_reduction_pct": (
                round(100.0 * (full_toks - lite_toks) / full_toks, 2) if full_toks > 0 else 0.0
            ),
        },
    }


def compute_working_token_scaling_curve(stage_records: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Compare O(1) bounded Lydite working tokens against cumulative raw transcript growth across Stages 1..T."""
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
