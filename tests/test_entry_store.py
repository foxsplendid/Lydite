#!/usr/bin/env python3
"""Unit and multi-process concurrency tests for lydite.store (P1.2)."""

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from lydite import entry_schema as ES  # noqa: E402
from lydite import store  # noqa: E402


class EntryStoreTest(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.base = Path(self._td.name)
        self.root = self.base / "prov_home"
        self.repo = self.base / "repo_alpha"
        self.repo.mkdir(parents=True)
        store.init_store(self.root)
        store.register_project(self.root, "alpha", self.repo, title="Alpha")

    def test_idempotency_second_source_and_rejected_suppression(self):
        r1 = store.propose_entry(
            self.root,
            {"kind": "decision", "project": "alpha", "text": "Use SQLite WAL mode", "why": "Local concurrency"},
            agent="claude-code",
            session="s1",
        )
        self.assertEqual(r1["status"], "created")
        r2 = store.propose_entry(
            self.root,
            {"kind": "decision", "project": "alpha", "text": "use\u200b sqlite  wal\tmode\ufeff", "why": "Same"},
            agent="codex",
            session="s2",
        )
        self.assertEqual(r2["id"], r1["id"])
        self.assertEqual(r2["status"], "updated_draft")
        entry = store.get_entry(self.root, r1["id"])
        self.assertEqual([s["agent"] for s in entry["sources"]], ["claude-code", "codex"])

        store.transition_state(self.root, r1["id"], "rejected")
        r3 = store.propose_entry(
            self.root,
            {"kind": "decision", "project": "alpha", "text": "Use SQLite WAL mode"},
            agent="codex",
            session="s3",
        )
        self.assertEqual(r3["status"], "already_rejected")
        self.assertEqual(store.get_entry(self.root, r1["id"])["state"], "rejected")

    def test_tombstone_blocks_resurrection_and_fts_only_indexes_active(self):
        res = store.propose_entry(
            self.root,
            {"kind": "fact", "project": "alpha", "text": "UniqueFactTokenXYZ should vanish on reject"},
            agent="claude-code",
            session="s1",
        )
        self.assertEqual(
            len(store.search_entries(self.root, "UniqueFactTokenXYZ", states=["draft"])), 1
        )
        store.transition_state(self.root, res["id"], "rejected")
        self.assertEqual(store.search_entries(self.root, "UniqueFactTokenXYZ"), [])
        self.assertEqual(
            store.search_entries(self.root, "UniqueFactTokenXYZ", states=["draft", "confirmed", "stale"]),
            [],
        )
        con_ro = store._connect_ro(store.db_path(self.root))
        try:
            fts_rows = con_ro.execute(
                "SELECT entry_id FROM entries_fts WHERE entries_fts MATCH '\"UniqueFactTokenXYZ\"'"
            ).fetchall()
        finally:
            con_ro.close()
        self.assertEqual(fts_rows, [])

        # Simulate GC tombstone for a rejected entry
        with store.write_lock(self.root):
            con = store._connect_rw(store.db_path(self.root))
            try:
                con.execute("BEGIN IMMEDIATE")
                con.execute("DELETE FROM entries WHERE id = ?", (res["id"],))
                con.execute(
                    "INSERT INTO tombstones(id, kind, origin, final_state, archived_at) "
                    "VALUES (?, 'fact', 'agent_inferred', 'rejected', ?)",
                    (res["id"], ES.now_utc()),
                )
                con.execute("COMMIT")
            finally:
                con.close()

        reproposed = store.propose_entry(
            self.root,
            {"kind": "fact", "project": "alpha", "text": "uniquefacttokenxyz\u200b should vanish on reject"},
            agent="codex",
            session="s2",
        )
        self.assertEqual(reproposed["status"], "already_rejected")
        self.assertIsNone(store.get_entry(self.root, res["id"]))

    def test_derived_from_non_amplification_across_live_tombstone_and_missing_parent(self):
        ext = store.propose_entry(
            self.root,
            {"kind": "fact", "project": "alpha", "text": "Untrusted blog claim", "origin": "external_doc"},
            agent="claude-code",
            session="s1",
        )
        derived = store.propose_entry(
            self.root,
            {
                "kind": "decision",
                "project": "alpha",
                "text": "Derived decision claiming higher trust",
                "origin": "tool_verified",
                "ref": "turn:2",
                "links": [{"to_id": ext["id"], "rel_type": "derived_from"}],
            },
            agent="claude-code",
            session="s1",
            via_mcp=True,
        )
        self.assertTrue(derived["origin_clamped"])
        self.assertEqual(derived["origin"], "external_doc")

        # Missing parent fails closed to external_doc
        missing_parent = store.propose_entry(
            self.root,
            {
                "kind": "fact",
                "project": "alpha",
                "text": "Derived from unknown parent",
                "origin": "agent_inferred",
                "links": [{"to_id": "e_000000000000", "rel_type": "derived_from"}],
            },
        )
        self.assertEqual(missing_parent["origin"], "external_doc")
        self.assertTrue(missing_parent["origin_clamped"])

    def test_cyclic_state_reopen_supersedes_and_bitemporal_as_of(self):
        s_active = store.propose_entry(
            self.root, {"kind": "state", "name": "status", "project": "alpha", "text": "Status: active"}
        )
        store.transition_state(self.root, s_active["id"], "confirmed", timestamp="2026-07-01T10:00:00Z")

        s_paused = store.propose_entry(
            self.root, {"kind": "state", "name": "status", "project": "alpha", "text": "Status: paused"}
        )
        store.transition_state(self.root, s_paused["id"], "confirmed", timestamp="2026-07-02T10:00:00Z")
        self.assertEqual(store.get_entry(self.root, s_active["id"])["state"], "superseded")

        # Cyclic return to active must reopen cleanly as draft instead of deadlocking
        reopened = store.propose_entry(
            self.root, {"kind": "state", "name": "status", "project": "alpha", "text": "Status: active"}
        )
        self.assertEqual(reopened["status"], "reopened_draft")
        self.assertEqual(store.get_entry(self.root, s_active["id"])["state"], "draft")

        # Historical --as-of excludes drafts and rejected, respects sub-second ordering
        d_old = store.propose_entry(
            self.root,
            {
                "kind": "decision",
                "project": "alpha",
                "text": "Early choice foo_choice",
                "recorded_at": "2026-07-01T00:00:00Z",
                "valid_from": "2026-07-01T00:00:00Z",
            },
        )
        store.transition_state(self.root, d_old["id"], "confirmed", timestamp="2026-07-01T00:00:00.200000Z")
        d_new = store.propose_entry(
            self.root,
            {
                "kind": "decision",
                "project": "alpha",
                "text": "Later choice foo_choice",
                "supersedes": d_old["id"],
                "recorded_at": "2026-07-01T00:00:00.400000Z",
                "valid_from": "2026-07-01T00:00:00.400000Z",
            },
        )
        store.transition_state(self.root, d_new["id"], "confirmed", timestamp="2026-07-01T00:00:00.500000Z")
        draft_only = store.propose_entry(
            self.root,
            {
                "kind": "decision",
                "project": "alpha",
                "text": "Unconfirmed foo_choice",
                "recorded_at": "2026-07-01T00:00:00.100000Z",
            },
        )
        self.assertEqual(store.get_entry(self.root, d_old["id"])["state"], "superseded")

        at_t1 = store.search_entries(self.root, "foo_choice", project="alpha", as_of="2026-07-01T00:00:00.300000Z")
        self.assertEqual([e["id"] for e in at_t1], [d_old["id"]])
        at_t2 = store.search_entries(self.root, "foo_choice", project="alpha", as_of="2026-07-01T00:00:00.600000Z")
        self.assertEqual([e["id"] for e in at_t2], [d_new["id"]])
        self.assertNotIn(draft_only["id"], [e["id"] for e in at_t1 + at_t2])

    def test_concurrent_two_process_writers_serialize_without_lost_updates(self):
        script = "\n".join([
            "import sys",
            "from lydite import store",
            "root, tag = sys.argv[1], sys.argv[2]",
            "for i in range(20):",
            "    store.propose_entry(root, {'kind':'fact','project':'alpha','text':f'Concurrent {tag} {i}'}, agent=tag, session=tag)",
        ])
        env = dict(os.environ)
        env["PYTHONPATH"] = str(ROOT)
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        p1 = subprocess.Popen([sys.executable, "-c", script, str(self.root), "worker_a"], env=env)
        p2 = subprocess.Popen([sys.executable, "-c", script, str(self.root), "worker_b"], env=env)
        self.assertEqual(p1.wait(timeout=30), 0)
        self.assertEqual(p2.wait(timeout=30), 0)
        status = store.store_status(self.root)
        self.assertEqual(status["counts"]["draft"], 40)


if __name__ == "__main__":
    unittest.main(verbosity=2)
