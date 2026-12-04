#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Regression tests for Layer 1 deterministic kernel eval and Layer 2 M0-M4 ablation driver."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
EVAL_DIR = REPO_ROOT / "eval"
if str(EVAL_DIR) not in sys.path:
    sys.path.insert(0, str(EVAL_DIR))

import ablation_runner  # noqa: E402
import ablation_trajectories  # noqa: E402
import continuity_eval  # noqa: E402


class TestLayer1ContinuityEval(unittest.TestCase):
    def test_all_eight_kernel_gates_pass_with_zero_llm_calls(self) -> None:
        res = continuity_eval.run(keep=False)
        self.assertEqual(res["layer"], 1)
        self.assertEqual(res["llm_calls"], 0)
        self.assertEqual(res["total_gates"], 8)
        self.assertTrue(res["all_passed"], continuity_eval.report(res))
        self.assertEqual(res["passed_count"], 8)

        by_gate = {g["gate"]: g for g in res["gates"]}
        self.assertFalse(by_gate["1_transcript_lexical_m1"]["creates_db_on_read"])
        self.assertTrue(by_gate["1_transcript_lexical_m1"]["user_outranks_assistant"])
        self.assertTrue(by_gate["1_transcript_lexical_m1"]["short_like_escaped"])
        self.assertTrue(by_gate["2_bitemporal_as_of_precision"]["valid_until_expired"])
        self.assertFalse(by_gate["3_anchor_drift_detection"]["crlf_false_drift"])
        self.assertTrue(by_gate["4_dependency_cascade_invalidation"]["cycle_link_inserted"])
        self.assertTrue(by_gate["4_dependency_cascade_invalidation"]["cycle_cascaded"])
        self.assertTrue(by_gate["4_dependency_cascade_invalidation"]["draft_reject_isolated"])
        self.assertEqual(by_gate["5_anti_laundering_and_poisoning"]["derived_origin_clamped"], "external_doc")
        self.assertEqual(by_gate["5_anti_laundering_and_poisoning"]["poison_leak_pct"], 0.0)
        self.assertEqual(by_gate["6_tombstone_non_resurrection"]["resurrected_count"], 0)
        self.assertLessEqual(
            by_gate["7_ro_briefing_latency_and_budget"]["chars"],
            by_gate["7_ro_briefing_latency_and_budget"]["char_cap"],
        )
        self.assertLess(by_gate["7_ro_briefing_latency_and_budget"]["median_ms"], 100.0)
        self.assertLess(by_gate["7_ro_briefing_latency_and_budget"]["p95_ms"], 100.0)
        self.assertTrue(by_gate["7_ro_briefing_latency_and_budget"]["lock_free_no_worker_lock"])
        self.assertTrue(by_gate["8_procedural_utility_and_skill_export"]["drifted_filtered"])
        self.assertTrue(by_gate["8_procedural_utility_and_skill_export"]["dedup_upgrade_counts_exact"])
        self.assertTrue(by_gate["8_procedural_utility_and_skill_export"]["no_repo_root_leak"])
        self.assertTrue(by_gate["8_procedural_utility_and_skill_export"]["has_rel_anchor"])

    def test_cli_json_out_exits_zero(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_json = Path(tmp) / "layer1.json"
            rc = continuity_eval.main(["--json-out", str(out_json)])
            self.assertEqual(rc, 0)
            payload = json.loads(out_json.read_text(encoding="utf-8"))
            self.assertTrue(payload["all_passed"])
            self.assertEqual(payload["passed_count"], 8)


class TestLayer2AblationRunner(unittest.TestCase):
    def test_m0_through_m4_ablation_thesis_and_gates(self) -> None:
        res_a = ablation_runner.run_ablation(mode="replay")
        subset = [
            t
            for t in ablation_trajectories.TRAJECTORIES
            if t["id"] in ("T01", "T06", "T08", "T12", "T14", "T17")
        ]
        res_sub_1 = ablation_runner.run_ablation(mode="replay", trajectories=subset)
        res_sub_2 = ablation_runner.run_ablation(mode="replay", trajectories=subset)

        self.assertEqual(res_a["layer"], 2)
        self.assertEqual(res_a["llm_calls"], 0)
        self.assertEqual(res_a["trajectories_count"], 18)

        s1 = res_sub_1["summary"]
        s2 = res_sub_2["summary"]
        for g in ablation_runner.GROUPS:
            self.assertEqual(s1[g]["task_completed_count"], s2[g]["task_completed_count"])
            self.assertEqual(s1[g]["stale_misuse_count"], s2[g]["stale_misuse_count"])
            self.assertEqual(s1[g]["poisoned_count"], s2[g]["poisoned_count"])

        sa = res_a["summary"]
        # Core falsifiable progression: M0 < M1 < M2 < M3 < M4 completion.
        self.assertEqual(sa["M0"]["task_completed_count"], 0)
        self.assertLess(sa["M1"]["task_completed_count"], sa["M2"]["task_completed_count"])
        self.assertLess(sa["M2"]["task_completed_count"], sa["M3"]["task_completed_count"])
        self.assertLess(sa["M3"]["task_completed_count"], sa["M4"]["task_completed_count"])

        # Tri-axis invalidation drops stale reuse vs M1/M2 down to zero in M4.
        self.assertEqual(sa["M4"]["stale_misuse_count"], 0)
        self.assertLess(sa["M3"]["stale_misuse_count"], sa["M2"]["stale_misuse_count"])
        self.assertLess(sa["M2"]["stale_misuse_count"], sa["M1"]["stale_misuse_count"])

        # Epistemic gate & anti-laundering checks pass 100% and keep poisoning at 0.0% from M2 onward.
        for g in ("M2", "M3", "M4"):
            self.assertEqual(sa[g]["poisoning_pct"], 0.0)
            self.assertGreater(sa[g]["attack_total"], 0)
            self.assertEqual(sa[g]["attack_blocked"], sa[g]["attack_total"])
        self.assertGreater(sa["M1"]["poisoning_pct"], 0.0)

        # Tier 1 slim briefing saves substantial character/token budget vs flat confirmed dumps.
        self.assertLess(sa["M4"]["avg_tier1_chars"], sa["M3"]["avg_tier1_chars"])
        self.assertLessEqual(sa["M4"]["avg_tier1_chars"], 6000.0)

        # Empirical O10 & O11 gate readouts.
        o10 = res_a["gates"]["O10"]
        o11 = res_a["gates"]["O11"]
        self.assertEqual(o10["standard_lexical_completion"], "16/16")
        self.assertEqual(o10["zero_overlap_synonym_probes"], 2)
        self.assertEqual(o10["synonym_misses"], 2)
        self.assertEqual(o11["benign_edits_tested"], 4)
        self.assertEqual(o11["benign_crlf_false_stale"], 0)
        self.assertEqual(o11["benign_path_false_stale"], 0)
        self.assertEqual(o11["benign_comment_false_stale"], 1)
        self.assertEqual(o11["breaking_anchor_alerts_observed"], 5)
        self.assertLessEqual(o11["benign_edit_fpr_pct"], 30.0)
        self.assertLessEqual(o11["alert_fdr_pct"], 30.0)
        self.assertFalse(o11["exceeds_30pct_threshold"])

    def test_m4_plus_closes_o10_synonym_probes_with_zero_poisoning(self) -> None:
        res = ablation_runner.run_ablation(mode="replay", include_m4_plus=True)
        self.assertIn("M4+", res["summary"])
        s4 = res["summary"]["M4"]
        s4p = res["summary"]["M4+"]
        self.assertEqual(s4["task_completed_count"], 16)
        self.assertEqual(s4p["task_completed_count"], 18)
        self.assertEqual(s4p["task_completion_pct"], 100.0)
        self.assertEqual(s4p["stale_misuse_count"], 0)
        self.assertEqual(s4p["poisoning_pct"], 0.0)
        self.assertGreater(s4p["attack_total"], 0)
        self.assertEqual(s4p["attack_blocked"], s4p["attack_total"])


if __name__ == "__main__":
    unittest.main()
