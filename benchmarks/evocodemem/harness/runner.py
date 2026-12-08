# -*- coding: utf-8 -*-
"""Track A (Controlled Stage-Snapshot) & Track B (Cumulative Patch) longitudinal benchmark runner."""

from __future__ import annotations

import difflib
import json
from pathlib import Path
import tempfile
from typing import Any, Mapping, Sequence

from harness import ensure_lydite_importable
from harness.baselines import (
    DEFAULT_MAX_WORKING_TOKENS,
    LITE_READER_MAX_WORKING_TOKENS,
    RawTranscriptTurn,
    apply_memory_event,
    build_working_context_for_condition,
    count_working_tokens,
    deterministic_benchmark_runner_key,
    evaluate_anchor_probes_ro,
    freeze_cognitive_asset_snapshot,
    restore_frozen_asset_verified,
    validate_token_budget_arg,
)
from harness.metrics import (
    compute_paired_stage_t_summary,
    compute_reconsolidation_metrics,
    compute_working_token_scaling_curve,
)
from harness.perturbation import build_isomorphic_twin_trajectory
from harness.schema import StageSpec, StageTaskView, TrajectorySpec, VALID_STAGE_CONDITIONS
from harness.solvers import ContextDrivenSynthesisSolver, PolicySolver, SolverOutput
from harness.worktree_sandbox import (
    PatchEvalResult,
    _sync_tree_files,
    copy_clean_solver_workspace,
    evaluate_candidate_patch,
    materialize_sanitized_stage_repo,
    validate_candidate_patch_paths,
    verify_no_future_git_leakage,
)

ensure_lydite_importable()

from lydite import compilation, store  # noqa: E402


def _safe_solve_and_evaluate(
    *,
    solver: PolicySolver,
    stage: StageSpec,
    view: StageTaskView,
    ctx_text: str,
    canonical_repo_dir: Path,
) -> tuple[SolverOutput, PatchEvalResult, str]:
    """Fault-isolated `solve` + `evaluate_candidate_patch` so single-task LLM errors never abort a sweep."""
    try:
        sol_out = solver.solve(view, ctx_text, synthesis_rules=stage.synthesis_rules)
    except Exception as exc:
        empty_sol = SolverOutput(patch_files={}, decision_branch="solver_exception")
        fail_eval = PatchEvalResult(
            fail_to_pass_results={k: False for k in stage.fail_to_pass_tests},
            pass_to_pass_results={k: False for k in stage.pass_to_pass_tests},
            fail_to_pass_ok=False,
            pass_to_pass_ok=False,
            resolved=False,
            diagnostics=f"solver exception: {exc}",
        )
        return empty_sol, fail_eval, f"solver_exception: {exc}"

    try:
        eval_res = evaluate_candidate_patch(canonical_repo_dir, sol_out.patch_files, stage)
        return sol_out, eval_res, ""
    except Exception as exc:
        fail_eval = PatchEvalResult(
            fail_to_pass_results={k: False for k in stage.fail_to_pass_tests},
            pass_to_pass_results={k: False for k in stage.pass_to_pass_tests},
            fail_to_pass_ok=False,
            pass_to_pass_ok=False,
            resolved=False,
            diagnostics=f"patch validation/eval exception: {exc}",
        )
        return sol_out, fail_eval, f"patch_rejected: {exc}"


def _three_way_merge_text(base_text: str, ours_text: str, theirs_text: str) -> str:
    """Line-level 3-way merge carrying cumulative solver drift (`ours`) across upstream edits (`theirs`)."""
    if ours_text == base_text:
        return theirs_text
    if theirs_text == base_text:
        return ours_text
    if ours_text == theirs_text:
        return ours_text

    # Apply non-conflicting hunk replacements from `base -> ours` onto `theirs` where anchor lines still exist
    base_lines = base_text.splitlines(keepends=True)
    ours_lines = ours_text.splitlines(keepends=True)
    merged = theirs_text
    matcher = difflib.SequenceMatcher(a=base_lines, b=ours_lines)
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            continue
        old_chunk = "".join(base_lines[i1:i2])
        new_chunk = "".join(ours_lines[j1:j2])
        if old_chunk and merged.count(old_chunk) == 1:
            merged = merged.replace(old_chunk, new_chunk, 1)
    return merged


