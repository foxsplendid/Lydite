"""Task recovery across fresh MCP instances and real changes to the evidence files."""

from contextlib import closing
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from eval.history_transfer import call
from lydite import fold_plan, folding, gc, store, transcripts
from lydite import entry_schema as ES


class ResumeTaskTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.repo = Path(folder.name) / "repo"
        self.repo.mkdir()
        self.root = Path(folder.name) / "db"
        store.init_store(self.root)
        store.register_project(self.root, "project", self.repo)
        self.index = 0

    def evidence(self, path, text, **kwargs):
        (self.repo / path).write_text(text + "\n", encoding="utf-8")
        return {"kind": "fact", "origin": "tool_verified", "text": text,
                "anchors": [{"anchor_kind": "file_blob", "rel_path": path}], **kwargs}

    def save(self, *items, task="repair", project="project"):
        self.index += 1
        key = f"key-{self.index}"
        data = call(self.root, "fold_context", {
            "project": project, "task_id": task, "session": key, "fold_key": key,
            "summary": "Private summary", "active_frontier": ["Unreviewed instruction"],
            "raw_episode": "Do not restore this transcript.", "candidate_entries": list(items),
        })["structuredContent"]
        return [e["id"] for e in data["proposed_entries"]]

    def resume(self, **params):
        with patch.object(store, "_connect_rw", side_effect=AssertionError("unexpected write")):
            return call(self.root, "resume_task", {"project": "project", **params})["structuredContent"]

    def assert_missing_episode_blocks_recovery(self, key):
        # Temporarily break one reference in this test's disposable transcripts DB.
        missing = folding._fold_episode_id(key)
        with closing(store._connect_rw(transcripts.transcripts_db_path(self.root))) as con:
            rename = "UPDATE episodes SET episode_id=? WHERE episode_id=?"
            self.assertEqual(con.execute(rename, ("unreachable", missing)).rowcount, 1)
            try:
                self.assertIsNone(transcripts.get_episode_ro(self.root, missing))
                for options in ({}, {"view": "approved", "compact": True, "topic": "fact:color"}):
                    result = self.resume(**options)
                    self.assertEqual(result["retained_ids"], [])
                    self.assertEqual(result["withheld"], {"checkpoint_unavailable": 1})
            finally:
                con.execute(rename, (missing, "unreachable"))
        self.assertIsNotNone(transcripts.get_episode_ro(self.root, missing))

    def test_fresh_reader_recovers_earlier_evidence_without_supplied_ids(self):
        requirement = self.evidence("issue", "Preserve sort order.", name="requirement")
        check = self.evidence("run", "Earlier test succeeded.", kind="state", name="test")
        decision = self.evidence("idea", "Unapproved alternative.", kind="decision")
        original = {
            "project": "project", "task_id": "repair", "session": "writer", "fold_key": "initial",
            "summary": "Initial findings", "candidate_entries": [requirement, check, decision],
        }
        saved = call(self.root, "fold_context", original)["structuredContent"]
        ids = [item["id"] for item in saved["proposed_entries"]]
        first = ids[0]
        self.save()
        old = call(self.root, "get_continuation_frame", {"project": "project"})["structuredContent"]
        self.assertNotIn(requirement["text"], old["text"])
        self.assertNotIn(first, old["text"])
        self.assertFalse(store.search_entries(self.root, "sort order", project="project", use_vectors=False))
        retry = call(self.root, "fold_context", original)["structuredContent"]
        self.assertTrue(retry["idempotent_replay"])
        (self.repo / "run").write_text("new run", encoding="utf-8")
        for supplied, expected in (([], []), (ids, [first])):
            plan = call(self.root, "plan_fold", {
                "project": "project", "capacity": 4, "retained_ids": supplied,
            })["structuredContent"]
            self.assertEqual(plan["retained_ids"], expected)
        result = self.resume()
        self.assertEqual(result["retained_ids"], [first])
        self.assertEqual(result["withheld"], {"anchor_changed": 1, "manual_review": 1})
        self.assertIn(requirement["text"], result["text"])
        for value in ("Earlier test", "Unapproved alternative", "Private summary", "Unreviewed instruction", "transcript"):
            self.assertNotIn(value, str(result))
        self.assertEqual(store.get_entry(self.root, first)["state"], "draft")
        self.assertEqual(self.resume(), result)

    def test_same_slot_conflict_stays_blocked_when_newer_fact_is_confirmed(self):
        self.save(self.evidence("old", "Use red.", name="color"))
        second, = self.save(self.evidence("new", "Use blue.", name="color"))
        self.assertEqual(self.resume()["withheld"], {"conflict": 2})
        self.assert_missing_episode_blocks_recovery("key-2")
        (self.repo / "new").write_text("Changed evidence", encoding="utf-8")
        self.assertEqual(self.resume()["retained_ids"], [])
        (self.repo / "new").write_text("Use blue.\n", encoding="utf-8")
        store.transition_state(self.root, second, "confirmed")
        self.assertEqual(self.resume()["retained_ids"], [])

    def test_no_cross_task_or_project_rebinding_and_closed_task(self):
        old = self.evidence("prior", "Earlier task only.")
        eid, = self.save(old)
        store.register_project(self.root, "unrelated", self.repo)
        self.save(self.evidence("secret", "Different project"), project="unrelated")
        self.save(old, task="duplicate")
        self.assertEqual(self.resume()["status"], "ambiguous")
        self.assertEqual(self.resume(task_id="duplicate")["retained_ids"], [])
        self.assertEqual(self.resume(task_id="repair")["retained_ids"], [eid])
        folding.resolve_task_folds(self.root, project="project", task_id="repair")
        self.assertEqual(self.resume(task_id="repair")["status"], "closed")
        self.assertEqual(self.resume()["retained_ids"], [])

    def test_no_unreviewed_decisions_or_unverifiable_text(self):
        item = self.evidence("spec", "Actual statement")
        self.save(dict(item, text="Unsupported interpretation"),
                  self.evidence("idea", "Proposed only", kind="decision"),
                  self.evidence("assumption", "Just a guess", origin="agent_inferred"),
                  self.evidence("expired", "Outdated statement", valid_until="2024-02-01T00:00:00Z",
                                recorded_at="2024-01-01T00:00:00Z"))
        self.assertEqual(self.resume()["retained_ids"], [])

    def test_changed_dependency_even_if_report_survives(self):
        module = self.repo / "feature.py"
        module.write_text("def run(): return 1\n", encoding="utf-8")
        item = self.evidence("report", "Observed one")
        item["anchors"].append({"anchor_kind": "symbol_ast", "rel_path": module.name, "selector": ["run"]})
        eid, = self.save(item)
        self.assertEqual(self.resume()["retained_ids"], [eid])
        module.write_text("def run(): return 2\n", encoding="utf-8")
        self.assertEqual(self.resume()["withheld"], {"anchor_changed": 1})

    def test_retraction_quarantine_and_lost_provenance(self):
        old, = self.save(self.evidence("request", "Original note."))
        self.assert_missing_episode_blocks_recovery("key-1")
        self.assertEqual(self.resume()["retained_ids"], [old])
        cancel = store.propose_entry(self.root, {
            "project": "project", "kind": "decision", "action": "retract", "retracts": old,
            "origin": "user_stated", "text": "Withdraw the previous note.",
        })
        store.transition_state(self.root, cancel["id"], "confirmed")
        self.assertEqual(self.resume()["retained_ids"], [])
        self.assertEqual(gc.run_gc(self.root, age_days=0)["candidates"], 0)
        self.assertEqual(gc.run_gc(self.root, age_days=0, run=True)["archived"], 0)
        with self.assertRaisesRegex(ES.EntryValidationError, "protecting a draft"):
            store.propose_entry(self.root, {"project": "project", "kind": "decision",
                                          "origin": "user_stated", "text": "Withdraw the previous note."})
        self.assertEqual(self.resume()["retained_ids"], [])
        store.transition_state(self.root, old, "rejected")
        self.assertEqual(gc.run_gc(self.root, age_days=0)["candidates"], 2)
        self.assertEqual(gc.run_gc(self.root, age_days=0, run=True)["archived"], 2)
        self.assertEqual(self.resume()["retained_ids"], [])
        _, other = self.save(self.evidence("a", "A different note."), self.evidence("b", "Rejected text."))
        store.transition_state(self.root, other, "rejected")
        self.assertEqual(self.resume()["retained_ids"], [])

    def test_budget_skips_whole_item_and_still_fills_a_shorter_one(self):
        _, short = self.save(self.evidence("long", ("Never truncate this. " * 20).strip()),
                             self.evidence("short", "OK."))
        data = self.resume(max_tokens=80, capacity=1)
        self.assertEqual(data["retained_ids"], [short])
        self.assertNotIn("Never truncate", data["text"])
        self.assertEqual(data["withheld"], {"budget": 1})
        self.assertLessEqual(folding.estimate_tokens(data["text"]), 80)

    def test_future_checkpoint_not_yet_ready(self):
        folding.fold_context(self.root, {
            "project": "project", "task_id": "repair", "fold_key": "future",
            "summary": "Scheduled.", "candidate_entries": [self.evidence("future", "Later.")],
        }, now="2099-01-01T00:00:00Z")
        self.assertEqual(self.resume()["retained_ids"], [])

    def test_incomplete_history_must_not_silently_drop_conflicts(self):
        self.save(self.evidence("old", "Use red.", name="color"))
        self.save(self.evidence("new", "Use blue.", name="color"))
        with patch.object(fold_plan, "MAX_INPUTS", 1):
            result = self.resume()
        self.assertEqual(result["retained_ids"], [])
        self.assertEqual(result["withheld"], {"history_limit": 1})

    def change(self, parent, status="replace", body="Use blue.", name="color", task="repair"):
        header = f"lydite-requirement/1 {status} {parent}"
        text = header + ("\n" + body if body else "")
        return self.save(self.evidence(f"change-{self.index}", text, name=name, supersedes=parent), task=task)[0]

    def test_explicit_chain_and_terminal_events(self):
        first, = self.save(self.evidence("old", "Use red.", name="color"))
        middle = self.change(first)
        last = self.change(middle, body="Use green.")
        result = self.resume()
        self.assertEqual(result["retained_ids"], [last])
        self.assertEqual(result["withheld"], {"superseded": 2})
        self.assertIn("Use green.", result["text"])
        for s in ("red.", "blue.", "lydite-requirement/", middle, first):
            self.assertNotIn(s, result["text"])
        other, = self.save(self.evidence("other", "Separate.", name="other"))
        self.change(last, "completed", "")
        result = self.resume()
        self.assertEqual(result["retained_ids"], [other])
        self.assertEqual(result["withheld"], {"superseded": 3, "completed": 1})
        self.change(other, "withdrawn", "", name="other")
        self.assertEqual(self.resume()["withheld"]["withdrawn"], 1)
        self.assertEqual(self.resume()["status"], "empty")
        self.assertEqual(store.get_entry(self.root, first)["state"], "draft")

    def test_drift_and_retirement_never_restore_predecessor(self):
        first, = self.save(self.evidence("old", "Deferred for now.", name="color"))
        change = self.change(first)
        self.assertEqual(self.resume()["retained_ids"], [change])
        (self.repo / "change-1").write_text("Different.", encoding="utf-8")
        self.assertEqual(self.resume()["retained_ids"], [])
        store.transition_state(self.root, change, "rejected")
        self.assertEqual(self.resume()["retained_ids"], [])
        gc.run_gc(self.root, age_days=0, run=True)
        self.assertEqual(self.resume()["withheld"], {"history_gap": 1})

    def test_branch_cross_task_and_bad_marker_are_not_replacements(self):
        first, = self.save(self.evidence("old", "Use red.", name="color"))
        self.change(first)
        self.change(first, body="Use yellow.")
        self.assertEqual(self.resume()["withheld"], {"conflict": 3})
        self.change(first, body="Use pink.", task="another")
        self.assertEqual(self.resume(task_id="another")["retained_ids"], [])
        self.save(self.evidence("forged", f"lydite-requirement/1 replace {first}\nUse purple.", name="other"))
        self.assertEqual(self.resume(task_id="repair")["retained_ids"], [])

    def test_link_or_marker_alone_cannot_authorize_a_change(self):
        old, = self.save(self.evidence("a", "Start.", name="name"))
        self.save(self.evidence("b", "Plain successor.", name="name", supersedes=old))
        self.assertEqual(self.resume()["retained_ids"], [])
        self.save(self.evidence("c", f"lydite-requirement/1 replace {old}\nAnother.", name="elsewhere"))
        self.assertEqual(self.resume()["retained_ids"], [])

    def test_distinct_artifacts_that_share_a_normalized_id_are_ambiguous(self):
        first, = self.save(self.evidence("old", "Use red.", name="color"))
        left = self.change(first, body="Set the key to State.")
        right = self.change(first, body="Set the key to STATE.")
        self.assertEqual(left, right)
        self.assertEqual(self.resume()["retained_ids"], [])

    def test_planner_cannot_silently_skip_terminal_event_and_carry_old_draft(self):
        first, = self.save(self.evidence("old", "Use red.", name="color"))
        event = self.evidence("done", f"lydite-requirement/1 completed {first}", name="color", supersedes=first)
        with self.assertRaisesRegex(ES.EntryValidationError, "directly with fold_context"):
            fold_plan.plan_fold(self.root, {"project": "project", "capacity": 4, "retained_ids": [first],
                                           "candidate_entries": [event]})

    def test_review_and_subsequent_retraction_do_not_reactivate_old_requirement(self):
        first, = self.save(self.evidence("before", "Defer the export.", name="color"))
        latest = self.change(first, body="Enable the export.")
        store.transition_state(self.root, latest, "confirmed")
        self.assertEqual(self.resume()["retained_ids"], [])
        live = store.search_entries(self.root, project="project", states=["confirmed"], use_vectors=False)
        self.assertEqual([entry["id"] for entry in live], [latest])
        cancel = store.propose_entry(self.root, {
            "project": "project", "kind": "decision", "action": "retract", "retracts": latest,
            "origin": "user_stated", "text": "Cancel the export.",
        })
        store.transition_state(self.root, cancel["id"], "confirmed")
        self.assertEqual(self.resume()["retained_ids"], [])
        gc.run_gc(self.root, age_days=0, run=True)
        self.assertEqual(self.resume()["retained_ids"], [])

    def test_no_reopening_a_completed_chain_or_falling_back_under_budget(self):
        first, = self.save(self.evidence("before", "Defer.", name="color"))
        current = self.change(first, body="Use the latest request. " * 10 + "End.")
        self.assertEqual(self.resume(max_tokens=80)["withheld"], {"superseded": 1, "budget": 1})
        done = self.change(current, "completed", "")
        self.change(done, body="Revive the requirement.")
        self.assertEqual(self.resume()["retained_ids"], [])
