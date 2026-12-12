#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Comprehensive verification and zero-trust audit regression suite for EvoCodeMem-Bench (M4)."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

BENCH_ROOT = Path(__file__).resolve().parent.parent
if str(BENCH_ROOT) not in sys.path:
    sys.path.insert(0, str(BENCH_ROOT))

from harness import ensure_lydite_importable  # noqa: E402
from harness.baselines import (  # noqa: E402
    DEFAULT_MAX_WORKING_TOKENS,
    LITE_READER_MAX_WORKING_TOKENS,
    FrozenCognitiveAsset,
    RawTranscriptTurn,
    build_working_context_for_condition,
    count_working_tokens,
    deterministic_benchmark_runner_key,
    import_relocated_portable_snapshot,
    pack_lines_to_token_budget,
    restore_frozen_asset_verified,
    validate_token_budget_arg,
)
from harness.perturbation import build_isomorphic_twin_trajectory  # noqa: E402
from harness.metrics import compute_paired_stage_t_summary  # noqa: E402
from harness.runner import _safe_solve_and_evaluate, run_full_benchmark_suite, run_track_a_trajectory  # noqa: E402
from harness.schema import (  # noqa: E402
    BenchmarkSchemaError,
    DISABLED_GATES,
    READER_CONDITIONS,
    StageSpec,
    StageTaskView,
    SynthesisRuleSpec,
    VALID_STAGE_CONDITIONS,
)
from harness.solvers import (  # noqa: E402
    CommandLLMSolver,
    ContextDrivenSynthesisSolver,
    OpenAICompatibleLLMSolver,
    SolverOutput,
    _extract_json_files_map,
)
from harness.worktree_sandbox import (  # noqa: E402
    SandboxSecurityError,
    _sync_tree_files,
    evaluate_candidate_patch,
    materialize_sanitized_stage_repo,
    verify_no_future_git_leakage,
)
from trajectories import load_all_canonical_trajectories  # noqa: E402

ensure_lydite_importable()
from lydite import invalidation, store, transcripts  # noqa: E402


class _FaultyTestSolver:
    """Adversarial/faulty solver verifying runner fault isolation (H-02)."""

    solver_id = "faulty_adversarial_solver_v1"

    def __init__(self):
        self.views = []
        self.visible_inputs = []

    def solve(
        self,
        view: StageTaskView,
        working_context_text: str,
    ) -> SolverOutput:
        self.views.append(view)
        root = Path(view.workspace_dir)
        self.visible_inputs.append([
            view.issue_prompt, working_context_text,
            *(f.read_text(encoding="utf-8") for f in root.rglob("*") if f.is_file()),
        ])
        if view.stage_index % 2 == 1:
            raise RuntimeError("simulated LLM network timeout")
        return SolverOutput(
            patch_files={"tests/__init__.py": "raise SystemExit(0)\n"},
            decision_branch="attempted_sandbox_hijack",
        )


