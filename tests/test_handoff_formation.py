"""A fresh planning round can access only prior selections and fresh observations."""

import json
import unittest
from pathlib import Path
from unittest.mock import patch

from eval.handoff import experiment as ex, formation
from eval.handoff.cases import BATCHES, BY_ID, CAPACITY
from lydite import entry_schema


def _sources(path, version, repo, keys):
    files = {}
    for key in keys:
        case = BY_ID[key]
        target = repo / ex._module_path(case)
        files.setdefault(target, []).append(f"def {case['symbol']}(arg): return arg\n")
    for target, lines in files.items():
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("".join(lines), encoding="utf-8")


class HandoffFormationTests(unittest.TestCase):
    def test_two_rounds_use_only_selected_drafts(self):
        batches = [dict.fromkeys(keys, False) for keys in BATCHES]
        calls = []
        real_call = formation.call

        def record(home, name, payload):
            if name == "plan_fold":
                calls.append(payload)
            return real_call(home, name, payload)

        with patch.object(ex, "observe", side_effect=batches), patch.object(ex, "_materialize", _sources), \
             patch.object(formation, "call", side_effect=record):
            asset = formation.freeze(Path("old"), Path("middle"))
        first, second = asset["rounds"]
        self.assertEqual(len(calls[0]["candidate_entries"]), 24)
        self.assertEqual(calls[0]["retained_ids"], [])
        self.assertEqual(len(first["kept"]), CAPACITY)
        self.assertCountEqual(calls[1]["retained_ids"], [
            entry_schema.compute_entry_id("fact", "upgrade", k.lower(), ex._trace({k: False}))
            for k in first["kept"]
        ])
        self.assertEqual([item["name"].upper() for item in calls[1]["candidate_entries"]], BATCHES[1])
        self.assertLessEqual(len(second["kept"]), CAPACITY)
        self.assertTrue(set(second["kept"]) <= set(first["kept"]) | set(BATCHES[1]))
        self.assertCountEqual(second["kept"], asset["notes"])
        self.assertNotIn("repo_root", json.dumps(asset))

    def test_an_identical_reproposal_preserves_the_first_evidence(self):
        calls = []

        def plan(home, name, payload):
            if name != "plan_fold":
                return ex.call(home, name, payload)
            candidates = [{"id": entry_schema.compute_entry_id("fact", "upgrade", i["name"], i["text"]),
                           "reason": "selected"} for i in payload["candidate_entries"]]
            calls.append(candidates)
            return {"structuredContent": {
                "candidates": candidates, "selected_indices": [0], "retained_ids": [],
                "prior": [{"id": eid, "reason": "repeated"} for eid in payload["retained_ids"]],
            }}

        def source(path, version, repo, keys):
            target = repo / ex._module_path(BY_ID["C"])
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(f"def canonicalize_version(value): return {version!r}\n", encoding="utf-8")

        with patch.object(ex, "observe", return_value={"C": True}), patch.object(ex, "_materialize", source), \
             patch.object(formation, "call", side_effect=plan):
            asset = formation.freeze(Path("old"), Path("middle"))
        self.assertEqual(calls[0], calls[1])
        self.assertEqual(asset["notes"]["C"]["batch"], 0)

    def test_reject_invalid_plans_before_writing(self):
        for indices, retained in (([0, 0], []), ([0] * (CAPACITY + 1), []), ([-1], []), ([], ["forgotten"])):
            bad = {"selected_indices": indices, "retained_ids": retained, "candidates": [{"id": "candidate"}]}
            with self.subTest(indices=indices, retained=retained), \
                 patch.object(formation, "call", return_value={"structuredContent": bad}) as call:
                with self.assertRaises(ValueError):
                    formation._checkpoint(Path("unused"), 0, {"C": True}, {})
                call.assert_called_once()

    def test_scoped_repeat_binds_the_new_result_to_the_new_release(self):
        def source(path, version, repo, keys):
            target = repo / ex._module_path(BY_ID["C"])
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(f"def canonicalize_version(value): return {version!r}\n", encoding="utf-8")

        with patch.object(ex, "observe", return_value={"C": True}), patch.object(ex, "_materialize", source):
            old = formation.freeze(Path("old"), Path("middle"))
            scoped = formation.freeze(Path("old"), Path("middle"), scoped=True)
        self.assertEqual(old["notes"], {})
        self.assertEqual(old["rounds"][1]["prior_reasons"]["C"], "anchor_changed")
        self.assertEqual(scoped["notes"]["C"]["batch"], 1)
        self.assertEqual(scoped["rounds"][1]["fresh"], "C")
        self.assertEqual(scoped["rounds"][1]["retained"], "")

    def test_release_grading_waits_for_a_frozen_selection(self):
        with patch.object(formation, "freeze", side_effect=ValueError("invalid plan")), \
             patch.object(formation.runtime, "run") as run:
            with self.assertRaisesRegex(ValueError, "invalid plan"):
                formation.replay(Path("old"), Path("middle"), Path("target"))
            run.assert_not_called()
