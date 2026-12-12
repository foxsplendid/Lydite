"""Offline regressions for public-repair handoffs. No third-party project is needed."""

from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from eval.repairs import channel, dependencies, protocol, record, replay, sessions, trace_calls
from eval.repairs.cases import CASES
from eval.repairs.grade import patch as apply_edits, reference
from eval.repairs.source import canonical, digest
from lydite.folding import estimate_tokens

CODE = '''class Task:
    def solve(self, value):
        """Return a result."""
        x = value
        return x

    def other(self):
        return False
'''


def _leaf():
    return 42


def _bridge():
    return _leaf()


def _wrapper():
    def invoke():
        return _bridge()
    return invoke


class RepairTests(unittest.TestCase):
    def test_writer_charge_is_shared_across_readers_and_conditions(self):
        rows = [{"condition": key, "reader_only": 20, "rounds": 1, "requests": 2}
                for key in ("cold", "symbol", "symbol", "file")]
        costs = replay.costs(rows, {"a": {"writer_cost": 10}}, {"a": {"writer_cost": 11}})
        self.assertEqual(costs["main_text"], 90)
        self.assertEqual(costs["all_text"], 101)
        self.assertEqual(costs["per_condition_shared_writer"], {"cold": 20, "symbol": 50, "file": 30})
        self.assertEqual((costs["probe_rounds"], costs["probe_requests"]), (4, 8))

    def test_review_boundary_and_complete_case_assignments(self):
        trial = replay.reviewed()
        jobs = protocol.order(len(CASES))
        self.assertEqual(len(jobs), len(set(jobs)))
        self.assertEqual(len(jobs), len(CASES) * len(protocol.MODELS) * len(protocol.CONDITIONS))
        for index, case in enumerate(CASES):
            record = trial["cases"][case.repo]
            expected = {f"{n:02}": (model, cond) for n, (i, model, cond) in enumerate(jobs, len(CASES))
                        if i == index}
            self.assertEqual({k: (r["model"], r["condition"]) for k, r in record["reads"].items()}, expected)
        with patch.object(replay, "REVIEWED", "0" * 64), patch.object(replay, "snapshots") as load:
            with self.assertRaisesRegex(ValueError, "reviewed trial"):
                replay.replay(Path("."))
            load.assert_not_called()

    def test_observed_neighbors_include_wrapper_and_direct_callee(self):
        here = Path(__file__).resolve()
        previous = sys.getprofile()
        sample = trace_calls.observe(here.parent, (here.name, "_bridge"), _wrapper())
        self.assertIs(sys.getprofile(), previous)
        self.assertEqual(sample["result"], {"value": 42})
        self.assertEqual(sample["symbols"], [(here.name, s) for s in ("_bridge", "_leaf", "_wrapper")])
        with self.assertRaisesRegex(ValueError, "entry point"):
            dependencies.evidence({"entry": ["app.py", "absent"], "symbols": []}, "adjacent")

    def test_unmodified_caller_needs_a_changed_callee_binding(self):
        case = CASES[0]
        caller = "from helper import get\n\ndef run():\n    return get()\n"
        trees = {case.base: {"app.py": caller, "helper.py": "def get():\n    return 1\n"},
                 case.fix: {"app.py": caller, "helper.py": "def get():\n    return 2\n"}}
        sample = {"entry": ["app.py", "run"], "symbols": [["app.py", "run"], ["helper.py", "get"]],
                  "result": {"value": 1}}
        outcomes = {p: dependencies.retain(case, trees, {"observed": sample}, p)["observed"]
                    for p in dependencies.POLICIES}
        self.assertEqual(outcomes, {"file": "retained", "entry": "retained", "adjacent": "anchor_changed"})

    def test_capacity_analysis_counts_requests_per_reader(self):
        case = CASES[0]
        early = "def unique_in_window():\n    pass\n\ndef iterate():\n    return 1\n"
        trees = {case.old: {case.path: early}, case.base: {case.path: early.replace("return 1", "return 2")}}
        record = {"asset": {"keys": "AC"}, "reads": {
            "10": {"condition": "cold", "ask": "AD"}, "11": {"condition": "cold", "ask": "AB"},
            "12": {"condition": "saved", "ask": "CD"},
        }}
        counts = replay.coverage(case, trees, dict.fromkeys("ABCD", 1), {"B"}, record)
        self.assertEqual(counts, {"all_eligible": 3, "stale_eligible": 1, "cold_stable": 3,
                                  "cold_selected": 2, "cold_selected_eligible": 2, "cold_eligible": 2})

    def test_position_control_changes_labels_without_changing_observations(self):
        case = CASES[0]
        old = {k: "value-" + k for k in protocol.KEYS}
        prompt = record.rotated_prompt(case, old)
        self.assertIn(f'A. {case.probes[1][1]} => "value-B"', prompt)
        self.assertIn(f'D. {case.probes[0][1]} => "value-A"', prompt)
        trial = {"writer": {"model": "reader"}, "asset": {"keys": "AC"}, "rotation": {
            "model": "reader", "prompt_sha256": digest(prompt), "ask": "",
            "answer": '{"keep":"AC","reason":"two cases"}',
        }}
        result = replay.position_check(case, trial, old, {"B"})
        self.assertEqual(result["original"], "BD")
        self.assertTrue(result["same_letters"])
        self.assertFalse(result["same_facts"])
        self.assertEqual(result["obsolete"], 1)

    def test_probe_counts_distinguish_rechecks_from_unchanged_outcomes(self):
        frozen = {"keys": "AB", "checks": {"symbol": {"A": "retained", "B": "anchor_changed"}}}
        result = replay.visibility("symbol", frozen, {"B", "D"}, "AB")
        self.assertEqual(result, {"changed_rechecked": 1, "same_repeated": 1, "visible_repeated": 1,
                                  "stale_visible": 0, "stale_unchecked": 0, "accurate_visible": 1})
        saved = replay.visibility("saved", frozen, {"B", "D"}, "AC")
        self.assertEqual(saved["stale_unchecked"], 1)
        self.assertEqual(saved["same_repeated"], 2)
        self.assertEqual(saved["visible_repeated"], 1)

    def test_inclusive_ranges_and_reference(self):
        updated = apply_edits(CODE, "Task.solve", canonical({"edits": [
            [2, 2, "        return x + y"], [1, 1, "        x = value * 2\n        y = 1"],
        ]}))
        self.assertIn("        y = 1\n        return x + y", updated)
        self.assertTrue(updated.endswith("    def other(self):\n        return False\n"))
        self.assertEqual(reference(CODE, updated, "Task.solve"), updated)
        self.assertIsNone(apply_edits(CODE, "Task.solve", '{"edits":[]}'))

    def test_rejects_overlaps_budget_and_scope_escape(self):
        for edits in ([[1, 2, ""], [2, 2, ""]], [[True, 1, ""]], [[2, 3, ""]],
                      [[1, 1, " " * 1800]], [[2, 2, "        return x\n    outside = 1"]]):
            with self.subTest(edits=edits), self.assertRaises(ValueError):
                apply_edits(CODE, "Task.solve", canonical({"edits": edits}))

    def test_control_failures_cannot_be_hidden(self):
        case = CASES[0]
        files = {case.path: "def unique_in_window():\n    return 0\n"}
        good = {"fix": {"bug": True}, "control": {"legacy": True}}
        broken = {"fix": {"bug": True}, "control": {"legacy": False}}
        answer = canonical({"edits": [[1, 1, "    return 1"]]})
        with patch.object(replay, "run", side_effect=[good, broken, {}]) as run:
            self.assertEqual(replay.grade(case, files, "", good)["status"], "invalid")
            self.assertEqual(replay.grade(case, files, '{"edits":[]}', good)["status"], "abstained")
            run.assert_not_called()
            self.assertTrue(replay.grade(case, files, answer, good)["passed"])
            self.assertEqual(replay.grade(case, files, answer, good)["failed"], ["control.legacy"])
            with self.assertRaisesRegex(ValueError, "Incomplete"):
                replay.grade(case, files, answer, good)

    def test_store_to_host_excludes_changed_notes_without_rebinding(self):
        case = CASES[0]
        old = {"A": "stable", "D": "obsolete"}
        source = "def unique_in_window():\n    pass\n\ndef iterate():\n    return 1\n"
        trees = {case.old: {case.path: source}, case.base: {case.path: source.replace("return 1", "return 2")}}
        asset = sessions.asset(case, trees, old, {"answer": '{"keep":"AD","reason":"two cases"}'})
        self.assertEqual(asset["checks"]["symbol"], {"A": "retained", "D": "anchor_changed"})
        self.assertEqual(set(asset["checks"]["file"].values()), {"anchor_changed"})
        notes = protocol.memory(case, old, "AD", "symbol", asset["checks"])
        self.assertIn("stable", notes)
        self.assertNotIn("obsolete", notes)
        self.assertEqual(protocol.memory(case, old, "AD", "cold", asset["checks"]), "")
        self.assertIn("obsolete", protocol.memory(case, old, "AD", "saved", asset["checks"]))

    def test_paired_prompts_and_actual_costs(self):
        case = CASES[0]
        old = dict.fromkeys(protocol.KEYS, "old-endpoint")
        text = protocol.writer(case, old)
        self.assertNotIn(case.issue, text)
        self.assertNotIn(case.fix, text)
        self.assertNotIn(case.base, text)
        notes = protocol.memory(case, old, "", "history", {})
        cold = protocol.reader(case, "def unique_in_window():\n    return 1\n", "")
        warm = protocol.reader(case, "def unique_in_window():\n    return 1\n", notes)
        self.assertEqual(cold, warm.replace(notes, ""))
        self.assertNotIn("old-endpoint", cold)
        result = {"ask": "AD", "answer": '{"edits":[]}'}
        usage = replay.usage(warm, notes, result, protocol.replies(old), 7)
        self.assertEqual(usage["requests"], 2)
        self.assertEqual(usage["rounds"], 1)
        self.assertEqual(usage["input"], estimate_tokens(warm))
        self.assertEqual(usage["total"], usage["input"] + usage["output"] + usage["probe_io"] + 7)
        self.assertGreater(usage["memory"], 0)
        for query in ("ABC", "ZZ", "AA"):
            with self.assertRaises(ValueError):
                replay.usage(warm, notes, {**result, "ask": query}, old, 0)

    def test_real_probe_channel_limits_and_persists_one_answer(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            script = shutil.copyfile(channel.__file__, root / "channel.py")
            probes = {"A": "one", "B": "two", "C": "hidden"}
            sessions._packet(root, 8, "task", probes)

            def invoke(*args, text=""):
                return subprocess.run([sys.executable, "-IBS", str(script), "08", *args],
                                      input=text, text=True, capture_output=True, timeout=5)

            self.assertEqual(invoke().stdout, "task\n")
            self.assertNotEqual(invoke("ask", "AA").returncode, 0)
            self.assertEqual(invoke("ask", "BA").stdout, "two\none\n")
            self.assertNotEqual(invoke("ask", "C").returncode, 0)
            self.assertEqual(invoke("submit", text="raw\n").returncode, 0)
            self.assertNotEqual(invoke("submit", text="duplicate").returncode, 0)
            self.assertEqual(sessions.response(root, 8, "task", probes),
                             {"prompt_sha256": digest("task"), "ask": "BA", "answer": "raw"})
            with self.assertRaisesRegex(ValueError, "Packet"):
                sessions.response(root, 8, "altered", probes)