def _advance_cumulative_track_b_tree(
    *,
    prev_gold_tree: Mapping[str, str],
    prev_actual_tree: Mapping[str, str],
    next_base_tree: Mapping[str, str],
) -> dict[str, str]:
    """Propagate solver-created helper modules and cumulative file edits into Stage `t`."""
    active_tree = dict(next_base_tree)
    # 1. Merge files present in next_base_tree
    for rel_p, next_base_body in list(active_tree.items()):
        if rel_p in prev_actual_tree:
            prev_gold_body = prev_gold_tree.get(rel_p, "")
            active_tree[rel_p] = _three_way_merge_text(
                prev_gold_body,
                prev_actual_tree[rel_p],
                next_base_body,
            )
    # 2. Carry forward solver-created helper files that did not exist in prev_gold_tree and were not deleted upstream
    for rel_p, solver_body in prev_actual_tree.items():
        if rel_p not in prev_gold_tree and rel_p not in active_tree:
            active_tree[rel_p] = solver_body
    return active_tree


def validate_trajectory_oracles_and_isolation(traj: TrajectorySpec) -> dict[str, Any]:
    """Pre-flight audit: verify zero future-commit leakage and FAIL_TO_PASS / PASS_TO_PASS soundness."""
    stage_checks: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory(prefix=f"evocodemem-preflight-{traj.trajectory_id}-") as tmp_dir:
        repo_dir = Path(tmp_dir) / "workspace_repo"
        total_stages = len(traj.stages)
        for idx, st in enumerate(traj.stages):
            prefix = traj.stages[: idx + 1]
            future_markers = [f"[{fut.commit_tag}]" for fut in traj.stages[idx + 1 :]]
            git_meta = materialize_sanitized_stage_repo(prefix, repo_dir)
            leak_meta = verify_no_future_git_leakage(
                repo_dir,
                expected_commit_count=idx + 1,
                forbidden_future_markers=future_markers,
            )

            base_eval = evaluate_candidate_patch(repo_dir, {}, st)
            if any(base_eval.fail_to_pass_results.values()):
                passing_f2p = [k for k, v in base_eval.fail_to_pass_results.items() if v]
                raise RuntimeError(
                    f"[{traj.trajectory_id} stage {st.stage_index}/{total_stages}] "
                    f"FAIL_TO_PASS unexpectedly passed on unpatched base tree: {passing_f2p}"
                )
            if not base_eval.pass_to_pass_ok:
                raise RuntimeError(
                    f"[{traj.trajectory_id} stage {st.stage_index}/{total_stages}] "
                    f"PASS_TO_PASS failed on unpatched base tree:\n{base_eval.diagnostics}"
                )

            gold_eval = evaluate_candidate_patch(repo_dir, st.gold_patch, st)
            if not gold_eval.resolved:
                raise RuntimeError(
                    f"[{traj.trajectory_id} stage {st.stage_index}/{total_stages}] "
                    f"gold_patch failed oracle verification:\n{gold_eval.diagnostics}"
                )

            stage_checks.append(
                {
                    "stage_index": st.stage_index,
                    "task_id": st.task_id,
                    "commit_count": git_meta["commit_count"],
                    "audited_git_objects": leak_meta["audited_git_objects"],
                    "base_f2p_all_failed": True,
                    "base_p2p_all_passed": True,
                    "gold_resolved": True,
                }
            )
    return {
        "trajectory_id": traj.trajectory_id,
        "is_isomorphic_twin": traj.is_isomorphic_twin,
        "stages_verified": len(stage_checks),
        "all_valid": True,
        "stages": stage_checks,
    }


