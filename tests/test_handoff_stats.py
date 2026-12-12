"""Reader-level contrasts and exact repository-level inference."""

import unittest

from eval.handoff.stats import paired


def row(repo, task, condition, passed, **overrides):
    return {
        "repo": repo, "task": task, "reader": "r1", "budget": 600, "asset_sha256": "a" * 64,
        "condition": condition, "passed": passed, **overrides,
    }


def pair(repo, task, before, after, **overrides):
    return [row(repo, task, "cold", before, **overrides), row(repo, task, "frame", after, **overrides)]


class HandoffStatsTests(unittest.TestCase):
    def test_pooled_and_repository_weighting_are_distinct(self):
        rows = pair("a", "1", False, True) + pair("a", "2", False, True) + pair("b", "1", True, False)
        observed = paired(reversed(rows), "cold", "frame")["r1"]
        self.assertEqual((observed["pairs"], observed["repos"]), (3, 2))
        self.assertEqual((observed["improved"], observed["regressed"], observed["ties"]), (2, 1, 0))
        self.assertEqual(observed["delta_pp"], 33.33)
        self.assertEqual(observed["repo_delta_pp"], 0)
        self.assertEqual(observed["p_two_sided"], 1)

    def test_exact_two_sided_signs_flip_whole_repositories(self):
        rows = [r for i in range(10) for r in pair("a", str(i), False, True)]
        rows += pair("b", "1", False, True) + pair("c", "1", False, True) + pair("c", "2", False, False)
        rows += pair("d", "1", True, True)
        observed = paired(rows, "cold", "frame")["r1"]
        self.assertEqual(observed["repos"], 4)
        self.assertEqual(observed["ties"], 2)
        self.assertEqual(observed["repo_delta_pp"], 62.5)
        self.assertEqual(observed["p_two_sided"], 2 / 8)
        self.assertIn("0.25", observed["note"])
        reverse = paired(rows, "frame", "cold")["r1"]
        self.assertEqual(reverse["p_two_sided"], 2 / 8)
        self.assertEqual(reverse["repo_delta_pp"], -62.5)

    def test_readers_and_unobserved_outcomes(self):
        rows = pair("a", "x", False, False) + pair("a", "y", False, None)
        rows += [row("b", "z", "cold", True), row("b", "z", "frame", False, reader="r2")]
        rows += [row("c", "unused", "summary", True)]
        observed = paired(rows, "cold", "frame")
        self.assertEqual((observed["r1"]["pairs"], observed["r1"]["missing"]), (1, 2))
        self.assertEqual(observed["r1"]["repos"], 1)
        self.assertEqual(observed["r1"]["ties"], 1)
        self.assertEqual(observed["r1"]["p_two_sided"], 1)
        self.assertEqual((observed["r2"]["pairs"], observed["r2"]["missing"]), (0, 1))
        for key in ("delta_pp", "repo_delta_pp", "p_two_sided"):
            self.assertIsNone(observed["r2"][key])
        self.assertTrue(observed["r2"]["note"])
        self.assertEqual(paired([], "cold", "frame"), {})

    def test_rejects_duplicates_mismatches_and_malformed_outcomes(self):
        before, after = pair("a", "x", False, None)
        for altered in (before, {**after, "asset_sha256": "b" * 64}, {**after, "budget": 700},
                        {**after, "budget": True}, {**after, "passed": 0}, {**after, "reader": ""},
                        {k: v for k, v in after.items() if k != "passed"}):
            with self.subTest(row=altered), self.assertRaises(ValueError):
                paired([before, altered], "cold", "frame")
        with self.assertRaises(ValueError):
            paired([before], "cold", "cold")
