"""Verify the record and the durable host boundary without public Git mirrors."""

import tempfile
import unittest
from pathlib import Path

from eval.resume.__main__ import trial
from eval.resume.host import TaskHost
from eval.resume.protocol import BUDGET, ISSUES
from eval.resume.replay import schedule


class TaskPilotTests(unittest.TestCase):
    def test_record_is_complete_and_paired(self):
        record = trial()
        self.assertEqual(len(record["answers"]), 16)
        self.assertEqual(len(record["ledger"]), 16)
        for job, row in zip(schedule(), record["ledger"], strict=True):
            self.assertEqual(job, (row["case"], row["stage"], row["mode"]))
            self.assertIn(row["job"], record["answers"])
            self.assertLessEqual(row["history_tokens"], BUDGET)
            if row["mode"] == "auto":
                self.assertFalse(row["stale_before_shown"])
                self.assertLessEqual(row["host"]["retained"], 4)

    def test_fresh_stdio_processes_recover_only_current_reports(self):
        with tempfile.TemporaryDirectory() as path:
            host = TaskHost(Path(path), "wrap")
            for i in (1, 2):
                host.checkpoint(i, {
                    "base": {"feature.py": f"n = {i}"},
                    "tree": {"feature.py": f"n = {i + 1}"},
                    "summary": "Unverified free text.",
                    "before": f"Failure {i}.", "after": f"Pass {i}.",
                })
                text, costs = host.resume()
                self.assertEqual(costs["writes"], 2 * i)
                self.assertEqual(costs["retained"], i + 1)
                self.assertIn(ISSUES["wrap"][0], text)
                self.assertIn(f"Pass {i}.", text)
                self.assertNotIn("Failure", text)
                self.assertNotIn("Unverified free text.", text)
            self.assertNotIn("Pass 1.", text)
            self.assertEqual(costs["withheld"], {"anchor_changed": 3})
