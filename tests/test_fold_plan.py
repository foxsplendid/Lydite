"""Draft selection is advisory and must not mutate or promote evidence."""

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from eval.history_transfer import call
from lydite import fold_plan, store, transcripts
from lydite import entry_schema as ES


def observation(name, rel="a.py", **values):
    return {"kind": "fact", "name": name, "text": f"Observed {name}", "origin": "tool_verified",
            "anchors": [{"anchor_kind": "symbol_ast", "rel_path": rel, "selector": ["run"]}], **values}


class FoldPlanTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "memory"
        self.repo = Path(tmp.name) / "repo"
        self.repo.mkdir()
        store.init_store(self.root)
        store.register_project(self.root, "demo", self.repo)
        for name in ("a.py", "b.py"):
            (self.repo / name).write_text("def run(): return 1\n", encoding="utf-8")

    def plan(self, items, retained=(), capacity=2):
        return call(self.root, "plan_fold", {
            "project": "demo", "capacity": capacity, "candidate_entries": items, "retained_ids": list(retained)
        })["structuredContent"]

    def save(self, items):
        result = call(self.root, "fold_context", {
            "project": "demo", "task_id": "probe", "fold_key": "first", "summary": "Checked calls.",
            "candidate_entries": items,
        })["structuredContent"]
        return [x["id"] for x in result["proposed_entries"]]

    def test_read_only_source_coverage_cli_and_mcp_agree(self):
        items = [observation("one"), observation("two"), observation("three", "b.py"), observation("one")]
        with patch.object(store, "_connect_rw", side_effect=AssertionError("write")):
            plan = self.plan(items)
        self.assertEqual(plan["selected_indices"], [0, 2])
        self.assertEqual([r["reason"] for r in plan["candidates"]], ["selected", "capacity", "selected", "duplicate"])
        self.assertNotIn("Observed", json.dumps(plan))
        self.assertNotIn(str(self.repo), json.dumps(plan))
        output = subprocess.check_output(
            [sys.executable, "-B", "-m", "lydite", "fold", "plan", "--root", str(self.root), "-"],
            input=json.dumps({"project": "demo", "capacity": 2, "candidate_entries": items}), text=True,
        )
        self.assertEqual(json.loads(output), plan)
        self.assertFalse(transcripts.transcripts_db_path(self.root).exists())
        chosen = self.save([items[i] for i in plan["selected_indices"]])
        self.assertEqual(chosen, [plan["candidates"][i]["id"] for i in (0, 2)])

    def test_recheck_uses_first_snapshot_and_only_the_selected_dependency(self):
        manifest = self.repo / "runtime.json"
        manifest.write_text('{"packages":{"dep":"1","other":"1"}}', encoding="utf-8")
        item = observation("one")
        item["anchors"].append({"anchor_kind": "config_key", "rel_path": "runtime.json",
                                "selector": ["packages", "dep"]})
        ids = self.save([item])
        first = call(self.root, "get_entry", {"id": ids[0]})["structuredContent"]["entry"]
        manifest.write_text('{"packages":{"dep":"1","other":"2"}}', encoding="utf-8")
        plan = self.plan([item], ids)
        self.assertEqual(plan["retained_ids"], ids)
        self.assertEqual(plan["selected_indices"], [])
        self.assertEqual(plan["candidates"][0]["reason"], "same_draft")
        missing_binding = self.plan([observation("one")], ids)
        self.assertEqual(missing_binding["prior"][0]["reason"], "evidence_conflict")
        self.assertEqual(missing_binding["retained_ids"], [])
        manifest.write_text('{"packages":{"dep":"2","other":"2"}}', encoding="utf-8")
        changed = self.plan([item], ids)
        self.assertEqual(changed["prior"][0]["reason"], "anchor_changed")
        self.assertEqual(changed["candidates"][0]["reason"], "needs_new_evidence")
        self.assertEqual((changed["retained_ids"], changed["selected_indices"]), ([], []))
        manifest.write_text("{", encoding="utf-8")
        self.assertEqual(self.plan([], ids)["prior"][0]["reason"], "anchor_unknown")
        after = call(self.root, "get_entry", {"id": ids[0]})["structuredContent"]["entry"]
        self.assertEqual(after["anchors"], first["anchors"])
        self.assertEqual(after["state"], "draft")

    def test_named_replacement_and_contradictory_new_reports(self):
        older = observation("compat")
        ids = self.save([older])
        updated = observation("compat", text="Release two supports the keyword")
        plan = self.plan([updated], ids)
        self.assertEqual(plan["prior"][0]["reason"], "new_observation")
        self.assertEqual(plan["selected_indices"], [0])
        self.assertEqual(plan["retained_ids"], [])
        for pair in ([older, updated], [updated, older], [updated, {**updated, "ref": "another source"}]):
            conflict = self.plan(pair, ids)
            self.assertEqual([c["reason"] for c in conflict["candidates"]], ["conflict", "conflict"])
            self.assertEqual((conflict["selected_indices"], conflict["retained_ids"]), ([], []))
        unnamed = self.plan([observation("", text="First"), observation("", text="Second")])
        self.assertEqual(unnamed["selected_indices"], [0, 1])

    def test_unverified_expired_missing_and_linked_items_do_not_displace_direct_observations(self):
        items = [observation("a", origin="agent_inferred"),
                 observation("b", valid_from="2099-01-01T00:00:00Z"),
                 observation("c", recorded_at="2000-01-01T00:00:00Z", valid_until="2001-01-01T00:00:00Z"),
                 observation("d", "missing.py"),
                 observation("e", links=[{"to_id": "e_0123456789ab", "rel_type": "depends_on"}]),
                 observation("f", anchors=[], ref="manual"), observation("g")]
        plan = self.plan(items, capacity=1)
        self.assertEqual(plan["selected_indices"], [6])
        self.assertEqual([r["reason"] for r in plan["candidates"]],
                         ["manual_review", "outside_window", "outside_window", "anchor_unavailable",
                          "manual_review", "manual_review", "selected"])
        self.assertEqual(self.plan(items, capacity=0)["selected_indices"], [])

    def test_previous_draft_scope_and_shared_capacity(self):
        ids = self.save([observation("left"), observation("right", "b.py")])
        plan = self.plan([observation("first"), observation("second")], ids)
        self.assertEqual(plan["selected_indices"], [0])
        self.assertEqual(plan["retained_ids"], ids[1:])
        self.assertEqual(self.plan([observation("left")])["candidates"][0]["reason"], "existing_record")
        store.register_project(self.root, "other", self.repo)
        result = fold_plan.plan_fold(self.root, {"project": "other", "capacity": 1, "retained_ids": ids})
        self.assertEqual(result["retained_ids"], [])
        self.assertEqual({x["reason"] for x in result["prior"]}, {"unavailable"})

    def test_failed_replacement_does_not_discard_a_live_prior(self):
        ids = self.save([observation("one")])
        plan = self.plan([observation("one", "missing.py", text="New result")], ids)
        self.assertEqual(plan["candidates"][0]["reason"], "anchor_unavailable")
        self.assertEqual(plan["retained_ids"], ids)

    def test_existing_unrequested_draft_does_not_take_a_slot(self):
        a = observation("one")
        b = observation("one", text="Another saved observation")
        ids = self.save([a, b])
        plan = self.plan([b], ids[:1])
        self.assertEqual(plan["candidates"][0]["reason"], "existing_record")
        self.assertEqual(plan["retained_ids"], ids[:1])

    def test_equivalent_anchor_spellings_and_default_values_collapse(self):
        first = observation("one")
        second = observation("one", why="", anchors=[{"rel_path": "a.py#run", "anchor_kind": "symbol_ast"}])
        plan = self.plan([first, second])
        self.assertEqual(plan["selected_indices"], [0])
        self.assertEqual(plan["candidates"][1]["reason"], "duplicate")

    def test_same_id_cannot_hide_changed_validity_or_declared_lineage(self):
        item = observation("one")
        ids = self.save([item])
        for change in ({"valid_until": "2099-01-01T00:00:00Z"},
                       {"valid_from": "2000-01-01T00:00:00Z"},
                       {"links": [{"to_id": "e_0123456789ab", "rel_type": "derived_from"}]}):
            with self.subTest(change=change):
                result = self.plan([{**item, **change}], ids)
                self.assertEqual(result["retained_ids"], [])
                self.assertEqual(result["prior"][0]["reason"], "evidence_conflict")
                self.assertEqual(result["selected_indices"], [])

    def test_planning_enforces_proposal_limits_and_never_initializes_a_store(self):
        base = {"project": "demo", "capacity": 2}
        empty = self.repo / "never-created"
        with self.assertRaises(ES.EntryValidationError):
            fold_plan.plan_fold(empty, base)
        self.assertFalse(empty.exists())
        bad = [{"capacity": cap} for cap in (-1, True, 21, "1")]
        bad.extend([{"retained_ids": ["e_0123456789ab"] * 2}, {"retained_ids": ["invalid"]},
                    {"candidate_entries": [observation("a")] * (fold_plan.MAX_INPUTS + 1)}])
        for change in ({"origin": "external_doc"}, {"origin": "user_stated"}, {"action": "retract"},
                       {"project": "other"}, {"anchors": [{"rel_path": "../outside"}]}):
            bad.append({"candidate_entries": [observation("a", **change)]})
        for params in bad:
            with self.subTest(params=params), self.assertRaises(ES.EntryValidationError):
                fold_plan.plan_fold(self.root, {**base, **params})
