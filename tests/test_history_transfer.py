"""Verify that historical handoffs separate old observations, current checks and answers."""

import unittest
from unittest.mock import patch

from eval import history_transfer as pilot


BEFORE = b"def first(): return 1\ndef other(): return 2\n"
AFTER = b"def first(*, flag=False): return 1\ndef other(): return 2\n"
CASES = {"probe": ("before", "after", "example", "flag", ("first", "other"))}


def fixture(revision, module):
    return {"before": BEFORE, "after": AFTER}[revision]


@patch.object(pilot, "CASES", CASES)
@patch.object(pilot, "source", fixture)
class HistoryTransferTests(unittest.TestCase):
    def test_reader_boundary_and_writer_abstention(self):
        for condition in ("cold", "summary", "file_blob", "symbol_ast"):
            with self.subTest(condition=condition):
                packet, meta = pilot.handoff("probe", condition, [])
                self.assertEqual(packet["memory"], "")
                self.assertEqual(meta, {})
        for choice in (["first", "first"], ["invented"], "other", [{}]):
            with self.assertRaises(ValueError):
                pilot.handoff("probe", "symbol_ast", choice)
        with patch.object(pilot, "source", return_value=BEFORE) as read:
            for condition in ("cold", "history", "summary"):
                packet, _ = pilot.handoff("probe", condition, ["other"])
                self.assertEqual(set(packet), {"module", "keyword", "candidates", "memory"})
                self.assertNotIn("flag=False", str(packet))
            self.assertTrue(all(c.args[0] == "before" for c in read.call_args_list))

    def test_live_mcp_dispositions(self):
        report = pilot.diagnose()
        self.assertEqual(report["symbol_ast"],
                         {"failure_still_applies": 1, "reopened_correctly": 1,
                          "unnecessary_retest": 0, "stale_block": 0})
        self.assertEqual(report["file_blob"]["unnecessary_retest"], 1)
        packet, _ = pilot.handoff("probe", "symbol_ast", ["other"])
        self.assertIn("Pass flag to other", packet["memory"])
        self.assertNotIn("Pass flag to first", packet["memory"])

    def test_declaration_oracle_and_incomplete_answers(self):
        self.assertEqual(pilot.score({"probe": "first"})["correct"], 1)
        self.assertEqual(pilot.score({"probe": "other"})["correct"], 0)
        self.assertEqual(pilot.score({"probe": None})["abstained"], 1)
        for answers in ({}, {"probe": "invented"}, {"probe": "first", "extra": None}):
            with self.assertRaises(ValueError):
                pilot.score(answers)
        for code in (b"def f(**kw): pass", b"@wrap\ndef f(): pass", b"def f(): pass\ndef f(): pass"):
            with self.assertRaises(ValueError):
                pilot.declarations(code, "flag", ("f",))
        self.assertFalse(pilot.declarations(b"def f(flag, /): pass", "flag", ("f",)))
