"""Exercise the paired agreement protocol without third-party code or a network."""

import json
from pathlib import Path
import tempfile
import unittest

from eval.lifecycle.__main__ import record
from eval.lifecycle.cases import CASES
from eval.lifecycle.history import histories
from eval.lifecycle.protocol import GROUPS, schedule
from eval.resume.host import TaskHost, _call
from eval.resume.protocol import ISSUES


class LifecyclePilotTests(unittest.TestCase):
    def test_pairing_and_visibility(self):
        trial = record("trial")
        report = trial["report"]
        self.assertEqual(len(trial["answers"]), 20)
        for (i, mode, model), row in zip(schedule(), report["sessions"], strict=True):
            self.assertEqual((mode, model), (row["mode"], row["model"]))
            self.assertEqual(set(GROUPS[i]), set(row["tasks"]))
            self.assertEqual(set(GROUPS[i]), set(trial["answers"][row["job"]]))
            for task in row["tasks"].values():
                self.assertLessEqual(task["history"], 600)
                if mode == "resume":
                    self.assertFalse(task["old_literal"])
        diagnostic = record("diagnostic")
        self.assertEqual(len(diagnostic["answers"]), 8)
        for mode in ("pending", "reviewed"):
            keys = [k for row in diagnostic["report"] if row["mode"] == mode for k in row["failures"]]
            self.assertCountEqual(keys, CASES.keys())

    def test_recovery_precedes_reader_scoring(self):
        host = record("trial")["report"]["host"]
        for key, (text, stats) in histories().items():
            case = CASES[key]
            if case.event in ("completed", "withdrawn", "none"):
                self.assertEqual((text, stats["retained"]), ("", 0))
            else:
                self.assertEqual(stats["retained"], 1)
                self.assertEqual(json.loads(text.splitlines()[1])["text"], case.replacement or case.original)
            self.assertEqual(stats, host[key])

    def test_colorama_original_request_stays_unchanged_after_explicit_completion(self):
        with tempfile.TemporaryDirectory() as folder:
            host = TaskHost(Path(folder), "ansi")
            issue = host._artifact("issue-1", ISSUES["ansi"][0])
            host._save("open", [issue], "Opened release one.")
            host._save("next", [host._artifact("issue-2", ISSUES["ansi"][1])], "Opened release two.")
            query = {"project": "ansi"}
            before = _call(host.db, "resume_task", query)["structuredContent"]
            old, = [json.loads(line)["id"] for line in before["text"].splitlines()[1:]
                    if json.loads(line)["text"] == ISSUES["ansi"][0]]
            event = host._artifact("done", f"lydite-requirement/1 completed {old}")
            host._save("closed-first", [dict(event, name="issue-1", supersedes=old)], "Release one complete.")
            after = _call(host.db, "resume_task", query)["structuredContent"]
            self.assertEqual((host.workspace / "issue-1").read_text().strip(), ISSUES["ansi"][0])
            self.assertNotIn("Defer those three operations", after["text"])
            self.assertIn(ISSUES["ansi"][1], after["text"])
            self.assertEqual(after["withheld"], {"completed": 1, "superseded": 1})
