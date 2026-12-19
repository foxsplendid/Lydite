"""Small offline checks for the live pilot protocol. Never run model answers here."""

import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from eval.repairs.protocol import MEMORY_BUDGET, MODELS
from eval.repairs.source import canonical
from eval.stages import cache, continuation, longitudinal, nested, retrieval, sessions, witness, witness_score
from eval.stages.cases import Story
from eval.stages.channel import validate
from eval.stages.memory import handoff, history, slots, verify
from eval.stages.protocol import apply, menu, parse, schedule
from eval.stages.replay import coverage, demand, grade, reviewed, usage
from eval.stages.sessions import parents
from eval.stages.upstream import combined, new_tests
from lydite.folding import estimate_tokens


STORY = Story("example/app", "app", "start", ("one", "two"), ("f1", "f2"), "Call dispatch.",
              ("First", "Second"), {"api": ("query",), "helper": ("compute",)}, ("Call query",))


def snapshot(value):
    return {"app/api.py": "def query():\n    return compute()\n",
            "app/helper.py": f"def compute():\n    return {value}\n"}


def observed(value):
    return {"1": {"outcome": {"value": value}, "visited": "AB"}}


class CheckpointTests(unittest.TestCase):
    def setUp(self):
        self.trees = {"start": snapshot(1), "one": snapshot(2), "two": snapshot(1)}
        self.probes = [observed(v) for v in (1, 2, 1)]
        self.menus = [menu(STORY, tree, probe)
                      for tree, probe in zip(self.trees.values(), self.probes, strict=True)]
        self.old = {"1": self.menus[0]["1"]}

    def test_cross_module_change_and_revert(self):
        self.assertEqual(verify(STORY, self.trees, self.probes, [self.old], "entry"), {"01": "retained"})
        for choices in ([self.old], [self.old, {}]):
            self.assertEqual(verify(STORY, self.trees, self.probes, choices, "calls"),
                             {"01": "anchor_changed"})
        past = [{"kept": self.old}, {"kept": {}}]
        text, _ = handoff(STORY, self.trees, self.probes, self.menus, past, "rolling")
        self.assertIn("Recheck", text)
        self.assertNotIn("value", text)

    def test_deferred_scoring_sees_only_its_own_prefix(self):
        jobs = {"00": (0, 0, MODELS[0], "scout"), "01": (0, 1, MODELS[1], "cold"),
                "02": (0, 2, MODELS[1], "cold")}
        replies = [{"keep": [], "why": "none"}, {"keep": [], "why": "none", "edits": []}, {"edits": []}]
        with (patch.object(sessions, "STORIES", [STORY]), patch.object(sessions, "schedule", return_value=jobs),
              patch.object(sessions, "run", side_effect=self.probes),
              patch.object(sessions, "respond", side_effect=[{"ask": [], "answer": canonical(v)} for v in replies])):
            records = list(sessions.sessions(0, self.trees, directory=Path(".")))
        self.assertEqual([len(r.menus) for r in records], [1, 2, 3])
        self.assertEqual([r.probes[-1] for r in records], self.probes)

    def test_refresh_only_replaces_blocked_measurements(self):
        old = {"1": self.old["1"], "B": "B. helper.py compute | return 1"}
        text, decisions, fresh = continuation.context(
            STORY, self.trees, self.probes[:2], self.menus[:2], [{"kept": old}], "refresh",
        )
        self.assertEqual(set(decisions.values()), {"anchor_changed"})
        self.assertEqual(fresh, ["1"])
        self.assertIn('"value":2', text)
        self.assertNotIn("return 1", text)
        self.assertIn("B. Source evidence changed", text)

    def test_release_draft_depends_on_test_and_implementation(self):
        path = "src/packaging/specifiers.py"
        original = {path: "class SpecifierSet:\n    def filter(self):\n        return 1\n"}
        changed = {path: original[path].replace("return 1", "return 2")}
        fact = "An earlier check failed."
        self.assertEqual(witness.verify(original, original, "old", fact), fact)
        for after in (changed, {**original, witness.PATH: "changed"}):
            result = witness.verify(original, after, "old", fact)
            self.assertIn("Recheck", result)
            self.assertNotIn(fact, result)

    def test_new_observation_replaces_old_without_rebinding(self):
        self.trees["two"] = snapshot(2)
        choices = [self.old, {"1": self.menus[1]["1"]}]
        self.assertEqual(verify(STORY, self.trees, self.probes, choices, "calls"), {"11": "retained"})
        self.assertEqual(slots([dict.fromkeys("ABC"), dict.fromkeys("BED")]), ["1B", "1E", "1D", "0A"])

    def test_measurement_and_requirement_can_expire_independently(self):
        modules = {nested.FIELDS: "fields", nested.SCHEMA: "schema"}
        suite = {nested.TEST: "test"}
        report = {f"tests.test_fields.Test{n.title()}Nested.test_{n}_nested_partial_propagated_to_nested": True
                  for n in nested.CONTAINERS}
        original = nested.SECOND + nested.CONTRACT
        changed = {**modules, nested.SCHEMA: "new"}
        single = nested.receipt(modules, changed, suite, report, False)
        joint = nested.receipt(modules, changed, suite, report, True, current_issue=original)
        self.assertIn("1 passed", single)
        self.assertNotIn("1 passed", joint)
        self.assertIn(original, joint)
        revoked = nested.receipt(modules, modules, suite, report, True, current_issue="revised")
        self.assertIn("1 passed", revoked)
        self.assertNotIn(original, revoked)
        changed_both = nested.receipt(modules, changed, suite, report, True, current_issue="revised")
        self.assertNotIn(original, changed_both)
        self.assertNotIn("1 passed", changed_both)

    def test_search_then_recheck_prior_tasks(self):
        for module, query, target, other, _ in retrieval.CASES:
            for issues in ((target, other), (other, target)):
                with self.subTest(repo=module.STORY.repo, first=issues[0]):
                    report = retrieval.rank(query, target, issues)
                    self.assertEqual(report["before"], {"rank": 1, "retained": True, "reason": "retained"})
                    self.assertFalse(report["after"]["retained"])

    def test_origin_and_scope(self):
        data = {"why": "use", "keep": ["B:1", "1"]}
        kept, _ = parse(0, ["1B"], canonical(data), self.menus[0])
        self.assertIn("return 1", kept["B"])
        for keys in (["A:1"], ["B:2"], ["1", "1"], ["2"], ["B"], ["B:0"]):
            with self.subTest(keys=keys), self.assertRaises(ValueError):
                parse(0, ["1B"], canonical({**data, "keep": keys}), self.menus[0])

    def test_edit_only_requested_bodies(self):
        files = self.trees["start"]
        edits = [["A", 1, 1, "    return compute() + 1"], ["B", 1, 1, "    return 3"]]
        changed = apply(STORY, files, ["AB"], edits)
        self.assertIn("+ 1", changed["app/api.py"])
        self.assertIn("return 3", changed["app/helper.py"])
        self.assertEqual(files, snapshot(1))
        row = {"edits": edits, "ask": ["AB"], "stage": 1}
        with patch("eval.stages.replay.run", return_value={"repair": {"fixed": True}}):
            self.assertEqual(grade(STORY, files, row, {"repair": {"fixed": True}})["edited_multiple_files"], 1)
        with self.assertRaises(ValueError):
            apply(STORY, files, ["A"], edits)
        with self.assertRaises(ValueError):
            apply(STORY, files, ["B"], [["B", 1, 1, "    return 3\nother = 5"]])

    def test_history_does_not_backfill_older_copy(self):
        menus = [self.menus[0], {"1": "Z" * 3000, "A": "recent"}]
        history_text, selected = history(STORY, [{"ask": ["1B"]}, {"ask": ["A1"]}], menus)
        self.assertEqual(list(selected), ["1A", "0B"])
        self.assertNotIn("Call query", history_text)
        self.assertLessEqual(estimate_tokens(history_text), MEMORY_BUDGET)

    def test_visible_values_and_repeated_requests_are_distinct(self):
        past = [{"ask": ["AB1"], "kept": self.old}]
        row = {"policy": "entry", "ask": ["AB"], "decisions": {"01": "retained"}, "answer": "{}"}
        report = demand(STORY, row, past, self.menus[:2], self.probes[:2])
        self.assertEqual((report["unchanged"], report["changed"], report["cross_module"]), (1, 1, 1))
        self.assertEqual(report["read_multiple_files"], 1)
        indirect = demand(STORY, {**row, "ask": ["1"]}, past, self.menus[:2], self.probes[:2])
        self.assertEqual((indirect["cross_module"], indirect["read_multiple_files"]), (1, 0))
        self.assertEqual((report["stale_shown"], report["stale_unchecked"]), (1, 1))
        costs = usage({"prompt": "old", "menu": self.menus[1]}, row, "old")
        self.assertEqual(costs["text"], costs["input"] + costs["tool_io"] + costs["output"])


