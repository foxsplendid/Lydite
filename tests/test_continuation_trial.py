"""Offline checks for the matched design, frozen gates and live long-history recovery."""

from collections import Counter
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from eval.continuation.__main__ import RELEASE, TRIAL, record
from eval.continuation import release
from eval.continuation.history import History
from eval.continuation.protocol import ARMS, AUTHORS, schedule
from eval.continuation.replay import totals
from eval.continuation.upstream import TARGETS, load


class ContinuationTrialTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.trial = record("trial.json", TRIAL)
        cls.supplement = record("release.json", RELEASE)
        cls.rows = cls.trial["report"]["sessions"]

    def test_matched_handoffs_and_no_feedback_retries(self):
        self.assertEqual(len(self.rows), 84)
        self.assertEqual(Counter(r["model"] for r in self.rows), {"astra": 42, "sol": 42})
        self.assertEqual({r["job"] for r in self.rows}, set(self.trial["responses"]))
        self.assertEqual(totals(self.trial["report"]), self.trial["totals"])
        empty = {job for job, item in self.trial["responses"].items() if not item["answer"]}
        self.assertEqual(empty, set(self.trial["unusable"]))
        for item, row in zip(schedule(), self.rows, strict=True):
            self.assertEqual(item, tuple(row[k] for k in ("stage", "key", "arm", "model")))
            self.assertLessEqual(len(row["probes"]), 2)
            if row["arm"] != "demand":
                self.assertFalse({"contract", "repro"} & set(row["probes"]))
        for key in TARGETS:
            for arm in ARMS:
                chain = [r for r in self.rows if r["arm"] == arm and r["key"] == key]
                self.assertEqual([r["stage"] for r in chain], list(range(1, 6)))
                self.assertNotEqual(chain[0]["model"], AUTHORS[key])
                for left, right in zip(chain, chain[1:]):
                    self.assertNotEqual(left["model"], right["model"])
                    if right["stage"] != 2 or right["action"] != "edit":
                        self.assertEqual(left["source_sha256"], right["source_sha256"])
                    if right["stage"] == 2 or right["action"] == "hold":
                        self.assertEqual(left["integration_sha256"], right["integration_sha256"])

    def test_upstream_calibration_and_fixture_rejection(self):
        calibration = self.trial["report"]["calibration"]
        self.assertEqual(set(calibration), set(TARGETS))
        for case in calibration.values():
            self.assertGreater(len(case["failed_before"]), 0)
            self.assertLess(len(case["failed_before"]), case["checks"])
        with tempfile.TemporaryDirectory() as folder:
            (Path(folder) / "parser-base.py").write_bytes(b"unreviewed source")
            with self.assertRaisesRegex(ValueError, "Unverified fixture"):
                load(Path(folder))

    def test_long_history_with_drift_and_recovery_reproduces_packets(self):
        writer = next(r for r in self.rows if r["key"] == "markup" and r["arm"] == "author")
        test = self.trial["responses"][writer["job"]]["answer"]["test"].strip()
        with tempfile.TemporaryDirectory() as folder:
            history = History(Path(folder), "markup", writer["choice"], test)
            for stage in range(1, 6):
                history.advance(stage)
                actual = history.snapshot(stage)
                self.assertEqual(actual, self.trial["report"]["history"][str(stage)]["markup"])
                self.assertEqual(actual["steps"], 36 + 12 * stage)
                self.assertEqual(actual["views"]["contract"]["status"], "needs_review" if stage == 4 else "ready")

    def test_independent_report_anchor_recheck(self):
        with tempfile.TemporaryDirectory() as folder:
            h = History(Path(folder), "parser", 0, None)
            measured = {"status": "Checks passed.", "errors": []}
            with patch.object(release, "measure", return_value=measured):
                result = release.observe(h, {"parser-test.py": "assert True"}, "x=1", "a=2", "preflight")
            test_file = h.work / "tests.py"
            test_file.write_bytes(b"assert False")
            stale = release.read(h.home, "parser", "state:preflight")
            self.assertEqual(stale["status"], "needs_review")
            self.assertNotIn("Checks passed", stale["text"])
            test_file.write_bytes(b"assert True")
            self.assertEqual(release.read(h.home, "parser", "state:preflight")["retained_ids"], result["ids"])

    def test_release_uses_actual_previous_branches(self):
        old = {r["job"]: r for r in self.rows if r["stage"] == 5}
        rows = self.supplement["report"]
        self.assertEqual(len(rows), len(old))
        self.assertEqual({r["parent"] for r in rows.values()}, set(old))
        for job, row in rows.items():
            prior = old[row["parent"]]
            self.assertEqual((row["arm"], row["key"]), (prior["arm"], prior["key"]))
            self.assertEqual(row["before"]["errors"], prior["errors"])
            self.assertNotEqual(row["model"], prior["model"])
            self.assertEqual(row["changed"], any(row[k] != prior[k] for k in ("source_sha256", "integration_sha256")))
            self.assertEqual(row["post_edit"], "needs_review" if row["changed"] else "ready")
            self.assertEqual(row["valid"], job not in self.supplement["unusable"])
            if row["success"]:
                self.assertTrue(row["report_seen"])
                self.assertFalse(row["after"]["errors"])
                self.assertFalse(row["passing_component_changed"])
