"""Live continuation frames for observations that depend on runtime data."""

import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

from eval.handoff import behavior
from lydite.runtime_manifest import build_manifest


class BehaviorHandoffTests(unittest.TestCase):
    def test_same_runtime_keeps_observed_failures(self):
        python = Path(sys.executable)
        report = behavior.compare(python, python)
        self.assertEqual(report["before"], report["after"])
        self.assertEqual(report["before"]["runtime"], build_manifest(points=behavior.POINTS))
        for result in report["counts"].values():
            self.assertGreaterEqual(result["failures"], 2)
            self.assertEqual(result["failures"], result["still_valid_retained"])

    def test_runtime_dependency_reopens_stale_block_but_also_retests_stable_input(self):
        def observe(executable, root):
            root.mkdir()
            version = executable.name
            categories = {"first": "Ll" if version == "new" else "Cn", "second": "Pd", "third": "Lo"}
            (root / "runtime.json").write_text(json.dumps({"unicode": version, "categories": categories}))
            for name, symbol in behavior.SYMBOLS.items():
                (root / f"{name}.py").write_text(f"def {symbol}(s): return native_call(s)\n")
            return {"observations": {name: {"first": version == "new", "second": False, "third": version == "new"}
                                     for name in behavior.SYMBOLS}}

        with patch.object(behavior, "_observe", side_effect=observe):
            report = behavior.compare(Path("old"), Path("new"))
        counts = report["counts"]
        self.assertEqual(counts["file"]["stale_blocks"], 4)
        self.assertEqual(counts["symbol"]["stale_blocks"], 4)
        self.assertEqual(counts["symbol_unicode"], {
            "failures": 6, "stale_blocks": 0, "reopened": 4, "unnecessary_retests": 2,
            "still_valid_retained": 0, "unknown": 0,
        })
        for rows in report["audit"]["symbol_category"].values():
            self.assertEqual(rows["first"], {"status": "retest_needed", "changed": True})
            self.assertEqual(rows["second"], {"status": "active", "changed": False})
            self.assertEqual(rows["third"], {"status": "active", "changed": True})
        self.assertEqual(counts["symbol_category"]["stale_blocks"], 2)

    def test_missing_dispositions_cannot_count_as_reopened(self):
        frame = {f"{key}_dead_ends": [] for key in ("active", "retest_needed", "unknown")}
        with self.assertRaisesRegex(ValueError, "truncated"):
            behavior._score(frame, {"attempt": "first"}, {"first": True})