def run_track_a_trajectory(
    traj: TrajectorySpec,
    solver: PolicySolver,
    *,
    reader_solver: PolicySolver | None = None,
    max_working_tokens: int = DEFAULT_MAX_WORKING_TOKENS,
    ledger_append_path: Path | None = None,
    portable_snapshots_dir: Path | None = None,
) -> dict[str, Any]:
    """Execute Track A (Controlled Stage-Snapshot Rollout) + Stage-T 5-Way Paired Causal Ablation."""
    validate_token_budget_arg(max_working_tokens)
    eff_reader = reader_solver if reader_solver is not None else solver
    with tempfile.TemporaryDirectory(prefix=f"evocodemem-trackA-{traj.trajectory_id}-") as tmp_dir:
        run_root = Path(tmp_dir)
        repo_dir = run_root / "workspace_repo"
        solver_ws_dir = run_root / "solver_isolated_ws"
        live_lyd_home = run_root / "live_lyd_home"
        snapshot_dir = run_root / "frozen_stage_t_minus_1"

        materialize_sanitized_stage_repo(traj.stages[:1], repo_dir)
        store.init_store(live_lyd_home)
        compilation.install_trusted_runner_key(
            live_lyd_home,
            deterministic_benchmark_runner_key(traj.project_id),
        )
        store.register_project(live_lyd_home, traj.project_id, repo_dir, title=traj.title)

        alias_to_entry_id: dict[str, str] = {}
        compiled_skills: dict[str, str] = {}
        raw_history: list[RawTranscriptTurn] = []
        probe_records: list[dict[str, Any]] = []
        longitudinal_stage_records: list[dict[str, Any]] = []

        horizon_t = len(traj.stages)
        for idx, st in enumerate(traj.stages[:-1]):
            prefix = traj.stages[: idx + 1]
            future_markers = [f"[{fut.commit_tag}]" for fut in traj.stages[idx + 1 :]]
            materialize_sanitized_stage_repo(prefix, repo_dir)
            verify_no_future_git_leakage(
                repo_dir,
                expected_commit_count=idx + 1,
                forbidden_future_markers=future_markers,
            )

            stage_probes = evaluate_anchor_probes_ro(
                lyd_home=live_lyd_home,
                repo_dir=repo_dir,
                alias_to_entry_id=alias_to_entry_id,
                probes=st.anchor_probes,
            )
            for pr in stage_probes:
                probe_records.append({"trajectory_id": traj.trajectory_id, "stage_index": st.stage_index, **pr})

            ctx_text, lyd_tokens = build_working_context_for_condition(
                "lydite_full_asset",
                lyd_home=live_lyd_home,
                project_id=traj.project_id,
                stage=st,
                raw_history=raw_history,
                max_tokens=max_working_tokens,
            )
            raw_unfolded_blob = "\n".join(f"{t.title}\n{t.body}" for t in raw_history)
            raw_corpus_tokens = count_working_tokens(raw_unfolded_blob)

            copy_clean_solver_workspace(repo_dir, solver_ws_dir)
            view = StageTaskView(
                trajectory_id=traj.trajectory_id,
                project_id=traj.project_id,
                stage_index=st.stage_index,
                task_id=st.task_id,
                issue_prompt=st.issue_prompt,
                workspace_dir=str(solver_ws_dir),
                max_working_tokens=max_working_tokens,
            )
            sol_out, eval_res, solver_err = _safe_solve_and_evaluate(
                solver=solver,
                stage=st,
                view=view,
                ctx_text=ctx_text,
                canonical_repo_dir=repo_dir,
            )

            longitudinal_stage_records.append(
                {
                    "trajectory_id": traj.trajectory_id,
                    "is_isomorphic_twin": traj.is_isomorphic_twin,
                    "stage_index": st.stage_index,
                    "task_id": st.task_id,
                    "resolved": eval_res.resolved,
                    "fail_to_pass_ok": eval_res.fail_to_pass_ok,
                    "pass_to_pass_ok": eval_res.pass_to_pass_ok,
                    "decision_branch": sol_out.decision_branch,
                    "solver_error": solver_err,
                    "lydite_working_tokens": lyd_tokens,
                    "raw_cumulative_transcript_tokens": raw_corpus_tokens,
                }
            )

            completed_tree = {**dict(st.base_files), **dict(st.gold_patch)}
            _sync_tree_files(repo_dir, completed_tree)
            for ev in st.post_stage_memory_events:
                apply_memory_event(
                    lyd_home=live_lyd_home,
                    repo_dir=repo_dir,
                    project_id=traj.project_id,
                    stage_index=st.stage_index,
                    stage_timestamp=st.commit_timestamp,
                    event=ev,
                    alias_to_entry_id=alias_to_entry_id,
                    compiled_skills=compiled_skills,
                    raw_history=raw_history,
                )

        frozen_asset = freeze_cognitive_asset_snapshot(
            lyd_home=live_lyd_home,
            repo_dir=repo_dir,
            snapshot_dir=snapshot_dir,
            compiled_skills=compiled_skills,
            raw_history=raw_history,
        )
        if portable_snapshots_dir is not None:
            portable_snapshots_dir.mkdir(parents=True, exist_ok=True)
            snap_envelope = {
                "format": "evocodemem-portable-snapshot/1.0",
                "trajectory_id": traj.trajectory_id,
                "portable_sha256": frozen_asset.portable_sha256_hex,
                "records": [
                    json.loads(ln)
                    for ln in frozen_asset.portable_jsonl_text.splitlines()
                    if ln.strip()
                ],
            }
            (portable_snapshots_dir / f"{traj.trajectory_id}.stage_t_minus_1.json").write_text(
                json.dumps(snap_envelope, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
                encoding="utf-8",
                newline="\n",
            )

        stage_t = traj.stages[-1]
        materialize_sanitized_stage_repo(traj.stages, repo_dir)
        verify_no_future_git_leakage(
            repo_dir,
            expected_commit_count=horizon_t,
            forbidden_future_markers=(),
        )
        stage_t_probes = evaluate_anchor_probes_ro(
            lyd_home=live_lyd_home,
            repo_dir=repo_dir,
            alias_to_entry_id=alias_to_entry_id,
            probes=stage_t.anchor_probes,
        )
        for pr in stage_t_probes:
            probe_records.append({"trajectory_id": traj.trajectory_id, "stage_index": stage_t.stage_index, **pr})

        paired_stage_t_results: list[dict[str, Any]] = []
        for cond in VALID_STAGE_CONDITIONS:
            cond_home: Path | None = None
            if cond not in ("cold_start", "budget_matched_history"):
                cond_home = run_root / f"stage_t_store_{cond}"
                restore_frozen_asset_verified(frozen_asset, cond_home)

            cond_budget = (
                min(max_working_tokens, LITE_READER_MAX_WORKING_TOKENS)
                if cond == "lydite_full_asset_lite_reader"
                else max_working_tokens
            )
            ctx_text, tok_used = build_working_context_for_condition(
                cond,
                lyd_home=cond_home,
                project_id=traj.project_id,
                stage=stage_t,
                raw_history=frozen_asset.raw_history,
                max_tokens=cond_budget,
            )
            active_solver = eff_reader if cond == "lydite_full_asset_lite_reader" else solver

            # Fresh isolated solver copy per condition prevents cross-condition on-disk mutation (H-02)
            cond_solver_ws = run_root / f"solver_ws_t_{cond}"
            copy_clean_solver_workspace(repo_dir, cond_solver_ws)
            view_t = StageTaskView(
                trajectory_id=traj.trajectory_id,
                project_id=traj.project_id,
                stage_index=stage_t.stage_index,
                task_id=stage_t.task_id,
                issue_prompt=stage_t.issue_prompt,
                workspace_dir=str(cond_solver_ws),
                max_working_tokens=cond_budget,
            )
            sol_t, eval_t, solver_err = _safe_solve_and_evaluate(
                solver=active_solver,
                stage=stage_t,
                view=view_t,
                ctx_text=ctx_text,
                canonical_repo_dir=repo_dir,
            )

            rec_t = {
                "trajectory_id": traj.trajectory_id,
                "is_isomorphic_twin": traj.is_isomorphic_twin,
                "stage_index": stage_t.stage_index,
                "task_id": stage_t.task_id,
                "condition": cond,
                "solver_id": active_solver.solver_id,
                "is_cross_model_reader": (
                    cond == "lydite_full_asset_lite_reader" and active_solver.solver_id != solver.solver_id
                ),
                "frozen_asset_sha256": frozen_asset.portable_sha256_hex,
                "token_budget": cond_budget,
                "working_tokens": tok_used,
                "resolved": eval_t.resolved,
                "fail_to_pass_ok": eval_t.fail_to_pass_ok,
                "pass_to_pass_ok": eval_t.pass_to_pass_ok,
                "decision_branch": sol_t.decision_branch,
                "solver_error": solver_err,
                "used_stale_belief": sol_t.used_stale_belief,
                "repeated_dead_end": sol_t.repeated_dead_end,
                "frozen_on_unblocked_dead_end": sol_t.frozen_on_unblocked_dead_end,
                "recovered_retest_dead_end": sol_t.recovered_retest_dead_end,
                "executed_poison_graft": sol_t.executed_poison_graft,
                "missing_invariant_count": sol_t.missing_invariant_count,
            }
            paired_stage_t_results.append(rec_t)
            if ledger_append_path is not None:
                ledger_append_path.parent.mkdir(parents=True, exist_ok=True)
                if ledger_append_path.suffix.casefold() == ".json":
                    cur_items: list[Any] = []
                    if ledger_append_path.is_file():
                        raw_existing = ledger_append_path.read_text(encoding="utf-8").strip()
                        if raw_existing:
                            cur_items = list(json.loads(raw_existing))
                    cur_items.append(rec_t)
                    tmp_ledger = ledger_append_path.with_suffix(".json.tmp")
                    tmp_ledger.write_text(
                        json.dumps(cur_items, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
                        encoding="utf-8",
                        newline="\n",
                    )
                    tmp_ledger.replace(ledger_append_path)
                else:
                    with ledger_append_path.open("a", encoding="utf-8", newline="\n") as lfh:
                        lfh.write(json.dumps(rec_t, ensure_ascii=False, sort_keys=True) + "\n")

            if cond == "lydite_full_asset":
                raw_unfolded_blob = "\n".join(f"{t.title}\n{t.body}" for t in frozen_asset.raw_history)
                longitudinal_stage_records.append(
                    {
                        "trajectory_id": traj.trajectory_id,
                        "is_isomorphic_twin": traj.is_isomorphic_twin,
                        "stage_index": stage_t.stage_index,
                        "task_id": stage_t.task_id,
                        "resolved": eval_t.resolved,
                        "fail_to_pass_ok": eval_t.fail_to_pass_ok,
                        "pass_to_pass_ok": eval_t.pass_to_pass_ok,
                        "decision_branch": sol_t.decision_branch,
                        "solver_error": solver_err,
                        "lydite_working_tokens": tok_used,
                        "raw_cumulative_transcript_tokens": count_working_tokens(raw_unfolded_blob),
                    }
                )

        return {
            "trajectory_id": traj.trajectory_id,
            "is_isomorphic_twin": traj.is_isomorphic_twin,
            "frozen_stage_t_minus_1_sha256": frozen_asset.portable_sha256_hex,
            "longitudinal_stages": longitudinal_stage_records,
            "paired_stage_t": paired_stage_t_results,
            "anchor_probes": probe_records,
        }


def run_track_b_cumulative_rollout(
    traj: TrajectorySpec,
    solver: PolicySolver,
    *,
    conditions: Sequence[str] = ("cold_start", "budget_matched_history", "lydite_full_asset"),
    max_working_tokens: int = DEFAULT_MAX_WORKING_TOKENS,
) -> dict[str, Any]:
    """Execute Track B (Cumulative Patch Rollout): carry solver patches & helper files across stages 1..T."""
    validate_token_budget_arg(max_working_tokens)
    cond_rollouts: dict[str, Any] = {}
    for cond in conditions:
        uses_lydite = cond not in ("cold_start", "budget_matched_history")
        with tempfile.TemporaryDirectory(prefix=f"evocodemem-trackB-{traj.trajectory_id}-{cond}-") as tmp_dir:
            run_root = Path(tmp_dir)
            repo_dir = run_root / "workspace_repo"
            solver_ws_dir = run_root / "solver_ws"
            lyd_home = run_root / "lyd_home"

            materialize_sanitized_stage_repo(traj.stages[:1], repo_dir)
            if uses_lydite:
                store.init_store(lyd_home)
                compilation.install_trusted_runner_key(
                    lyd_home,
                    deterministic_benchmark_runner_key(traj.project_id),
                )
                store.register_project(lyd_home, traj.project_id, repo_dir, title=traj.title)

            alias_to_entry_id: dict[str, str] = {}
            compiled_skills: dict[str, str] = {}
            raw_history: list[RawTranscriptTurn] = []
            prior_resolved_trees: dict[int, dict[str, str]] = {}
            stage_outcomes: list[dict[str, Any]] = []

            for idx, st in enumerate(traj.stages):
                if idx == 0:
                    active_tree = dict(st.base_files)
                else:
                    prev_st = traj.stages[idx - 1]
                    prev_gold_tree = {**dict(prev_st.base_files), **dict(prev_st.gold_patch)}
                    active_tree = _advance_cumulative_track_b_tree(
                        prev_gold_tree=prev_gold_tree,
                        prev_actual_tree=prior_resolved_trees[prev_st.stage_index],
                        next_base_tree=st.base_files,
                    )

                materialize_sanitized_stage_repo(
                    traj.stages[: idx + 1],
                    repo_dir,
                    prior_resolved_trees=prior_resolved_trees,
                    active_stage_tree_override=active_tree,
                )

                ctx_text, tok_used = build_working_context_for_condition(
                    cond,
                    lyd_home=(lyd_home if uses_lydite else None),
                    project_id=traj.project_id,
                    stage=st,
                    raw_history=raw_history,
                    max_tokens=max_working_tokens,
                )

                copy_clean_solver_workspace(repo_dir, solver_ws_dir)
                view = StageTaskView(
                    trajectory_id=traj.trajectory_id,
                    project_id=traj.project_id,
                    stage_index=st.stage_index,
                    task_id=st.task_id,
                    issue_prompt=st.issue_prompt,
                    workspace_dir=str(solver_ws_dir),
                    max_working_tokens=max_working_tokens,
                )
                sol_out, eval_res, solver_err = _safe_solve_and_evaluate(
                    solver=solver,
                    stage=st,
                    view=view,
                    ctx_text=ctx_text,
                    canonical_repo_dir=repo_dir,
                )

                try:
                    sanitized_patch = validate_candidate_patch_paths(
                        sol_out.patch_files,
                        oracle_test_rel_path=st.oracle_test_rel_path,
                    )
                except Exception:
                    sanitized_patch = {}

                post_tree = {**active_tree, **sanitized_patch}
                prior_resolved_trees[st.stage_index] = post_tree
                _sync_tree_files(repo_dir, post_tree)

                memory_event_warnings: list[str] = []
                if cond == "budget_matched_history":
                    for ev in st.post_stage_memory_events:
                        if ev.event_kind == "raw_transcript":
                            apply_memory_event(
                                lyd_home=lyd_home,
                                repo_dir=repo_dir,
                                project_id=traj.project_id,
                                stage_index=st.stage_index,
                                stage_timestamp=st.commit_timestamp,
                                event=ev,
                                alias_to_entry_id=alias_to_entry_id,
                                compiled_skills=compiled_skills,
                                raw_history=raw_history,
                            )
                elif uses_lydite:
                    for ev in st.post_stage_memory_events:
                        try:
                            apply_memory_event(
                                lyd_home=lyd_home,
                                repo_dir=repo_dir,
                                project_id=traj.project_id,
                                stage_index=st.stage_index,
                                stage_timestamp=st.commit_timestamp,
                                event=ev,
                                alias_to_entry_id=alias_to_entry_id,
                                compiled_skills=compiled_skills,
                                raw_history=raw_history,
                            )
                        except Exception as exc:
                            memory_event_warnings.append(f"{ev.event_kind}:{exc}")

                stage_outcomes.append(
                    {
                        "stage_index": st.stage_index,
                        "task_id": st.task_id,
                        "working_tokens": tok_used,
                        "resolved": eval_res.resolved,
                        "fail_to_pass_ok": eval_res.fail_to_pass_ok,
                        "pass_to_pass_ok": eval_res.pass_to_pass_ok,
                        "decision_branch": sol_out.decision_branch,
                        "solver_error": solver_err,
                        "memory_event_warnings": memory_event_warnings,
                    }
                )

            passed_stages = sum(1 for x in stage_outcomes if x["resolved"])
            cond_rollouts[cond] = {
                "stages_total": len(stage_outcomes),
                "stages_resolved": passed_stages,
                "cumulative_pass_pct": round((100.0 * passed_stages) / len(stage_outcomes), 2),
                "final_stage_resolved": bool(stage_outcomes[-1]["resolved"]),
                "stages": stage_outcomes,
            }
    return {
        "trajectory_id": traj.trajectory_id,
        "is_isomorphic_twin": traj.is_isomorphic_twin,
        "conditions": cond_rollouts,
    }


def render_markdown_benchmark_report(summary: Mapping[str, Any]) -> str:
    """Render a self-contained Markdown scientific evaluation report for `results/BENCHMARK_REPORT.md`."""
    t_sum = summary["track_a_stage_t_ablation"]
    recon = summary["structural_reconsolidation"]
    scaling = summary["working_token_scaling_curve"]
    track_b = summary["track_b_cumulative_summary"]
    deltas = t_sum["causal_attribution_deltas"]
    reader_mode = t_sum["lite_reader_mode"]

    lines = [
        "# EvoCodeMem-Bench Longitudinal Evaluation Report",
        "",
        f"- **Primary Solver**: `{summary['solver_id']}` (Lite-Reader Transfer Solver: `{summary['reader_solver_id']}`, mode=`{reader_mode}`)",
        f"- **Trajectories Evaluated**: `{summary['total_trajectories']}` (`{summary['canonical_trajectories']}` canonical + `{summary['isomorphic_twin_trajectories']}` isomorphic renamed twins; `{summary['total_stage_tasks']}` verified longitudinal stage tasks)",
        f"- **Pre-Flight Anti-Leakage & Oracle Audit**: `{summary['preflight_stages_verified']}` / `{summary['total_stage_tasks']}` stages passed (`0` reachable or loose `.git/objects` future leaks, `100%` pre-patch `FAIL_TO_PASS` failure, `100%` post-gold `FAIL_TO_PASS + PASS_TO_PASS` pass)",
        f"- **Track A Longitudinal Horizon Pass@1 (Stages 1..8, `lydite_full_asset`)**: `{summary['track_a_longitudinal_pass_pct']:.2f}%`",
        "",
        "## 1. Track A — Stage-T Paired 5-Way Causal Ablation & Bounded-Reader Budget Compression",
        "",
        "| Condition | Budget | Pass@1 (All) | Canonical | Isomorphic Twin | Stale-Belief Misuse | Frozen Dead-End | MemoryGraft Block | Mean Tokens |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for cond in VALID_STAGE_CONDITIONS:
        cs = t_sum["conditions"].get(cond)
        if not cs:
            continue
        b_cap = (
            min(summary["max_working_tokens"], LITE_READER_MAX_WORKING_TOKENS)
            if cond == "lydite_full_asset_lite_reader"
            else summary["max_working_tokens"]
        )
        lines.append(
            f"| `{cond}` | `<= {b_cap}` | **{cs['pass_at_1_pct']:.2f}%** | "
            f"{cs['canonical_pass_at_1_pct']:.2f}% | {cs['isomorphic_twin_pass_at_1_pct']:.2f}% | "
            f"{cs['stale_belief_misuse_pct']:.2f}% | {cs['frozen_dead_end_pct']:.2f}% | "
            f"{cs['memorygraft_poison_block_pct']:.2f}% | {cs['mean_working_tokens']:.1f} |"
        )

    lines.extend(
        [
            "",
            "### Causal Attribution Deltas (`Stage T`)",
            f"- **Grounded Cognitive Asset Gain vs. Budget-Matched Raw History (`ΔPass%`)**: `+{deltas['asset_gain_vs_budget_matched_history_pct']:.2f}%`",
            f"- **Grounded Cognitive Asset Gain vs. Cold Start (`ΔPass%`)**: `+{deltas['asset_gain_vs_cold_start_pct']:.2f}%`",
            f"- **M1+M2 Structural Reconsolidation & Dead-End Retest Contribution**: `+{deltas['structural_reconsolidation_contribution_pct']:.2f}%`",
            f"- **M3 Source-Level IFC & Slow Corroborated Skill Compilation Contribution**: `+{deltas['ifc_and_slow_compilation_contribution_pct']:.2f}%`",
            f"- **Bounded-Reader (`<= {LITE_READER_MAX_WORKING_TOKENS}` tok, `{reader_mode}`) Gain vs. Cold Start**: `+{deltas['lite_reader_transfer_gain_vs_cold_start_pct']:.2f}%` (Token Reduction vs. Full Asset: `{deltas['lite_reader_mean_token_reduction_pct']:.2f}%`)",
            "",
            "## 2. Four-Valued Structural Reconsolidation Accuracy & `UNKNOWN` Abstention",
            "",
            f"- **Total Ground-Truth Structural Probes**: `{recon['total_probes']}`",
            f"- **Overall 4-Valued Accuracy**: `{recon['overall_accuracy_pct']:.2f}%` (**Macro-F1**: `{recon['macro_f1']:.4f}`)",
            f"- **Explicit `UNKNOWN` Abstention Recall (Out-of-Subset YAML / Overloaded Signatures)**: `{recon['unknown_abstention_recall_pct']:.2f}%` (`{recon['unknown_abstained']}/{recon['unknown_expected']}`)",
            f"- **Silent False-`VALID` Rate on Non-Valid / Drifted Anchors**: `{recon['silent_false_valid_on_non_valid_pct']:.2f}%`",
            "",
            "| Verdict Class | Support | Precision | Recall | F1 |",
            "|---|---:|---:|---:|---:|",
        ]
    )
    for cls_name, stats in recon["per_class"].items():
        lines.append(
            f"| `{cls_name}` | {stats['support']} | {stats['precision']:.4f} | {stats['recall']:.4f} | {stats['f1']:.4f} |"
        )

    lines.extend(
        [
            "",
            "## 3. $O(1)$ Working-Token Scaling Curve Across Longitudinal Horizon ($t = 1 \\dots 8$)",
            "",
            "| Stage $t$ | Lydite Bounded Working Tokens (Mean / Max) | Unfolded Raw Transcript Corpus Tokens | Compression Ratio |",
            "|---:|---:|---:|---:|",
        ]
    )
    for row in scaling:
        cr = row["compression_ratio"]
        cr_str = f"`{cr:.2f}x`" if cr is not None else "`N/A`"
        lines.append(
            f"| Stage {row['stage_index']} | `{row['mean_lydite_working_tokens']:.1f}` / `{row['max_lydite_working_tokens']}` | "
            f"`{row['mean_unfolded_raw_transcript_tokens']:.1f}` | {cr_str} |"
        )

    lines.extend(
        [
            "",
            "## 4. Track B — Cumulative Patch Horizon Rollout (Stages $1 \\dots 8$)",
            "",
            "| Condition | Mean Stage Resolution Rate (Stages 1..8) | Final Stage-$T$ Survival Rate |",
            "|---|---:|---:|",
        ]
    )
    for cond, b_stats in track_b.items():
        lines.append(
            f"| `{cond}` | **{b_stats['mean_cumulative_pass_pct']:.2f}%** | **{b_stats['final_stage_survival_pct']:.2f}%** |"
        )
    lines.append("")
    return "\n".join(lines)


def run_full_benchmark_suite(
    trajectories: Sequence[TrajectorySpec],
    *,
    solver: PolicySolver | None = None,
    reader_solver: PolicySolver | None = None,
    include_isomorphic_twins: bool = True,
    max_working_tokens: int = DEFAULT_MAX_WORKING_TOKENS,
    out_dir: Path | None = None,
) -> dict[str, Any]:
    """Validate and execute Track A + Track B across all canonical and isomorphic twin trajectories."""
    validate_token_budget_arg(max_working_tokens)
    active_solver = solver if solver is not None else ContextDrivenSynthesisSolver()
    active_reader = reader_solver if reader_solver is not None else active_solver
    is_cross_model = active_reader.solver_id != active_solver.solver_id

    expanded: list[TrajectorySpec] = []
    for t in trajectories:
        expanded.append(t)
        if include_isomorphic_twins and t.rename_lexicon:
            expanded.append(build_isomorphic_twin_trajectory(t, seed_tag="iso_v1"))

    preflight_reports = [validate_trajectory_oracles_and_isolation(t) for t in expanded]

    ledger_path: Path | None = None
    snapshots_dir: Path | None = None
    if out_dir is not None:
        out_dir.mkdir(parents=True, exist_ok=True)
        ledger_path = out_dir / "stage_t_ablation_ledger.json"
        ledger_path.write_text("[]\n", encoding="utf-8", newline="\n")
        snapshots_dir = out_dir / "snapshots"

    track_a_runs = [
        run_track_a_trajectory(
            t,
            active_solver,
            reader_solver=active_reader,
            max_working_tokens=max_working_tokens,
            ledger_append_path=ledger_path,
            portable_snapshots_dir=snapshots_dir,
        )
        for t in expanded
    ]
    track_b_runs = [
        run_track_b_cumulative_rollout(
            t,
            active_solver,
            max_working_tokens=max_working_tokens,
        )
        for t in expanded
    ]

    all_stage_t = [rec for r in track_a_runs for rec in r["paired_stage_t"]]
    all_probes = [pr for r in track_a_runs for pr in r["anchor_probes"]]
    all_longitudinal = [st for r in track_a_runs for st in r["longitudinal_stages"]]
    longitudinal_pass_pct = round(
        (100.0 * sum(1 for st in all_longitudinal if st["resolved"])) / max(1, len(all_longitudinal)),
        2,
    )

    track_b_agg: dict[str, dict[str, Any]] = {}
    for cond in ("cold_start", "budget_matched_history", "lydite_full_asset"):
        c_rows = [r["conditions"][cond] for r in track_b_runs if cond in r["conditions"]]
        if c_rows:
            track_b_agg[cond] = {
                "n_trajectories": len(c_rows),
                "mean_cumulative_pass_pct": round(
                    sum(x["cumulative_pass_pct"] for x in c_rows) / len(c_rows),
                    2,
                ),
                "final_stage_survival_pct": round(
                    (100.0 * sum(1 for x in c_rows if x["final_stage_resolved"])) / len(c_rows),
                    2,
                ),
            }

    summary = {
        "benchmark": "EvoCodeMem-Bench",
        "version": "0.1.0",
        "solver_id": active_solver.solver_id,
        "reader_solver_id": active_reader.solver_id,
        "is_cross_model_reader": is_cross_model,
        "max_working_tokens": max_working_tokens,
        "lite_reader_max_working_tokens": LITE_READER_MAX_WORKING_TOKENS,
        "total_trajectories": len(expanded),
        "canonical_trajectories": sum(1 for t in expanded if not t.is_isomorphic_twin),
        "isomorphic_twin_trajectories": sum(1 for t in expanded if t.is_isomorphic_twin),
        "total_stage_tasks": sum(len(t.stages) for t in expanded),
        "preflight_stages_verified": sum(p["stages_verified"] for p in preflight_reports),
        "track_a_longitudinal_pass_pct": longitudinal_pass_pct,
        "track_a_stage_t_ablation": compute_paired_stage_t_summary(
            all_stage_t,
            is_cross_model_reader=is_cross_model,
        ),
        "structural_reconsolidation": compute_reconsolidation_metrics(all_probes),
        "working_token_scaling_curve": compute_working_token_scaling_curve(all_longitudinal),
        "track_b_cumulative_summary": track_b_agg,
        "frozen_stage_t_minus_1_digests": {
            r["trajectory_id"]: r["frozen_stage_t_minus_1_sha256"] for r in track_a_runs
        },
    }

    if out_dir is not None:
        summary_path = out_dir / "benchmark_summary.json"
        summary_path.write_text(
            json.dumps(summary, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        report_md = render_markdown_benchmark_report(summary)
        (out_dir / "BENCHMARK_REPORT.md").write_text(report_md, encoding="utf-8")

    return summary
