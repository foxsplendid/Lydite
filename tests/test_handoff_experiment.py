"""The handoff keeps the target out of the writer's two contexts and scores actual mapped edits."""

import json
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from eval.handoff import experiment as ex
from eval.handoff import runtime, scoring
from eval.handoff.__main__ import _json


def choice(keys):
    return {"keep": keys, "reason": "Store observed behavior."}


class HandoffExperimentTests(unittest.TestCase):
    def test_select_cannot_resurrect_forgotten_results(self):
        self.assertEqual(ex.select({"A": False}, choice("")), {})
        for keys in ("AA", "A1", "A" * 32, "BA", "C"):
            with self.assertRaises(ValueError):
                ex.select({"A": True, "B": False}, choice(keys))
        with self.assertRaises(ValueError):
            ex.select(dict.fromkeys("ABCDEFGHIJKLM", False), choice("ABCDEFGHIJKLM"))
        with self.assertRaises(ValueError):
            _json('{"enable":"A","enable":""}')
        with patch.object(runtime, "run") as run:
            with self.assertRaises(ValueError):
                ex.observe(Path("unavailable"), 2)
            run.assert_not_called()

    def test_two_stage_writer_only_sees_prior_selection(self):
        with patch.object(ex, "observe", side_effect=[{"A": True, "B": False}, {"A": False}]), \
             patch.object(ex, "capture", return_value={"A": {"supported": True}}):
            with self.assertRaisesRegex(ValueError, "forgotten"):
                ex.freeze(Path("old"), Path("middle"), [choice("A"), choice("B")])
        second = ex.writer_prompt({"A": False}, {"A": True})
        self.assertNotIn("requests.utils", second)
        self.assertNotIn("hidden", second)

    def test_mcp_snapshot_distinguishes_unrelated_edits_and_signature_drift(self):
        # Local test sources go through the static analyzer only. They are never imported.
        with tempfile.TemporaryDirectory() as tmp, patch.object(runtime, "verify"):
            paths = []
            for i, extra in enumerate(("", "", ", validate=False")):
                path = Path(tmp) / f"r{i}.zip"
                with zipfile.ZipFile(path, "w") as z:
                    z.writestr("pip/_vendor/packaging/utils.py",
                               f"def canonicalize_name(name{extra}): return name\n"
                               "def canonicalize_version(version): return version\n"
                               f"revision = {i}\n")
                paths.append(path)
            observations = {"C": False, "O": False}
            decisions = [choice("CO"), choice("CO")]
            with patch.object(ex, "observe", side_effect=[observations, observations]):
                asset = ex.freeze(paths[0], paths[1], decisions)
            self.assertNotIn(tmp, json.dumps(asset))
            self.assertEqual(asset["notes"]["C"]["batch"], 1)
            checks = ex.recheck(asset, paths[2])
            self.assertEqual(checks["notes"]["C"]["symbol_ast"], "VALID")
            self.assertEqual(checks["notes"]["O"]["symbol_ast"], "CONTRACT_BROKEN")
            self.assertEqual(checks["notes"]["C"]["file_blob"], "CONTRACT_BROKEN")
            self.assertIn("FILE_CHANGED", ex.memory_text(asset, checks, "file"))
            self.assertIn("VALID", ex.memory_text(asset, checks, "symbol"))
            filtered = ex.memory_text(asset, checks, "valid_only")
            self.assertIn("C packaging.utils.canonicalize_version", filtered)
            self.assertNotIn("O packaging.utils.canonicalize_name", filtered)
            self.assertNotIn("CONTRACT_BROKEN", filtered)
            self.assertEqual(ex.memory_text(asset, {}, "cold"), "")
            self.assertNotIn("VALID", ex.memory_text(asset, {}, "history"))
            self.assertNotIn("VALID", ex.memory_text(asset, {}, "saved"))
            self.assertNotIn("anchors", ex.prompt(ex.memory_text(asset, checks, "symbol")))
            with patch.object(ex, "BUDGET", 1), self.assertRaisesRegex(ValueError, "cap"):
                ex.memory_text(asset, checks, "symbol")

    def test_grading_binds_protocol_and_rejects_invalid_input(self):
        with patch.object(runtime, "run") as run:
            for answer in ({"enable": "AA"}, {"enable": "foo"}, {"enable": ["A"]}, {"other": "B"}):
                with self.assertRaises(ValueError):
                    scoring.grade(Path("test"), answer)
            run.assert_not_called()
            scoring.grade(Path("test"), {"enable": "A B"})
            patch_map = run.call_args.kwargs["patches"]
            self.assertEqual(patch_map["A"], ["roaming"])
            self.assertEqual(patch_map["C"], [])
        with self.assertRaisesRegex(ValueError, "Protocol"):
            scoring.replay([Path(".")] * 3, {"protocol_sha256": "x" * 64})

    def test_recorded_trial_binds_reader_inputs_and_writer_asset(self):
        trial = _json(Path(ex.__file__).with_name("trial.json").read_text(encoding="utf-8"))
        self.assertEqual(trial["protocol_sha256"], ex.protocol_digest())
        self.assertEqual(trial["primary_protocol_sha256"], ex.protocol_digest(primary_only=True))
        self.assertCountEqual(trial["trial_order"], ex.CONDITIONS)
        self.assertEqual(set(trial["prompts"]), set(ex.CONDITIONS))
        for answers in trial["readers"].values():
            self.assertEqual(set(answers), set(ex.CONDITIONS))
            with patch.object(runtime, "run") as run:
                for answer in answers.values():
                    scoring.grade(Path("target"), answer)
                self.assertEqual(run.call_count, len(ex.CONDITIONS))
        with patch.object(scoring, "freeze", return_value={"notes": {}}), \
             patch.object(scoring, "recheck") as recheck:
            with self.assertRaisesRegex(ValueError, "Frozen writer evidence"):
                scoring.replay([Path(".")] * 3, trial)
            recheck.assert_not_called()

    def test_reuse_audits_false_matches_and_counts_unsaved_calls(self):
        notes = {k: {"supported": False} for k in "ABC"}
        checks = {k: {"symbol_ast": s} for k, s in zip("ABC", ["VALID", "UNKNOWN", "BODY_DRIFT"])}
        truth = {"A": True, "B": True, "C": False, "D": False}
        report = scoring._reuse(notes, checks, truth, "symbol_ast")
        self.assertEqual(report["would_retest"], 3)
        self.assertEqual(report["stale_reuse"], ["A"])
        self.assertEqual(report["stale_reopened"], ["B"])
        self.assertEqual(report["unchanged_retested"], ["C"])

    def test_dropped_notes_are_distinct_from_never_selected_notes(self):
        report = scoring._formation({"A": {"supported": False}}, dict.fromkeys("ABCD", False),
                                    {"A": True, "B": True, "C": True, "D": False}, "AB")
        self.assertEqual(report["became_obsolete"], ["A"])
        self.assertEqual(report["changed_then_dropped"], ["B"])
        self.assertEqual(report["changed_never_saved"], ["C"])
        self.assertEqual(report["missed_valid"], ["D"])
