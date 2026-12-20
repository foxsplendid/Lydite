"""An approval is local, explicit, task-bound and checked again on every read."""

from contextlib import closing
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from eval.history_transfer import call
from lydite import fold_plan, folding, gc, mcp_server, review, store


class TaskApprovalTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name) / "db"
        self.work = self.root.parent / "work"
        self.work.mkdir()
        store.init_store(self.root)
        store.register_project(self.root, "demo", self.work)
        self.count = 0

    def save(self, text, task="release", name="rule", kind="fact", evidence=None, **kwargs):
        self.count += 1
        key = f"step-{self.count}"
        (self.work / key).write_text((text if evidence is None else evidence) + "\n", encoding="utf-8")
        item = {"kind": kind, "origin": "tool_verified", "text": text,
                "anchors": [{"anchor_kind": "file_blob", "rel_path": key}], **kwargs}
        if name:
            item["name"] = name
        result = folding.fold_context(self.root, {
            "project": "demo", "task_id": task, "fold_key": key, "session": key,
            "summary": "Unreviewed checkpoint.", "candidate_entries": [item],
        })
        return result["proposed_entries"][0]["id"]

    def approve(self, *ids, task="release", **kwargs):
        return review.apply_review_actions(self.root, project="demo", confirm=ids, for_task=task, **kwargs)

    def read(self, **kwargs):
        with patch.object(store, "_connect_rw", side_effect=AssertionError("unexpected write")):
            return fold_plan.resume_task(self.root, project="demo", view="approved", **kwargs)

    def cli(self, *args):
        return subprocess.run([sys.executable, "-BS", "-m", "lydite", *args, "--root", str(self.root), "--json"],
                              cwd=Path(__file__).resolve().parents[1], text=True, capture_output=True)

    def test_explicit_only_and_new_process_parity(self):
        eid = self.save("Return a stable ordering.")
        self.assertEqual(self.read()["status"], "needs_review")
        self.assertNotIn("stable ordering", self.read()["text"])
        result = self.cli("review", "--project", "demo", "--confirm", eid, "--for-task", "release")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["approved"], [eid])
        data = self.read()
        self.assertEqual(data["retained_ids"], [eid])
        self.assertEqual(data["status"], "ready")
        self.assertIn("stable ordering", data["text"])
        self.assertNotIn("Unreviewed checkpoint", data["text"])
        self.assertEqual(fold_plan.resume_task(self.root, project="demo")["retained_ids"], [])
        cli = self.cli("fold", "resume", "--project", "demo", "--view", "approved")
        self.assertEqual(json.loads(cli.stdout), data)
        mcp = call(self.root, "resume_task", {"project": "demo", "view": "approved"})
        self.assertEqual(mcp["structuredContent"], data)
        self.assertEqual(mcp["content"][0]["text"], data["text"])
        schema = next(t["outputSchema"] for t in mcp_server.TOOLS if t["name"] == "resume_task")
        self.assertLessEqual(data.keys(), schema["properties"].keys())
        self.assertEqual(data["remaining_proposal_checkpoints"], fold_plan.MAX_INPUTS - 1)
        for options in ({"view": "review"}, {"view": "all"}, {"view": None}, {"approve": [eid]}):
            with self.assertRaises(ValueError):
                call(self.root, "resume_task", {"project": "demo", **options})

    def test_confirmation_and_verifier_labels_do_not_grant_approval(self):
        a = self.save("One.")
        b = self.save("Two.", name="two")
        review.apply_review_actions(self.root, confirm=[a])
        store.transition_state(self.root, b, "confirmed", reviewer="verifier")
        self.assertEqual(self.read()["withheld"], {"not_approved": 2})
        res = self.approve(a)
        self.assertEqual(res["confirmed"], [])
        self.assertEqual(self.read()["retained_ids"], [a])
        self.assertNotIn("Two.", self.read()["text"])

    def test_no_inference_or_unsupported_text_and_no_mixed_batch(self):
        a = self.save("Real.")
        b = self.save("Made up.", name="other", evidence="Actual text.")
        c = self.save("Guess.", name="third", origin="agent_inferred")
        for ids in ((a, b), (a, c), (a, a[:10])):
            with self.assertRaises(review.ReviewSafetyError):
                self.approve(*ids)
        for options in ({"confirm_all": True}, {"reject": [b]}, {"revalidate": [b]}):
            with self.assertRaises(review.ReviewSafetyError):
                self.approve(a, **options)
        self.assertNotEqual(self.cli("review", "--for-task", "release", "--project", "demo").returncode, 0)
        self.assertEqual(store.get_entry(self.root, a)["state"], "draft")
        with closing(store._connect_ro(store.db_path(self.root))) as con:
            self.assertFalse(store._has_table_ro(con, "task_approvals"))
        self.assertEqual(self.approve(a, a)["approved"], [a])

    def test_receipt_failure_rolls_back_confirmation(self):
        a = self.save("Keep validation.")
        with patch.object(review, "_record_task_approvals", side_effect=RuntimeError("failed receipt")):
            with self.assertRaisesRegex(RuntimeError, "failed receipt"):
                self.approve(a)
        self.assertEqual(store.get_entry(self.root, a)["state"], "draft")
        self.assertFalse(self.read()["retained_ids"])

    def test_user_decision_and_bounded_output(self):
        a = self.save("Keep the public name.", name="", kind="decision", origin="user_stated")
        self.assertFalse(fold_plan.resume_task(self.root, project="demo")["retained_ids"])
        self.approve(a)
        self.assertEqual(self.read()["retained_ids"], [a])
        self.assertIn('"kind": "decision"', self.read()["text"])
        self.assertFalse(self.read(capacity=0)["retained_ids"])
        result = self.read(max_tokens=64)
        self.assertLessEqual(result["token_estimate"], 64)
        self.assertEqual(result["withheld"], {"budget": 1})

    def test_approval_is_task_scoped_and_honors_closure(self):
        a = self.save("Keep order.")
        b = self.save("Separate.", task="second", name="other")
        with self.assertRaises(review.ReviewSafetyError):
            self.approve(b)
        self.approve(a)
        self.assertEqual(self.read()["status"], "ambiguous")
        self.assertFalse(self.read(task_id="second")["retained_ids"])
        self.assertEqual(self.read(task_id="release")["retained_ids"], [a])
        folding.resolve_task_folds(self.root, project="demo", task_id="release")
        self.assertEqual(self.read(task_id="release")["status"], "closed")
        with self.assertRaises(review.ReviewSafetyError):
            self.approve(a)

    def test_pending_replacement_blocks_old_even_before_review(self):
        first = self.save("Original.")
        self.approve(first)
        second = self.save(f"lydite-requirement/1 replace {first}\nNew.", supersedes=first)
        self.assertEqual(self.read()["status"], "needs_review")
        self.assertNotIn("Original.", self.read()["text"])
        with self.assertRaises(review.ReviewSafetyError):
            self.approve(first)
        self.approve(second)
        self.assertEqual(self.read()["retained_ids"], [second])
        self.assertNotIn(first, self.read()["text"])
        self.assertNotIn("Original.", self.read()["text"])
        self.save(f"lydite-requirement/1 withdrawn {second}", supersedes=second)
        self.assertEqual(self.read()["withheld"], {"superseded": 2, "withdrawn": 1})
        self.assertEqual(self.read()["retained_ids"], [])

    def test_drift_quarantine_and_future_approval_do_not_leak(self):
        a = self.save("Current.")
        self.approve(a)
        self.assertEqual(self.read()["retained_ids"], [a])
        with closing(store._connect_rw(store.db_path(self.root))) as con:
            con.execute("INSERT INTO session_quarantine VALUES ('cli', 'step-1')")
            con.commit()
            self.assertFalse(self.read()["retained_ids"])
        b = self.save("Another.", name="different")
        self.approve(b)
        (self.work / "step-2").write_text("Changed.", encoding="utf-8")
        self.assertFalse(self.read()["retained_ids"])
        self.assertNotIn("Another.", self.read()["text"])
        c = self.save("Scheduled.", name="later")
        self.approve(c)
        with closing(store._connect_rw(store.db_path(self.root))) as con:
            con.execute("UPDATE task_approvals SET approved_at=? WHERE entry_id=?", ("2099-01-01T00:00:00.000000Z", c))
            con.commit()
        self.assertFalse(self.read()["retained_ids"])

    def test_formal_retraction_and_archive_preserve_abstention(self):
        a = self.save("Temporary.")
        self.approve(a)
        cancel = store.propose_entry(self.root, {
            "project": "demo", "kind": "decision", "action": "retract", "retracts": a,
            "origin": "user_stated", "text": "Withdraw the temporary setting.",
        })
        self.assertFalse(self.read()["retained_ids"])
        review.apply_review_actions(self.root, confirm=[cancel["id"]])
        self.assertFalse(self.read()["retained_ids"])
        gc.run_gc(self.root, age_days=0, run=True)
        self.assertFalse(self.read()["retained_ids"])
        with closing(store._connect_ro(store.db_path(self.root))) as con:
            self.assertEqual(con.execute("SELECT count(*) FROM task_approvals").fetchone()[0], 0)

    def test_export_cannot_transfer_task_authority(self):
        a = self.save("Local rule.")
        self.approve(a)
        export = self.root.parent / "transfer.jsonl"
        store.export_store(self.root, export)
        self.assertNotIn("task_approvals", export.read_text(encoding="utf-8"))
        self.root = self.root.parent / "target"
        store.import_store(self.root, export, run=True)
        self.assertEqual(store.get_entry(self.root, a)["state"], "confirmed")
        self.assertEqual(self.read()["retained_ids"], [])
        self.approve(a)
        self.assertEqual(self.read()["retained_ids"], [a])

    def test_missing_or_wrong_withdrawal_edge_blocks_the_named_target(self):
        for i in (0, 1):
            task = f"task-{i}"
            params = {"task": task, "kind": "decision", "name": "", "origin": "user_stated"}
            current = self.save(f"Use color {i}.", **params)
            self.approve(current, task=task)
            extra = {}
            if i:
                extra["supersedes"] = self.save("Unrelated.", **params)
            self.save(f"lydite-requirement/1 withdrawn {current}", **params, **extra)
            self.assertEqual(self.read(task_id=task)["retained_ids"], [])
            with self.assertRaises(review.ReviewSafetyError):
                self.approve(current, task=task)

    def test_drift_or_quarantine_cannot_hide_a_broken_withdrawal(self):
        params = {"kind": "decision", "name": "", "origin": "user_stated"}
        current = self.save("Use amber.", **params)
        other = self.save("Preserve comments.", **params)
        self.approve(current, other)
        self.save(f"lydite-requirement/1 withdrawn {current}", **params)
        (self.work / "step-3").write_text("Drifted.\n", encoding="utf-8")
        self.assertEqual(self.read()["retained_ids"], [other])
        with closing(store._connect_rw(store.db_path(self.root))) as con:
            con.execute("INSERT INTO session_quarantine VALUES ('cli', 'step-3')")
            con.commit()
        self.assertEqual(self.read()["retained_ids"], [other])
        with self.assertRaises(review.ReviewSafetyError):
            self.approve(current)

    def test_approval_cannot_predate_its_evidence_or_outlive_its_validity(self):
        current = self.save("Release window.", valid_from="2000-01-01T00:00:00Z",
                            valid_until="2090-01-01T00:00:00Z")
        self.approve(current)
        self.assertEqual(self.read()["retained_ids"], [current])
        with patch.object(review.ES, "now_utc", return_value="2091-01-01T00:00:00.000000Z"):
            self.assertEqual(self.read()["status"], "needs_review")
            with self.assertRaises(review.ReviewSafetyError):
                self.approve(current)
        with closing(store._connect_rw(store.db_path(self.root))) as con:
            prior = "2001-01-01T00:00:00.000000Z"
            con.execute("UPDATE entries SET reviewed_at=? WHERE id=?", (prior, current))
            con.execute("UPDATE task_approvals SET reviewed_at=?, approved_at=? WHERE entry_id=?",
                        (prior, prior, current))
            con.commit()
        self.assertFalse(self.read()["retained_ids"])

    def test_explicit_decision_supersession_does_not_merge_independent_decisions(self):
        params = {"kind": "decision", "name": "", "origin": "user_stated"}
        first = self.save("Use JSON.", **params)
        other = self.save("Preserve comments.", **params)
        self.approve(first, other)
        second = self.save(f"lydite-requirement/1 replace {first}\nUse TOML.", supersedes=first, **params)
        self.assertEqual(self.read()["retained_ids"], [other])
        self.approve(second)
        self.assertCountEqual(self.read()["retained_ids"], [second, other])
        self.save(f"lydite-requirement/1 completed {second}", supersedes=second, **params)
        self.assertEqual(self.read()["retained_ids"], [other])

    def test_task_review_respects_kind_and_rejects_short_unbound_ids(self):
        a = self.save("Exact target.")
        with self.assertRaises(review.ReviewSafetyError):
            self.approve(a[:10])
        with self.assertRaises(review.ReviewSafetyError):
            self.approve(a, kind="decision")
        self.assertEqual(store.get_entry(self.root, a)["state"], "draft")
        queue = review.list_review_queue(self.root, project="demo")
        self.assertEqual(self.approve("#1", snapshot=queue["snapshot"])["approved"], [a])

    def test_live_approval_keeps_ancestry_until_the_task_closes(self):
        a = self.save("First.")
        self.approve(a)
        b = self.save(f"lydite-requirement/1 replace {a}\nSecond.", supersedes=a)
        self.approve(b)
        c = self.save(f"lydite-requirement/1 replace {b}\nThird.", supersedes=b)
        other = self.save("Independent.", name="other")
        self.approve(c, other)
        self.assertEqual(gc.run_gc(self.root, age_days=0)["candidates"], 0)
        self.assertEqual(gc.run_gc(self.root, age_days=0, run=True)["archived"], 0)
        self.assertCountEqual(self.read()["retained_ids"], [c, other])
        with self.assertRaisesRegex(ValueError, "active task"):
            store.propose_entry(self.root, {"project": "demo", "kind": "fact", "name": "rule",
                                            "text": "First.", "origin": "user_stated"})
        folding.resolve_task_folds(self.root, project="demo", task_id="release")
        self.assertEqual(gc.run_gc(self.root, age_days=0, run=True)["archived"], 2)

    def test_long_task_exposes_capacity_before_an_incomplete_history(self):
        previous = None
        for i in range(fold_plan.MAX_INPUTS):
            clause = f"Keep version {i}."
            current = (self.save(f"lydite-requirement/1 replace {previous}\n{clause}", supersedes=previous)
                       if previous else self.save(clause))
            self.approve(current)
            previous = current
        folding.fold_context(self.root, {
            "project": "demo", "task_id": "release", "fold_key": "empty", "summary": "No change.",
        })
        view = self.read()
        self.assertEqual(view["retained_ids"], [current])
        self.assertEqual(view["remaining_proposal_checkpoints"], 0)
        self.assertEqual(view["withheld"], {"superseded": fold_plan.MAX_INPUTS - 1})
        self.assertNotIn("remaining_proposal_checkpoints", fold_plan.resume_task(self.root, project="demo"))
        self.assertEqual(gc.run_gc(self.root, age_days=0)["candidates"], 0)
        extra = self.save("One more.", name="other")
        self.assertEqual(self.read()["status"], "needs_review")
        self.assertEqual(self.read()["withheld"], {"history_limit": 1})
        with self.assertRaisesRegex(review.ReviewSafetyError, "history limit"):
            self.approve(extra)
        self.assertEqual(store.get_entry(self.root, extra)["state"], "draft")