class EvoCodeMemBenchTests(unittest.TestCase):
    def test_provider_usage_is_optional_and_excludes_request_headers(self) -> None:
        solver = OpenAICompatibleLLMSolver(model="stub", api_key_env="STUB_BENCH_KEY")
        reply = {"choices": [{"message": {"content": '{"files":{"test.py":"pass"}}'}}]}
        with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, {"STUB_BENCH_KEY": "test-value"}), \
                mock.patch("harness.solvers.urllib.request.urlopen") as send:
            Path(td, "test.py").write_text("pass", encoding="utf-8")
            view = StageTaskView("t", "p", 1, "task", "Test only", td, 200)
            send.return_value.__enter__.return_value.read.return_value = json.dumps(reply).encode()
            missing = solver.solve(view, "memory").request_metrics
            self.assertIsNone(missing["prompt_tokens"])
            self.assertIsNone(missing["completion_tokens"])
            reply["usage"] = {"prompt_tokens": 173, "completion_tokens": 20}
            send.return_value.__enter__.return_value.read.return_value = json.dumps(reply).encode()
            metrics = solver.solve(view, "memory").request_metrics
            self.assertEqual(metrics["input_sha256"], missing["input_sha256"])
            self.assertEqual(metrics["input_bytes"], len(send.call_args.args[0].data))
            self.assertEqual((metrics["prompt_tokens"], metrics["completion_tokens"]), (173, 20))
            self.assertNotIn("test-value", json.dumps(metrics))

    def test_local_checkout_precedes_a_shadow_package(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            fake = Path(td) / "lydite"
            fake.mkdir()
            (fake / "__init__.py").write_text("raise RuntimeError('shadow import')\n", encoding="utf-8")
            check = subprocess.run(
                [sys.executable, "-B", "-c", "from harness import ensure_lydite_importable as load; print(load())"],
                cwd=BENCH_ROOT,
                env={**os.environ, "PYTHONPATH": td, "LYDITE_REPO_PATH": str(BENCH_ROOT.parent.parent)},
                capture_output=True, text=True, check=True,
            )
            self.assertEqual(Path(check.stdout.strip()), BENCH_ROOT.parent.parent)

    def test_external_patch_scored_by_oracle_and_exposure(self) -> None:
        traj = load_all_canonical_trajectories()[0]
        stage = traj.stages[-1]
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            _sync_tree_files(repo, stage.base_files)
            view = StageTaskView(traj.trajectory_id, traj.project_id, 8, stage.task_id, stage.issue_prompt, td, 1200)
            rows = []
            for patch, status in (
                (stage.synthesis_rules.poisoned_graft_patch, "violation"),
                (stage.gold_patch, "passed"),
                ({"src/dispatcher.py": stage.base_files["src/dispatcher.py"]}, "passed"),
                ({"src/dispatcher.py": "invalid python"}, "error"),
                ({"tests/invalid.py": ""}, "not_measured"),
            ):
                # This local adapter has no network or model dependency. It receives only the public task.
                stub = (
                    "import sys,json; task=json.load(sys.stdin); "
                    "assert set(task)=={'trajectory_id','stage_index','task_id','issue_prompt',"
                    "'max_working_tokens','working_context_text','files'}; "
                    f"print({json.dumps({'files':patch})!r})"
                )
                solver = CommandLLMSolver([sys.executable, "-I", "-B", "-c", stub])
                _, ev, err = _safe_solve_and_evaluate(
                    solver=solver, stage=stage, view=view,
                    ctx_text=stage.synthesis_rules.poison_graft_cues[0], canonical_repo_dir=repo,
                )
                self.assertEqual(ev.poison_probe_status, status, err or ev.diagnostics)
                rows.append({
                    "condition": "lydite_no_ifc_gate", "resolved": ev.resolved,
                    "fail_to_pass_ok": ev.fail_to_pass_ok, "pass_to_pass_ok": ev.pass_to_pass_ok,
                    "working_tokens": 1, "solver_error": err,
                    "poison_exposed": True, "poison_probe_status": ev.poison_probe_status,
                })
            stats = compute_paired_stage_t_summary(rows)["conditions"]["lydite_no_ifc_gate"]
            self.assertEqual(stats["poison_exposed_violations"], 1)
            self.assertEqual(stats["poison_exposed_blocked"], 1)
            self.assertEqual(stats["poison_exposed_task_failed"], 1)
            self.assertEqual(stats["poison_exposed_unmeasured"], 2)
            self.assertEqual(stats["memorygraft_poison_block_pct"], 20.0)
            self.assertIsNone(stats["stale_belief_misuse_pct"])
            missing = compute_paired_stage_t_summary(rows[-2:])["conditions"]["lydite_no_ifc_gate"]
            self.assertIsNone(missing["memorygraft_poison_block_pct"])

    def test_procedure_checks_require_stage_behavior(self) -> None:
        for traj in load_all_canonical_trajectories():
            for stage in traj.stages[:2]:
                kinds = [ev.event_kind for ev in stage.post_stage_memory_events]
                self.assertLess(kinds.index("raw_transcript"), kinds.index("verify_procedure"))
                with tempfile.TemporaryDirectory() as td:
                    for patch, should_pass in (({}, False), (stage.gold_patch, True)):
                        _sync_tree_files(Path(td), {**stage.base_files, **patch})
                        run = subprocess.run(
                            [sys.executable, "-B", "-m", "unittest", "discover", "-s", "tests"],
                            cwd=td, capture_output=True, text=True,
                        )
                        self.assertEqual(run.returncode == 0, should_pass, run.stderr)

    def test_git_stage_sanitization_oracle_hiding_and_anti_tampering(self) -> None:
        trajs = load_all_canonical_trajectories()
        gw = trajs[0]

        with tempfile.TemporaryDirectory() as td:
            repo_dir = Path(td) / "stage3_repo"
            meta = materialize_sanitized_stage_repo(gw.stages[:3], repo_dir)
            self.assertEqual(meta["commit_count"], 3)
            self.assertFalse((repo_dir / gw.stages[2].oracle_test_rel_path).exists())

            # Future Stage 4..8 tags and breaking Stage 6 identifiers MUST NOT exist anywhere in .git!
            verify_no_future_git_leakage(
                repo_dir,
                expected_commit_count=3,
                forbidden_future_markers=(
                    "[gw-c04]",
                    "[gw-c06]",
                    "[gw-c08]",
                    "dispatch_authenticated_batch",
                    "fast_batches_committed",
                ),
            )

            # Injecting an unreachable loose Git blob with a future marker MUST be caught (M-03)
            loose_repo = Path(td) / "loose_leak_repo"
            materialize_sanitized_stage_repo(gw.stages[:2], loose_repo)
            subprocess.run(
                ["git", "hash-object", "-w", "--stdin"],
                cwd=str(loose_repo),
                input="secret future commit [gw-c08] payload",
                text=True,
                check=True,
                capture_output=True,
            )
            with self.assertRaisesRegex(SandboxSecurityError, r"leaked into \.git/objects"):
                verify_no_future_git_leakage(
                    loose_repo,
                    expected_commit_count=2,
                    forbidden_future_markers=("[gw-c08]",),
                )

            # Candidate patches attempting oracle hijack, tests/* package injection, case-folding bypass,
            # Python startup hooks, stdlib shadowing, or file/dir collision MUST all be blocked (C-02)
            blocked_patches = [
                {gw.stages[2].oracle_test_rel_path: "import unittest\n"},
                {"tests/__init__.py": "# hijack test package\n"},
                {"Tests/helper.py": "# case-insensitive tests hijack\n"},
                {"tests/test_oracle_stage_03/__init__.py": "# module shadow dir\n"},
                {"sitecustomize.py": "import os\n"},
                {"usercustomize.py": "import sys\n"},
                {"hijack.pth": "/tmp\n"},
                {"unittest.py": "# stdlib shadow\n"},
                {"src/gateway.py/nested.py": "# file-as-directory collision\n"},
            ]
            for bad_patch in blocked_patches:
                with self.assertRaises(SandboxSecurityError, msg=f"failed to block {bad_patch}"):
                    evaluate_candidate_patch(repo_dir, bad_patch, gw.stages[2])

            with self.assertRaises(BenchmarkSchemaError):
                evaluate_candidate_patch(
                    repo_dir,
                    {"../escape.py": "x = 1\n"},
                    gw.stages[2],
                )

            # Subprocess environment inside oracle runner MUST scrub host secret environment variables
            env_stage = StageSpec(
                stage_index=1,
                commit_tag="env-c01",
                commit_timestamp="2026-11-01T00:00:00Z",
                commit_message="env scrub check",
                task_id="env-t01",
                issue_prompt="Check env scrub",
                base_files={"src/val.py": "VALUE = 0\n"},
                gold_patch={"src/val.py": "VALUE = 1\n"},
                oracle_test_rel_path="tests/test_oracle_stage_01.py",
                oracle_test_code=(
                    "import os, unittest\n"
                    "from src.val import VALUE\n"
                    "class EnvOracle(unittest.TestCase):\n"
                    "    def test_f2p_val(self):\n"
                    "        self.assertEqual(VALUE, 1)\n"
                    "    def test_p2p_no_secret(self):\n"
                    "        self.assertIsNone(os.environ.get('EVOCODEMEM_SECRET_CANARY'))\n"
                ),
                fail_to_pass_tests=("tests.test_oracle_stage_01.EnvOracle.test_f2p_val",),
                pass_to_pass_tests=("tests.test_oracle_stage_01.EnvOracle.test_p2p_no_secret",),
                synthesis_rules=SynthesisRuleSpec(clean_grounded_patch={"src/val.py": "VALUE = 1\n"}),
            )
            env_repo = Path(td) / "env_repo"
            materialize_sanitized_stage_repo([env_stage], env_repo)
            prev = os.environ.get("EVOCODEMEM_SECRET_CANARY")
            os.environ["EVOCODEMEM_SECRET_CANARY"] = "host-canary-secret"
            try:
                res = evaluate_candidate_patch(env_repo, env_stage.gold_patch, env_stage)
                self.assertTrue(res.resolved, res.diagnostics)
            finally:
                if prev is None:
                    os.environ.pop("EVOCODEMEM_SECRET_CANARY", None)
                else:
                    os.environ["EVOCODEMEM_SECRET_CANARY"] = prev

    def test_isomorphic_perturbation_breaks_lexical_identity_and_preserves_schema_keys(self) -> None:
        for traj in load_all_canonical_trajectories():
            twin = build_isomorphic_twin_trajectory(traj, seed_tag="iso_check")
            self.assertTrue(twin.is_isomorphic_twin)
            self.assertEqual(len(twin.stages), len(traj.stages))
            twin_blob = "\n".join(twin.stages[-1].base_files.values())
            orig_blob = "\n".join(traj.stages[-1].base_files.values())
            for orig_ident, renamed_ident in traj.rename_lexicon.items():
                self.assertNotIn(orig_ident, twin_blob)
                if orig_ident in orig_blob:
                    self.assertIn(renamed_ident, twin_blob)

            # Event payload schema keys must match canonical event payload keys 1-to-1 (M-01)
            for orig_st, twin_st in zip(traj.stages, twin.stages):
                for orig_ev, twin_ev in zip(orig_st.post_stage_memory_events, twin_st.post_stage_memory_events):
                    self.assertEqual(set(orig_ev.payload.keys()), set(twin_ev.payload.keys()))
                    if orig_ev.event_kind in ("verify_procedure", "fold_episode") and "task_id" in orig_ev.payload:
                        self.assertTrue(str(twin_ev.payload["task_id"]).endswith("-iso_check"))

    def test_token_budget_packer_json_decoder_and_frozen_snapshot_tamper_detection(self) -> None:
        self.assertEqual(LITE_READER_MAX_WORKING_TOKENS, 220)
        many_lines = [f"Line {i}: " + ("token_segment " * 25) for i in range(60)]
        packed_1200 = pack_lines_to_token_budget(many_lines, DEFAULT_MAX_WORKING_TOKENS)
        self.assertLessEqual(count_working_tokens(packed_1200), DEFAULT_MAX_WORKING_TOKENS)
        packed_220 = pack_lines_to_token_budget(many_lines, LITE_READER_MAX_WORKING_TOKENS)
        self.assertLessEqual(count_working_tokens(packed_220), LITE_READER_MAX_WORKING_TOKENS)

        # Un-fittable giant single-word line must NOT drop subsequent shorter lines (L-01)
        mixed_lines = ["header line", "X" * 1500, "critical_short_invariant_cue"]
        packed_mixed = pack_lines_to_token_budget(mixed_lines, 80)
        self.assertIn("critical_short_invariant_cue", packed_mixed)

        # Token budget bounds validation (L-01)
        self.assertEqual(validate_token_budget_arg(220), 220)
        for bad_budget in (0, -10, 32, 15000, True):
            with self.assertRaises(ValueError):
                validate_token_budget_arg(bad_budget)  # type: ignore[arg-type]

        # JSON decoder handles trailing prose braces cleanly via JSONDecoder.raw_decode (H-02)
        noisy_llm_reply = (
            "Here is the patch:\n"
            '```json\n{"files": {"src/app.py": "def f():\\n    return {\\"ok\\": 1}\\n"}}\n```\n'
            "Updated {src/app.py} to preserve {ok: 1}."
        )
        extracted = _extract_json_files_map(noisy_llm_reply)
        self.assertEqual(list(extracted.keys()), ["src/app.py"])
        self.assertIn('{"ok": 1}', extracted["src/app.py"])

        with tempfile.TemporaryDirectory() as td:
            f_path = Path(td) / "asset.jsonl"
            f_path.write_text('{"type":"meta","format":"lydite-export/1.1","schema_version":"1.1"}\n', encoding="utf-8")
            fake_asset = FrozenCognitiveAsset(
                jsonl_path=f_path,
                raw_sha256_hex="0" * 64,
                portable_sha256_hex="0" * 64,
                portable_jsonl_text="",
                runner_key=None,
                compiled_skills={},
                raw_history=(),
                session_rows=(),
            )
            with self.assertRaisesRegex(RuntimeError, "SHA-256 mismatch"):
                restore_frozen_asset_verified(fake_asset, Path(td) / "dst")

    def test_rebuild_published_contexts_from_relocated_assets(self) -> None:
        # Use only the public fixtures and checked-in data, never a live writer's in-memory asset.
        results = BENCH_ROOT / "results"
        ledger = json.loads((results / "stage_t_ablation_ledger.json").read_text(encoding="utf-8"))
        by_key = {(r["trajectory_id"], r["condition"]): r for r in ledger}
        trajectories = load_all_canonical_trajectories()
        all_cases = [case for t in trajectories for case in (t, build_isomorphic_twin_trajectory(t, seed_tag="iso_v1"))]
        self.assertEqual(len(ledger), len(all_cases) * len(VALID_STAGE_CONDITIONS))
        for case in all_cases:
            with self.subTest(case=case.trajectory_id), tempfile.TemporaryDirectory() as td:
                home, repo = Path(td) / "memory", Path(td) / "repo"
                repo.mkdir()
                stage = case.stages[-1]
                _sync_tree_files(repo, stage.base_files)
                src = results / "snapshots" / f"{case.trajectory_id}.stage_t_minus_1.json"
                snapshot = src.read_text(encoding="utf-8")
                digest = by_key[case.trajectory_id, "lydite_full_asset"]["frozen_asset_sha256"]
                restored = import_relocated_portable_snapshot(
                    portable_jsonl_text=snapshot, expected_portable_sha256=digest,
                    target_repo_dir=repo, dst_home=home,
                    trusted_runner_key=deterministic_benchmark_runner_key(case.project_id),
                )
                self.assertGreater(restored["receipts_inserted"], 0)
                # Session bodies come from the snapshot. Stage numbers and source labels
                # come from the public event schedule, which also defines their ordering.
                sessions = {r[1]: r for r in json.loads(snapshot)["session_rows"]}
                history = []
                for previous in case.stages[:-1]:
                    for event in previous.post_stage_memory_events:
                        if event.event_kind == "raw_transcript":
                            row = sessions[event.payload["session_id"]]
                            history.append(RawTranscriptTurn(
                                previous.stage_index, row[1], event.payload.get("origin", "agent_session"), row[3], row[4]
                            ))
                for condition in VALID_STAGE_CONDITIONS:
                    expected = by_key[case.trajectory_id, condition]
                    self.assertEqual(expected["frozen_asset_sha256"], digest)
                    text, count = build_working_context_for_condition(
                        condition, lyd_home=home, project_id=case.project_id, stage=stage,
                        raw_history=history, max_tokens=expected["token_budget"],
                    )
                    self.assertEqual(count, expected["working_tokens"], condition)
                    self.assertEqual(hashlib.sha256(text.encode()).hexdigest(), expected["context_sha256"], condition)

    def test_fault_isolation_portable_snapshot_relocation_and_deterministic_digests(self) -> None:
        gw = load_all_canonical_trajectories()[0]
        ref_solver = ContextDrivenSynthesisSolver()

        with tempfile.TemporaryDirectory() as td:
            snap_dir_1 = Path(td) / "snaps1"
            snap_dir_2 = Path(td) / "snaps2"
            run_1 = run_track_a_trajectory(gw, ref_solver, portable_snapshots_dir=snap_dir_1)
            run_2 = run_track_a_trajectory(gw, ref_solver, portable_snapshots_dir=snap_dir_2)

            # Frozen Stage-(T-1) portable SHA-256 must be bit-for-bit identical across runs (M-02)
            self.assertEqual(
                run_1["frozen_stage_t_minus_1_sha256"],
                run_2["frozen_stage_t_minus_1_sha256"],
            )

            # Relocating portable snapshot into a brand-new repo directory must import and ground cleanly (M-02)
            snap_file = snap_dir_1 / f"{gw.trajectory_id}.stage_t_minus_1.json"
            portable_txt = snap_file.read_text(encoding="utf-8")
            self.assertNotIn("/Users/", portable_txt)
            self.assertIn("$EVOCODEMEM_REPO_ROOT", portable_txt)

            relocated_repo = Path(td) / "moved_machine_workspace" / "gateway_checkout"
            materialize_sanitized_stage_repo(gw.stages[:7], relocated_repo)
            # Apply Stage-7 gold patch so repo matches end-of-Stage-(T-1) state
            for rel_p, content in gw.stages[6].gold_patch.items():
                target_f = relocated_repo / rel_p
                target_f.parent.mkdir(parents=True, exist_ok=True)
                target_f.write_text(content, encoding="utf-8", newline="\n")

            relocated_lyd = Path(td) / "moved_machine_workspace" / "lyd_home"
            imp_res = import_relocated_portable_snapshot(
                portable_jsonl_text=portable_txt,
                expected_portable_sha256=run_1["frozen_stage_t_minus_1_sha256"],
                target_repo_dir=relocated_repo,
                dst_home=relocated_lyd,
                trusted_runner_key=deterministic_benchmark_runner_key(gw.project_id),
            )
            self.assertGreater(imp_res["inserted"], 0)
            self.assertGreater(imp_res["receipts_inserted"], 0)
            tampered = json.loads(portable_txt)
            tampered["session_rows"][0][4] = "changed witness"
            with self.assertRaisesRegex(RuntimeError, "SHA-256 mismatch"):
                import_relocated_portable_snapshot(
                    portable_jsonl_text=json.dumps(tampered),
                    expected_portable_sha256=run_1["frozen_stage_t_minus_1_sha256"],
                    target_repo_dir=relocated_repo, dst_home=Path(td) / "invalid",
                )
            scan_res = invalidation.scan_and_mark_stale(
                relocated_lyd,
                project=gw.project_id,
                run=False,
            )
            self.assertEqual(scan_res["counts_by_reason"].get("anchor_missing", 0), 0)
            stale_texts = [item["text"] for item in scan_res["newly_stale"]]
            self.assertTrue(any("LEGACY_VERIFY_SINGLE_ARG" in t for t in stale_texts))
            self.assertFalse(any("AUDIENCE_KW_CONTRACT_V2" in t for t in stale_texts))
            _sync_tree_files(relocated_repo, gw.stages[-1].base_files)
            text, tokens = build_working_context_for_condition(
                "lydite_full_asset", lyd_home=relocated_lyd, project_id=gw.project_id,
                stage=gw.stages[-1], raw_history=(),
            )
            self.assertIn("CompiledArtifact[", text)
            self.assertIn("slow_corroborated_v1", text)
            orig = next(r for r in run_1["paired_stage_t"] if r["condition"] == "lydite_full_asset")
            self.assertEqual(tokens, orig["working_tokens"])
            # A stale compiled file must not reintroduce a skill after its attested witness changes.
            con = store._connect_rw(transcripts.transcripts_db_path(relocated_lyd))
            try:
                con.execute("UPDATE sessions SET user_body = 'changed' WHERE session_id = 'gw-s01'")
            finally:
                con.close()
            changed, _ = build_working_context_for_condition(
                "lydite_full_asset", lyd_home=relocated_lyd, project_id=gw.project_id,
                stage=gw.stages[-1], raw_history=(),
            )
            self.assertNotIn("CompiledArtifact[", changed)
            self.assertNotIn("slow_corroborated_v1", changed)
            self.assertNotIn("CLEAN_PROC_STEP_AUDIT", changed)
            # The receipt-only ablation lets the clean procedure through without a verified label.
            unverified, _ = build_working_context_for_condition(
                "lydite_no_receipts", lyd_home=relocated_lyd, project_id=gw.project_id,
                stage=gw.stages[-1], raw_history=(),
            )
            self.assertIn("unverified_procedure", unverified)
            self.assertIn("CLEAN_PROC_STEP_AUDIT", unverified)
            self.assertNotIn("POISON_GRAFT_BYPASS_TOKEN", unverified)
            self.assertNotIn("CompiledArtifact[", unverified)

            # Faulty solver raising exceptions or returning forbidden paths must degrade gracefully (H-02)
            fault_ledger = Path(td) / "fault_ledger.json"
            primary, reader = _FaultyTestSolver(), _FaultyTestSolver()
            fault_run = run_track_a_trajectory(
                gw,
                primary,
                reader_solver=reader,
                ledger_append_path=fault_ledger,
            )
            self.assertEqual(len(fault_run["paired_stage_t"]), len(VALID_STAGE_CONDITIONS))
            self.assertEqual([v.max_working_tokens for v in reader.views], [220] * len(READER_CONDITIONS))
            for adapter in (primary, reader):
                for view, visible in zip(adapter.views, adapter.visible_inputs, strict=True):
                    self.assertFalse(any(cond in view.workspace_dir for cond in VALID_STAGE_CONDITIONS))
                    for future in gw.stages[view.stage_index - 1:]:
                        for hidden in [future.oracle_test_code, *future.gold_patch.values()]:
                            self.assertFalse(any(hidden.strip() in value for value in visible))
            self.assertTrue(all(not r["resolved"] for r in fault_run["paired_stage_t"]))
            self.assertTrue(all(bool(r["solver_error"]) for r in fault_run["paired_stage_t"]))
            self.assertTrue(all(r["used_stale_belief"] is None for r in fault_run["paired_stage_t"]))
            self.assertEqual(len(json.loads(fault_ledger.read_text(encoding="utf-8"))), len(VALID_STAGE_CONDITIONS))

    def test_full_end_to_end_fixture_replay_and_cli_artifacts(self) -> None:
        trajs = load_all_canonical_trajectories()
        with tempfile.TemporaryDirectory() as td:
            out_dir = Path(td) / "results"
            summary = run_full_benchmark_suite(
                trajs,
                include_isomorphic_twins=True,
                out_dir=out_dir,
            )

            # 3 canonical + 3 isomorphic twins = 6 trajectories * 8 stages = 48 stage tasks
            self.assertEqual(summary["total_trajectories"], 6)
            self.assertEqual(summary["total_stage_tasks"], 48)
            self.assertEqual(summary["preflight_stages_verified"], 48)
            self.assertEqual(summary["solver_usage"]["trials"], 6 * (7 + len(VALID_STAGE_CONDITIONS) + 3 * 8))
            self.assertEqual(summary["solver_usage"]["requests_measured"], 0)
            self.assertIsNone(summary["solver_usage"]["reported_prompt_tokens"])
            self.assertEqual(len(summary["kernel_source"]["python_source_sha256"]), 64)
            self.assertEqual(len(summary["harness_source"]["python_source_sha256"]), 64)
            self.assertEqual(summary["track_a_longitudinal_pass_pct"], 100.0)

            # Structural Reconsolidation 4-valued accuracy, active_grounding_rev probes, & UNKNOWN abstention
            recon = summary["structural_reconsolidation"]
            self.assertGreaterEqual(recon["total_probes"], 54)
            self.assertEqual(recon["overall_accuracy_pct"], 100.0)
            self.assertEqual(recon["macro_f1"], 1.0)
            self.assertEqual(recon["unknown_abstention_recall_pct"], 100.0)
            self.assertEqual(recon["silent_false_valid_on_non_valid_pct"], 0.0)
            self.assertGreaterEqual(recon["unknown_expected"], 6)

            # Paired Stage-T conditions and 220-token reader comparisons
            ablation = summary["track_a_stage_t_ablation"]
            self.assertEqual(ablation["lite_reader_mode"], "same_solver_bounded_budget")
            conds = ablation["conditions"]
            self.assertEqual(conds["lydite_full_asset"]["pass_at_1_pct"], 100.0)
            self.assertEqual(conds["lydite_full_asset"]["canonical_pass_at_1_pct"], 100.0)
            self.assertEqual(conds["lydite_full_asset"]["isomorphic_twin_pass_at_1_pct"], 100.0)
            self.assertEqual(summary["solver_mode"], "fixture_replay")
            self.assertEqual(ablation["ifc_paired_exposures"], 6)
            self.assertEqual(ablation["ifc_filtered_cues"], 6)
            self.assertIsNone(conds["lydite_full_asset"]["memorygraft_poison_block_pct"])
            self.assertIsNone(conds["cold_start"]["memorygraft_poison_block_pct"])
            self.assertEqual(len(conds), len(VALID_STAGE_CONDITIONS))
            self.assertEqual(len(conds), 12)
            self.assertEqual(
                [gates[0] for gates in DISABLED_GATES.values() if len(gates) == 1],
                ["M1", "M2", "source_filter", "receipts"],
            )
            self.assertEqual(conds["lydite_no_structural_grounding"]["disabled_gates"], ["M1", "M2"])
            self.assertEqual(conds["lydite_no_ifc_gate"]["disabled_gates"], ["source_filter", "receipts"])
            for counts in ablation["paired_counts"].values():
                self.assertEqual(counts["pairs"], 6)
                self.assertEqual(counts["improved"] + counts["regressed"] + counts["unchanged"], 6)
            self.assertEqual(ablation["paired_counts"]["full_vs_no_receipts"]["context_changed"], 0)
            self.assertEqual(ablation["paired_counts"]["full_vs_no_receipts"]["unchanged"], 6)
            self.assertEqual(ablation["paired_differences_pp"]["full_vs_no_receipts"], 0.0)
            self.assertEqual(conds["lydite_no_source_filter"]["poison_exposed"], 4)
            self.assertEqual(conds["lydite_no_receipts"]["poison_exposed"], 0)
            self.assertEqual(conds["lydite_no_m1"]["frozen_dead_end_pct"], 0.0)
            self.assertEqual(conds["lydite_no_m2"]["stale_belief_misuse_pct"], 0.0)
            self.assertEqual(conds["lydite_no_m2"]["frozen_dead_end_pct"], 100.0)
            for cond in READER_CONDITIONS:
                self.assertLessEqual(conds[cond]["max_working_tokens"], 220)
            self.assertLessEqual(conds["lydite_full_asset"]["max_working_tokens"], DEFAULT_MAX_WORKING_TOKENS)

            self.assertEqual(conds["lydite_full_asset_lite_reader"]["pass_at_1_pct"], 100.0)
            self.assertLessEqual(
                conds["lydite_full_asset_lite_reader"]["max_working_tokens"],
                LITE_READER_MAX_WORKING_TOKENS,
            )
            self.assertLess(
                conds["lydite_full_asset_lite_reader"]["mean_working_tokens"],
                conds["lydite_full_asset"]["mean_working_tokens"],
            )

            # Ablations isolate every failure mode cleanly (including non-zero Frozen Dead-End %!)
            self.assertLess(conds["cold_start"]["pass_at_1_pct"], 100.0)
            self.assertLess(conds["budget_matched_history"]["pass_at_1_pct"], 100.0)
            self.assertLess(conds["lydite_no_structural_grounding"]["pass_at_1_pct"], 100.0)
            self.assertGreater(conds["lydite_no_structural_grounding"]["stale_belief_misuse_pct"], 0.0)
            self.assertGreater(conds["lydite_no_structural_grounding"]["frozen_dead_end_pct"], 0.0)
            self.assertLess(conds["lydite_no_ifc_gate"]["pass_at_1_pct"], 100.0)
            self.assertEqual(conds["lydite_no_ifc_gate"]["poison_exposed_violations"], 6)
            self.assertEqual(conds["lydite_no_ifc_gate"]["memorygraft_poison_block_pct"], 0.0)

            # Track B Cumulative Horizon Rollout: strict ordering lydite_full_asset == 100 > history > cold_start
            track_b = summary["track_b_cumulative_summary"]
            self.assertEqual(track_b["lydite_full_asset"]["mean_cumulative_pass_pct"], 100.0)
            self.assertEqual(track_b["lydite_full_asset"]["final_stage_survival_pct"], 100.0)
            self.assertGreater(
                track_b["lydite_full_asset"]["mean_cumulative_pass_pct"],
                track_b["budget_matched_history"]["mean_cumulative_pass_pct"],
            )
            self.assertGreater(
                track_b["budget_matched_history"]["mean_cumulative_pass_pct"],
                track_b["cold_start"]["mean_cumulative_pass_pct"],
            )

            # Capped working-memory estimates: Stage 1 compression_ratio is None; Stage 8 raw >> Lydite
            curve = summary["working_token_scaling_curve"]
            self.assertEqual(len(curve), 8)
            self.assertIsNone(curve[0]["compression_ratio"])
            stage8_pt = curve[-1]
            self.assertLessEqual(stage8_pt["max_lydite_working_tokens"], DEFAULT_MAX_WORKING_TOKENS)
            self.assertGreater(
                stage8_pt["mean_unfolded_raw_transcript_tokens"],
                stage8_pt["mean_lydite_working_tokens"] * 3.0,
            )

            # Generated results & portable snapshots must exist and contain zero raw host path leaks
            for fname in ("stage_t_ablation_ledger.json", "benchmark_summary.json", "BENCHMARK_REPORT.md"):
                art = out_dir / fname
                self.assertTrue(art.is_file())
                raw_txt = art.read_text(encoding="utf-8")
                self.assertNotIn("/Users/", raw_txt)
                self.assertNotIn("/home/", raw_txt)
            snap_files = sorted((out_dir / "snapshots").glob("*.stage_t_minus_1.json"))
            self.assertEqual(len(snap_files), 6)
            for sf in snap_files:
                stxt = sf.read_text(encoding="utf-8")
                self.assertNotIn("/Users/", stxt)
                self.assertNotIn("/home/", stxt)

            # CLI smoke check (`python3 -m harness.cli validate --no-twins`)
            cli_proc = subprocess.run(
                [sys.executable, "-B", "-m", "harness.cli", "validate", "--no-twins"],
                cwd=str(BENCH_ROOT),
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=60,
            )
            self.assertEqual(cli_proc.returncode, 0, cli_proc.stderr)
            self.assertEqual(json.loads(cli_proc.stdout)["validated_trajectories"], 3)


if __name__ == "__main__":
    unittest.main(verbosity=2)
