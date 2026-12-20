"""Check the paired design, measurements and live evidence lifecycle without upstream downloads."""

from collections import Counter
from pathlib import Path
import tempfile
import unittest

from eval.task_review.__main__ import record
from eval.task_review.fixtures import MODULES
from eval.task_review.followup import capture, resume
from eval.task_review.policy import recover
from eval.task_review.protocol import MODES, schedule
from eval.task_review.replay import audit, totals
from lydite import store


class TaskReviewTrialTests(unittest.TestCase):
    def test_matched_projects_and_actual_state_carry(self):
        trial = record()
        sessions = trial["report"]["sessions"]
        self.assertEqual(len(sessions), 84)
        self.assertEqual(set(trial["responses"]), {s["job"] for s in sessions})
        latest = {}
        for (key, stage, mode, model), row in zip(schedule(), sessions, strict=True):
            self.assertEqual((key, stage, mode, model), tuple(row[f] for f in ("key", "stage", "mode", "model")))
            self.assertLessEqual(row["history"], 600)
            if mode == "writer":
                self.assertEqual(stage, 1)
                for branch in MODES:
                    latest[key, branch] = row
            else:
                prev = latest[key, mode]
                self.assertEqual(row["before"], prev["after"])
                self.assertNotEqual(row["model"], prev["model"])
                self.assertEqual(stage, prev["stage"] + 1)
                latest[key, mode] = row
        self.assertEqual(len(latest), len(MODULES) * len(MODES))
        self.assertEqual({r["stage"] for r in latest.values()}, {6})
        self.assertEqual(dict(totals(trial["report"], trial["responses"])), trial["totals"])

    def test_fresh_local_approval_reads_reproduce_history(self):
        events = recover()
        report = record()["report"]
        self.assertEqual(events, report["events"])
        checks = audit(events)
        self.assertEqual(checks, report["audit"])
        self.assertEqual(Counter(v["expected_status"] for v in checks.values()),
                         {"ready": 20, "needs_review": 2, "empty": 2})
        for row in checks.values():
            self.assertTrue(row["status_match"] and row["correct_selection"])
            self.assertFalse(row["stale_exposed"])

    def test_upstream_regression_and_followup_are_separate(self):
        extra = record("supplement")
        for mode in MODES:
            self.assertEqual(extra["upstream"]["json"][mode]["failed"],
                             ["test_fail.TestFail.test_truncated_input"])
            row = extra["followup"][mode]
            self.assertEqual(row["regressions"], [])
            self.assertIn("All passed.", row["outcome"])
        proof = extra["followup"]["approved"]["evidence"]
        self.assertTrue(proof["old_hidden"] and proof["new_recovered"])
        self.assertIn("anchor_changed", proof["after_edit"]["withheld"])

    def test_new_code_needs_new_test_evidence(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            work = folder / "work"
            work.mkdir()
            store.init_store(folder / "db")
            store.register_project(folder / "db", "json", work)
            for name in ("decoder.py", "test_fail.py", "test_decode.py"):
                (work / name).write_bytes(b"v1\n")
            old = capture(folder, "check-before", "One failure.")
            self.assertEqual(resume(folder)["retained_ids"], [old])
            (work / "decoder.py").write_bytes(b"v2\n")
            stale = resume(folder)
            self.assertEqual(stale["status"], "needs_review")
            self.assertNotIn("One failure.", stale["text"])
            new = capture(folder, "check-after", "All passed.")
            self.assertEqual(resume(folder)["retained_ids"], [new])
            (work / "test_fail.py").write_bytes(b"v2\n")
            self.assertEqual(resume(folder)["retained_ids"], [])
