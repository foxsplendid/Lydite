"""An approval is local, explicit, task-bound and checked again on every read."""

from contextlib import closing
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from eval.history_transfer import call
from lydite import fold_plan, folding, gc, invalidation, mcp_server, review, store, transcripts
from lydite import entry_schema as ES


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

    def test_live_project_reads_do_not_restore_task_predecessors(self):
        def visible(word, expected):
            brief = call(self.root, "get_briefing", {"project": "demo"})["structuredContent"]
            search = call(self.root, "search", {"project": "demo", "query": word})["structuredContent"]
            self.assertEqual(word in brief["text"], expected)
            self.assertEqual(word in str(search["entries"]), expected)
            self.assertEqual(bool(store.search_entries(self.root, word)), expected)

        other = self.save("Keep saffron.", name="other", task="independent")
        self.approve(other, task="independent")
        for kind, name, action in (("fact", "rule", "withdrawn"), ("decision", "", "completed")):
            with self.subTest(kind=kind):
                args = {"kind": kind, "name": name, "origin": "user_stated", "task": kind}
                before, after = f"amberstone{kind}", f"willow{kind}"
                old = self.save(f"Use {before}.", **args)
                self.approve(old, task=kind)
                visible(before, True)
                new = self.save(f"lydite-requirement/1 replace {old}\nUse {after}.", supersedes=old, **args)
                self.assertEqual(self.read(task_id=kind)["status"], "needs_review")
                visible(before, False)
                visible(after, False)
                self.approve(new, task=kind)
                visible(before, False)
                visible(after, True)
                self.save(f"lydite-requirement/1 {action} {new}", supersedes=new, **args)
                self.assertEqual(self.read(task_id=kind)["status"], "empty")
                visible(after, False)
                visible("saffron", True)
                self.assertEqual(self.read(task_id="independent")["retained_ids"], [other])
                self.assertEqual(store.get_entry(self.root, new)["state"], "confirmed")
                self.assertFalse(invalidation.scan_and_mark_stale(self.root, run=True)["newly_stale"])
                folding.resolve_task_folds(self.root, project="demo", task_id=kind)
                visible(after, True)

    def test_hook_and_cli_follow_open_task_without_retracting_project_history(self):
        a = self.save("Use amberstone.")
        self.approve(a)
        self.save(f"lydite-requirement/1 withdrawn {a}", supersedes=a)
        hook = subprocess.run([sys.executable, "-BS", "-m", "lydite.briefing", "--root", str(self.root)],
                              cwd=Path(__file__).resolve().parents[1], text=True, capture_output=True,
                              input=json.dumps({"cwd": str(self.work)}), check=True)
        self.assertNotIn("amberstone", hook.stdout)
        self.assertIn("resume_task", hook.stdout)
        self.assertIn("approved", hook.stdout)
        self.assertEqual(json.loads(self.cli("brief", "--project", "demo").stdout)["text"], hook.stdout)
        self.assertEqual(json.loads(self.cli("search", "amberstone", "--project", "demo").stdout)["count"], 0)
        self.assertEqual(store.search_entries(self.root, "amberstone", as_of=ES.now_utc())[0]["id"], a)
        with patch.object(transcripts, "search_transcripts_ro", return_value=[
            {"session_id": "step-1", "snippet": "Use amberstone."},
        ]) as lookup:
            search = call(self.root, "search", {"query": "What is the amberstone rule?",
                          "project": "demo", "include_transcripts": "auto"})["structuredContent"]
        lookup.assert_called_once()
        self.assertNotIn("amberstone", str(search))
        self.assertNotIn("reconsolidation_cues", search)

    def test_open_task_conflicts_are_local_and_do_not_hide_other_project_records(self):
        a = self.save("Use amberstone.")
        self.approve(a)
        self.save("Different task.", task="other")
        self.save(f"lydite-requirement/1 withdrawn {a}", task="other", name="mismatch")
        self.assertEqual(store.search_entries(self.root, "amberstone")[0]["id"], a)
        self.save("Conflicting value.")
        self.assertFalse(store.search_entries(self.root, "amberstone"))
        folding.resolve_task_folds(self.root, project="demo", task_id="release")
        self.assertEqual(store.search_entries(self.root, "amberstone")[0]["id"], a)

    def test_misfiled_decision_change_and_archive_both_prevent_fallback(self):
        args = {"kind": "decision", "name": "", "origin": "user_stated"}
        a = self.save("Use amberstone.", **args)
        self.approve(a)
        child = self.save(f"lydite-requirement/1 withdrawn {a}", ref="review://change", **args)
        for archived in (False, True):
            if archived:
                store.transition_state(self.root, child, "rejected")
                gc.run_gc(self.root, age_days=0, run=True)
            self.assertFalse(self.read()["retained_ids"])
            self.assertFalse(store.search_entries(self.root, "amberstone"))

    def test_withdrawal_in_the_wrong_kind_still_blocks_its_target(self):
        a = self.save("Use amberstone.", kind="decision", name="", origin="user_stated")
        self.approve(a)
        self.save(f"lydite-requirement/1 withdrawn {a}", kind="todo", name="", origin="user_stated")
        self.assertEqual(self.read()["status"], "needs_review")
        self.assertFalse(store.search_entries(self.root, "amberstone"))
        self.assertNotIn("amberstone", call(self.root, "get_briefing", {"project": "demo"})["structuredContent"]["text"])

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

    def test_false_empty_checkpoint_cannot_hide_a_conflict_or_allow_reapproval(self):
        old = self.save("Use amberstone.")
        self.approve(old)
        self.save("Use willow.")
        self.assertEqual(self.read()["status"], "needs_review")
        with closing(store._connect_rw(store.db_path(self.root))) as con:
            con.execute("UPDATE fold_checkpoints SET proposed_entry_ids_json='[]' WHERE fold_key='step-2'")
        for compact in (False, True):
            for options in ({}, {"topic": "fact:rule"}):
                result = self.read(compact=compact, **options)
                self.assertEqual(result["withheld"], {"checkpoint_unavailable": 1})
                self.assertEqual(result["status"], "needs_review")
                self.assertNotIn("amberstone", result["text"])
            with self.assertRaises(review.ReviewSafetyError):
                self.approve(old, compact=compact)
        draft = fold_plan.resume_task(self.root, project="demo")
        self.assertEqual(draft["withheld"], {"checkpoint_unavailable": 1})
        self.assertFalse(store.search_entries(self.root, "amberstone"))
        self.assertNotIn("amberstone", call(self.root, "get_briefing", {"project": "demo"})["structuredContent"]["text"])

    def test_equal_count_substitution_cannot_omit_the_original_claim(self):
        a = self.save("Use amberstone.")
        spare = self.save("Keep an unrelated note.", name="other")
        self.approve(a)
        self.save("Use willow.")
        with closing(store._connect_rw(store.db_path(self.root))) as con:
            con.execute("UPDATE fold_checkpoints SET proposed_entry_ids_json=? WHERE fold_key='step-3'",
                        (json.dumps([spare]),))
        self.assertEqual(self.read(compact=True, topic="fact:rule")["status"], "needs_review")
        self.assertFalse(store.search_entries(self.root, "amberstone"))
        with self.assertRaises(review.ReviewSafetyError):
            self.approve(a)

    def test_missing_or_malformed_original_id_list_cannot_restore_a_confirmed_entry(self):
        a = self.save("Use amberstone.")
        self.approve(a)
        other = self.save("Keep saffron.", name="other", task="independent")
        self.approve(other, task="independent")
        with closing(store._connect_rw(store.db_path(self.root))) as con:
            for raw in ("[]", "null", "[[]]", "{"):
                con.execute("UPDATE fold_checkpoints SET proposed_entry_ids_json=? WHERE fold_key='step-1'", (raw,))
                self.assertEqual(self.read(task_id="release")["status"], "needs_review")
                self.assertFalse(store.search_entries(self.root, "amberstone"))
                text = call(self.root, "get_briefing", {"project": "demo"})["structuredContent"]["text"]
                self.assertNotIn("amberstone", text)
                self.assertIn("saffron", text)

    def test_import_rejects_mismatched_proposal_counts_before_writing(self):
        old = self.save("Use amberstone.")
        self.approve(old)
        child = self.save(f"lydite-requirement/1 withdrawn {old}")
        records = [json.loads(line) for line in store.export_store(self.root)["content"].splitlines()]
        second = next(r for r in records if r.get("fold_key") == "step-2" and r["type"] == "fold_checkpoint")
        target = self.root.parent / "target"
        for ids in ([], [old], [old, child]):
            second["proposed_entry_ids_json"] = json.dumps(ids, separators=(",", ":"))
            path = self.root.parent / f"mismatch-{len(ids)}.jsonl"
            path.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")
            for run in (False, True):
                with self.assertRaisesRegex(ES.EntryValidationError, "fold_checkpoint.*snapshot"):
                    store.import_store(target, path, run=run)
                self.assertFalse(target.exists())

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
        result = self.cli("review", "--project", "demo", "--confirm", extra, "--for-task", "release", "--compact")
        self.assertEqual(result.returncode, 0, result.stderr)
        full = self.read(compact=True)
        self.assertCountEqual(full["retained_ids"], [current, extra])
        self.assertNotIn("remaining_proposal_checkpoints", full)
        self.assertEqual(full["remaining_references"], fold_plan.MAX_COMPACT_REFERENCES - self.count)
        self.assertEqual(full["compacted_versions"], fold_plan.MAX_INPUTS - 1)
        self.assertEqual(self.read()["status"], "needs_review")
        self.assertEqual(self.read(topic="fact:other")["status"], "needs_review")
        options = {"topic": "fact:rule", "compact": True}
        view = self.read(**options)
        self.assertEqual(view["retained_ids"], [current])
        self.assertEqual(view["compacted_versions"], fold_plan.MAX_INPUTS - 1)
        self.assertNotIn("Keep version 0.", view["text"])
        self.assertNotIn(extra, view["text"])
        cli = self.cli("fold", "resume", "--project", "demo", "--view", "approved",
                       "--compact", "--topic", "fact:rule")
        self.assertEqual(json.loads(cli.stdout), view)
        mcp = call(self.root, "resume_task", {"project": "demo", "view": "approved", **options})
        self.assertEqual(mcp["structuredContent"], view)
        schema = next(t["outputSchema"] for t in mcp_server.TOOLS if t["name"] == "resume_task")
        self.assertLessEqual(view.keys(), schema["properties"].keys())
        self.assertEqual(gc.run_gc(self.root, age_days=0)["candidates"], 0)
        (self.work / "step-1").write_bytes(b"drift\n")
        self.assertEqual(self.read(**options)["status"], "needs_review")
        self.assertEqual(self.read(compact=True)["retained_ids"], [extra])
        with self.assertRaises(review.ReviewSafetyError):
            self.approve(current, compact=True)

    def test_topic_is_explicit_and_requires_no_unrelated_file_reads(self):
        a = self.save("Ship stable.", name="plan")
        b = self.save("Release candidate.", name="plan", kind="state")
        self.approve(a, b)
        for i in range(4):
            self.approve(self.save(f"Record {i}.", name=f"other-{i}"))
        self.assertNotIn(a, self.read()["retained_ids"])
        with patch.object(invalidation, "verify_anchor_detailed", wraps=invalidation.verify_anchor_detailed) as check:
            data = self.read(topic="fact:plan")
            self.assertEqual([c.args[0]["rel_path"] for c in check.call_args_list], ["step-1"])
            self.assertEqual(self.read(topic="fact:missing")["status"], "empty")
            self.assertEqual(check.call_count, 1)
        self.assertEqual(data["retained_ids"], [a])
        self.assertEqual(data["topic"], "fact:plan")
        self.assertNotIn("Release candidate", data["text"])
        self.assertEqual(self.read(topic="state:plan")["retained_ids"], [b])
        self.assertEqual(self.read(topic="fact:plan", capacity=0)["withheld"], {"capacity": 1})
        self.save(f"lydite-requirement/1 replace {a}\nUnreviewed.", name="plan", supersedes=a)
        for compact in (False, True):
            self.assertEqual(self.read(topic="fact:plan", compact=compact)["status"], "needs_review")

    def test_topic_still_detects_unavailable_or_misfiled_history(self):
        a = self.save("Hold dry run.")
        b = self.save("Continue.", name="other")
        self.approve(a, b)
        self.save(f"lydite-requirement/1 withdrawn {a}", name="incorrect")
        (self.work / "step-3").write_bytes(b"changed")
        for compact in (True, False):
            self.assertEqual(self.read(compact=compact, topic="fact:rule")["status"], "needs_review")
            self.assertEqual(self.read(compact=compact, topic="fact:other")["retained_ids"], [b])
        with closing(store._connect_rw(store.db_path(self.root))) as con:
            con.execute("UPDATE fold_checkpoints SET summary='Mismatch' WHERE fold_key='step-1'")
            con.commit()
        self.assertEqual(self.read(compact=True, topic="fact:other")["withheld"], {"checkpoint_unavailable": 1})

    def test_compact_budget_counts_references_before_filtering(self):
        a = self.save("First.")
        self.approve(a)
        items = []
        for name in ("second", "third"):
            (self.work / name).write_bytes(name.encode())
            items.append({"kind": "fact", "name": name, "text": name, "origin": "tool_verified",
                          "anchors": [{"anchor_kind": "file_blob", "rel_path": name}]})
        folding.fold_context(self.root, {"project": "demo", "task_id": "release", "fold_key": "batch",
                                        "summary": "Multiple.", "candidate_entries": items})
        with patch.object(fold_plan, "MAX_COMPACT_REFERENCES", 3):
            self.assertEqual(self.read(compact=True)["remaining_references"], 0)
        with patch.object(fold_plan, "MAX_COMPACT_REFERENCES", 2):
            data = self.read(topic="fact:rule", compact=True)
            self.assertEqual(data["status"], "needs_review")
            self.assertEqual(data["withheld"], {"history_limit": 1})
            self.assertEqual(data["remaining_references"], 0)
            with self.assertRaisesRegex(review.ReviewSafetyError, "history limit"):
                self.approve(a, compact=True)

    def test_compact_and_topic_are_opt_in_read_modes(self):
        for bad in ("", "fact:", "state", "fact:*", "decision:run", "state:Q", "fact:a\n", [], 42):
            with self.assertRaises(ValueError):
                self.read(topic=bad)
        for args in ({"view": "approved", "topic": None}, {"view": "approved", "compact": 1},
                     {"compact": True}, {"topic": "fact:plan"}, {"view": "approved", "compact": "false"}):
            with self.assertRaises(ValueError):
                call(self.root, "resume_task", {"project": "demo", **args})
        a = self.save("Explicit.")
        with self.assertRaises(review.ReviewSafetyError):
            review.apply_review_actions(self.root, confirm=[a], compact=True)
        self.assertNotEqual(self.cli("review", "--project", "demo", "--compact", "--confirm", a).returncode, 0)
        self.assertEqual(store.get_entry(self.root, a)["state"], "draft")

    def test_reads_share_one_episode_snapshot_and_handle_unavailable_storage(self):
        ids = [self.save(f"Value {i}.", name=f"x-{i}") for i in range(5)]
        self.approve(*ids)
        db = transcripts.transcripts_db_path(self.root)
        connect = store._connect_ro
        with patch.object(store, "_connect_ro", wraps=connect) as opened:
            self.assertEqual(self.read(topic="fact:x-2", compact=True)["retained_ids"], [ids[2]])
        self.assertEqual(sum(c.args[0] == db for c in opened.call_args_list), 1)

        def unavailable(path):
            if path == db:
                raise sqlite3.OperationalError("unavailable")
            return connect(path)

        with patch.object(store, "_connect_ro", side_effect=unavailable):
            self.assertEqual(self.read(compact=True)["withheld"], {"checkpoint_unavailable": 1})
            with self.assertRaises(review.ReviewSafetyError):
                self.approve(ids[0], compact=True)

    def test_compact_is_equivalent_on_small_unnamed_decision_chains(self):
        def both():
            default = self.read()
            compact = self.read(compact=True)
            for key in ("status", "retained_ids", "text", "withheld"):
                self.assertEqual(compact[key], default[key])
            return compact

        params = {"kind": "decision", "name": "", "origin": "user_stated"}
        first = self.save("Emit JSON.", **params)
        other = self.save("Preserve signs.", **params)
        self.approve(first, other)
        second = self.save(f"lydite-requirement/1 replace {first}\nEmit CSV.", supersedes=first, **params)
        self.assertEqual(both()["retained_ids"], [other])
        self.approve(second, compact=True)
        self.assertCountEqual(both()["retained_ids"], [second, other])
        self.save(f"lydite-requirement/1 completed {second}", supersedes=second, **params)
        self.assertEqual(both()["retained_ids"], [other])
        self.assertEqual(both()["compacted_versions"], 2)
        self.assertEqual(self.read(compact=True, topic="fact:other")["status"], "empty")
        folding.resolve_task_folds(self.root, project="demo", task_id="release")
        self.assertEqual(self.read(compact=True, task_id="release")["status"], "closed")