class ProtocolTests(unittest.TestCase):
    def test_noop_and_unnecessary_edits(self):
        expected = {"repair": {"bug": True}}
        noop = {"edits": []}
        self.assertTrue(longitudinal.score(STORY, {}, noop, expected, expected)["correct_noop"])
        self.assertFalse(longitudinal.score(STORY, {}, noop, {}, expected)["passed"])
        with patch.object(longitudinal, "grade", return_value={"passed": True}):
            result = longitudinal.score(STORY, {}, {"edits": [1]}, expected, expected)
        self.assertTrue(result["behavior_passed"])
        self.assertFalse(result["passed"])

    def test_complete_and_changed_tests_are_separate(self):
        story = sessions.STORIES[0]
        names = ["test.TestX.test_specifier_filter[one]", "test.TestX.test_filter_exclusionary_bridges[two]"]
        self.assertEqual(new_tests(story, 1, names), {names[1]})
        records = {key: {"policy": "cold", "model": "reader"} for key in "abc"}
        local = {key: {"passed": key != "b"} for key in records}
        upstream = {key: {"status": "passed" if key != "a" else "failed"} for key in records}
        self.assertEqual(combined(records, local, upstream)["cold"]["reader"],
                         {"tasks": 3, "hidden": 2, "module": 2, "both": 1})
        with self.assertRaises(ValueError):
            combined(records, local, {})

    def test_coverage_separates_required_edits_and_optional_requests(self):
        shared = {"reader": "reader", "repo": "project", "task": "one", "asset_sha256": "a"}
        cold = {**shared, "condition": "cold", "id": "00", "unchanged_keys": "1AB"}
        base = {"00": {"ask": ["1AB", "23"], "answer": canonical({"edits": [["B", 1, 1, "    pass"]]})}}
        rows = [cold]
        for p in ("history", "saved", "entry", "calls"):
            rows.append({**shared, "condition": p, "id": p,
                         "evidence": {"01": "same", "0B": "same", "02": "outcome"}})
            base[p] = {"decisions": {"01": "anchor_changed", "0B": "retained", "02": "retained"}}
        self.assertEqual(coverage(rows, base)["calls"],
                         {"probe": {"blocked": 1}, "inspect": {"absent": 1}, "edit": {"shown": 1},
                          "all_probes": {"blocked": 1, "stale": 1, "absent": 1}})
        rows[1]["asset_sha256"] = "b"
        with self.assertRaisesRegex(ValueError, "Different checkpoint"):
            coverage(rows, base)

    def test_distinct_bounded_requests(self):
        keys = "ABCD1234"
        validate(["AB1", "2", "CD"], keys)
        for batches in (["AB", "A"], ["A", "B", "1", "2"], ["ABC", "123", "D"], ["1X"], ["ABCD"]):
            with self.subTest(batches=batches), self.assertRaises(ValueError):
                validate(batches, keys)

    def test_same_second_checkpoint_except_rolling(self):
        a, b = MODELS
        rows = {(0, a, "scout"): "start", (1, b, "cold"): "fixed",
                (1, a, "calls"): "one", (1, b, "calls"): "two"}
        for model, own in ((a, "one"), (b, "two")):
            self.assertEqual(parents(0, 2, model, "calls", rows), ["start", "fixed"])
            self.assertEqual(parents(0, 2, model, "rolling", rows), ["start", own])

    def test_reviewed_schedule_and_tamper_gate(self):
        records = reviewed()
        self.assertEqual(len(longitudinal.checked()), 32)
        self.assertEqual(len(witness_score.checked()), 12)
        self.assertEqual(len(nested.reviewed()), 22)
        with patch.object(nested, "REVIEWED", "0" * 64), self.assertRaises(ValueError):
            nested.reviewed()
        for module in (longitudinal, witness_score):
            with patch.object(module, "REPLAY_PROTOCOL", "0" * 64), self.assertRaises(ValueError):
                module.checked()
        jobs = schedule()
        self.assertEqual(len(records), 92)
        for key, row in records.items():
            self.assertEqual((row["stage"], row["model"], row["policy"]), jobs[key][1:])
            validate(row["ask"], set(sessions.STORIES[jobs[key][0]].index) | set("123456"))
            self.assertEqual(len(row["packet_sha256"]), 64)
            if row["stage"] == 2:
                self.assertEqual(set(json.loads(row["answer"])), {"edits"})
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "trial.json"
            path.write_text("{}", encoding="utf-8")
            with patch("eval.stages.replay.TRIAL", path), self.assertRaisesRegex(ValueError, "Unreviewed"):
                reviewed()

    def test_nested_followup_keeps_matched_controls(self):
        records = nested.reviewed()
        schedule = nested.jobs()
        self.assertEqual(len(set(schedule.values())), 20)
        for number, (state, model, policy) in schedule.items():
            row = records[number]
            self.assertEqual((row["state"], row["model"], row["policy"]), (state, model, policy))
            validate(row["ask"], set(nested.STORY.index) | set("123"))
            if policy == "issue":
                self.assertIn((state, model, "joint"), schedule.values())
                self.assertIn((state, model, "cold"), schedule.values())

    def test_cache_controls_and_plan_are_frozen(self):
        records = cache.reviewed()
        self.assertEqual(len(records), 32)
        self.assertEqual(len(cache.TASKS["other"]), len(cache.TASKS["relevant"]))
        schedule = cache.jobs()
        self.assertEqual(set(schedule.values()), {(s, m, p) for s in cache.STATES for m in MODELS
                                                  for p in ("cold", "checks", "other", "relevant")})
        for key, expected in schedule.items():
            row = records[key]
            self.assertEqual((row["state"], row["model"], row["policy"]), expected)
            validate(row["ask"], set(cache.STORY.index) | set("123"))
        with patch.object(cache, "plan_hash", return_value="0" * 64), self.assertRaises(ValueError):
            cache.reviewed()
