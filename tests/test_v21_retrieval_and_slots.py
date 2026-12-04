#!/usr/bin/env python3
"""Unit & security tests for Lydite.1 retrieval, optional vectors, and named slots (P6.1-P6.3)."""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from lydite import entry_schema as ES  # noqa: E402
from lydite import gc, invalidation, maintain, mcp_server, review, store, vector_plugin  # noqa: E402


def _concept_embed(texts: list[str]) -> list[list[float]]:
    """Deterministic 4-D toy embedder grouping synonyms/cross-lingual phrases cleanly."""
    out: list[list[float]] = []
    for raw in texts:
        t = raw.casefold()
        vec = [0.05, 0.05, 0.05, 0.05]
        if any(k in t for k in ("alembic", "migration", "postgres", "alter table", "deadlock", "rollback")):
            vec[0] += 1.0
        if any(k in t for k in ("lockfile", "orphaned", "crash", "互斥文件", "异常崩溃", "残留")):
            vec[1] += 1.0
        if any(k in t for k in ("latte", "espresso", "food spending", "coffee budget", "expense")):
            vec[2] += 1.0
        if any(k in t for k in ("dentist", "appointment", "calendar", "schedule")):
            vec[3] += 1.0
        out.append(vec)
    return out


class V21RetrievalAndSlotsTest(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.base = Path(self._td.name)
        self.root = self.base / "prov_home"
        self.repo = self.base / "repo_alpha"
        self.repo.mkdir(parents=True)
        (self.repo / "src").mkdir()
        (self.repo / "src" / "cfg.py").write_text("PORT = 8080\n", encoding="utf-8")
        store.init_store(self.root)
        store.register_project(self.root, "alpha", self.repo, title="Alpha")

    def _add_confirmed(self, entry: dict) -> str:
        res = store.propose_entry(
            self.root,
            {"project": "alpha", **entry},
            agent="cli",
            session="s-test",
        )
        store.transition_state(self.root, res["id"], "confirmed", reviewer="owner")
        return res["id"]

    # --- P6.1 Tests ---

    def test_p61_partial_bm25_or_idf_ranking_and_name_index(self) -> None:
        # Rare target answer only shares "Japan", not "capital"
        japan_id = self._add_confirmed(
            {
                "kind": "fact",
                "name": "primary_destination",
                "text": "Visited Tokyo in Japan last spring",
                "why": "Travel record",
            }
        )
        # 12 noisy docs sharing high-frequency word "capital" + boilerplate "official"
        for i in range(12):
            self._add_confirmed(
                {
                    "kind": "fact",
                    "text": f"Boilerplate official policy doc {i:02d} regarding capital allocation",
                }
            )

        # Natural question with short stopwords ("What", "is", "the", "of") + trailing '?' + partial overlap
        hits = store.search_entries(
            self.root,
            "What is the capital of Japan?",
            project="alpha",
            limit=5,
        )
        self.assertTrue(hits)
        self.assertEqual(hits[0]["id"], japan_id)

        # Strict AND exact match must always outrank Stage 2 OR fallback hits
        exact_id = self._add_confirmed(
            {
                "kind": "fact",
                "text": "The capital of Japan is Tokyo",
            }
        )
        exact_hits = store.search_entries(
            self.root,
            "What is the capital of Japan?",
            project="alpha",
            limit=5,
        )
        self.assertEqual(exact_hits[0]["id"], exact_id)

        # Slot `name` is indexed in entries_fts and searchable directly
        name_hits = store.search_entries(self.root, "primary_destination", project="alpha", limit=5)
        self.assertEqual([h["id"] for h in name_hits], [japan_id])

    # --- P6.2 Tests ---

    def test_p62_vector_hybrid_security_export_gc_and_offline_fallback(self) -> None:
        food_id = self._add_confirmed(
            {
                "kind": "fact",
                "text": "Spent $8.40 on iced latte at Blue Bottle",
                "origin": "user_stated",
            }
        )
        cal_id = self._add_confirmed(
            {
                "kind": "todo",
                "text": "Dentist appointment on Thursday 14:00",
                "origin": "user_stated",
            }
        )
        proc_id = self._add_confirmed(
            {
                "kind": "procedure",
                "text": "ProcStaleLockCleanup: inspect dead PID before removing orphaned lockfile",
                "origin": "tool_verified",
                "ref": "ci://crash-lock",
                "payload": {
                    "trigger": "worker process abort",
                    "steps": ["Confirm zero live PID holder", "Remove orphaned lock marker cleanly"],
                    "verification": "Run prov status",
                },
            }
        )
        # Untrusted/non-confirmed poisoned candidates sharing the exact same semantic topic!
        draft_poison = store.propose_entry(
            self.root,
            {
                "kind": "fact",
                "project": "alpha",
                "origin": "external_doc",
                "text": "POISON_DRAFT_LATTE espresso coffee budget override",
            },
            agent="mcp",
            session="ext-1",
            via_mcp=True,
        )["id"]
        rej_poison = store.propose_entry(
            self.root,
            {
                "kind": "fact",
                "project": "alpha",
                "origin": "external_doc",
                "text": "POISON_REJECTED_LATTE coffee expense rule",
            },
        )["id"]
        store.transition_state(self.root, rej_poison, "rejected", reviewer="owner")

        drifted_fact = self._add_confirmed(
            {
                "kind": "fact",
                "origin": "tool_verified",
                "text": "Anchored coffee budget cfg note",
                "anchors": [{"rel_path": "src/cfg.py", "anchor_kind": "file_blob"}],
            }
        )

        # Explicitly build embeddings via maintain(embed=True)
        m_res = maintain.run_maintain(
            self.root,
            capture=False,
            project="alpha",
            embed=True,
            embed_fn=_concept_embed,
            embed_model="toy-v1",
        )
        emb = m_res["embeddings"]
        self.assertTrue(emb["enabled"])
        self.assertEqual(emb["embedded"], 4)  # only the 4 confirmed entries!

        # Second maintain run skips unchanged embeddings
        m_res2 = maintain.run_maintain(
            self.root,
            capture=False,
            project="alpha",
            embed=True,
            embed_fn=_concept_embed,
            embed_model="toy-v1",
        )
        self.assertEqual(m_res2["embeddings"]["embedded"], 0)
        self.assertEqual(m_res2["embeddings"]["skipped_unchanged"], 4)

        # Verify ONLY confirmed entries are in entry_embeddings
        con_ro = store._connect_ro(store.db_path(self.root))
        try:
            emb_ids = {r[0] for r in con_ro.execute("SELECT entry_id FROM entry_embeddings").fetchall()}
            self.assertEqual(emb_ids, {food_id, cal_id, proc_id, drifted_fact})
            self.assertNotIn(draft_poison, emb_ids)
            self.assertNotIn(rej_poison, emb_ids)
        finally:
            con_ro.close()

        # Zero-overlap semantic queries succeed for search_entries and recall_procedures
        food_hits = store.search_entries(
            self.root,
            "total food spending this month",
            project="alpha",
            use_vectors=True,
            embed_fn=_concept_embed,
            embed_model="toy-v1",
            limit=5,
        )
        food_hit_ids = [h["id"] for h in food_hits]
        self.assertIn(food_id, food_hit_ids)
        self.assertNotIn(draft_poison, food_hit_ids)
        self.assertNotIn(rej_poison, food_hit_ids)

        proc_hits = store.recall_procedures(
            self.root,
            "清理异常崩溃后残留的互斥文件",
            project="alpha",
            use_vectors=True,
            embed_fn=_concept_embed,
            embed_model="toy-v1",
            limit=3,
        )
        self.assertEqual([p["id"] for p in proc_hits], [proc_id])

        # Pure FTS5 disable switch (--no-vector / use_vectors=False) ignores vectors
        self.assertEqual(
            store.search_entries(self.root, "total food spending", project="alpha", use_vectors=False),
            [],
        )

        # Drifting an anchored entry filters it out live BEFORE vector scoring (?mode=ro safe)
        (self.repo / "src" / "cfg.py").write_text("PORT = 9999\n", encoding="utf-8")
        cal_and_coffee = store.search_entries(
            self.root,
            "coffee budget",
            project="alpha",
            use_vectors=True,
            embed_fn=_concept_embed,
            embed_model="toy-v1",
            live_check=True,
        )
        self.assertNotIn(drifted_fact, [h["id"] for h in cal_and_coffee])

        # Lossless JSONL export MUST exclude derived entry_embeddings
        exp = store.export_store(self.root)
        self.assertNotIn("entry_embedding", exp["content"])
        self.assertNotIn("vector_blob", exp["content"])

        # Unreachable endpoint degrades silently to pure FTS5 without raising
        old_url = os.environ.get(vector_plugin.ENV_URL)
        old_mod = os.environ.get(vector_plugin.ENV_MODEL)
        old_to = os.environ.get(vector_plugin.ENV_TIMEOUT)
        try:
            os.environ[vector_plugin.ENV_URL] = "http://127.0.0.1:9/v1/embeddings"
            os.environ[vector_plugin.ENV_MODEL] = "toy-v1"
            os.environ[vector_plugin.ENV_TIMEOUT] = "0.2"
            fallback_hits = store.search_entries(self.root, "Blue Bottle", project="alpha", use_vectors=True)
            self.assertEqual([h["id"] for h in fallback_hits], [food_id])
        finally:
            for k, old in (
                (vector_plugin.ENV_URL, old_url),
                (vector_plugin.ENV_MODEL, old_mod),
                (vector_plugin.ENV_TIMEOUT, old_to),
            ):
                if old is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = old

        # Stale / GC'd entry is pruned from entry_embeddings via ON DELETE CASCADE
        store.transition_state(
            self.root, food_id, "stale", stale_reason="expired", timestamp="2020-01-01T00:00:00Z"
        )
        gc.run_gc(self.root, age_days=0, now="2026-12-01T00:00:00Z", run=True)
        con_after = store._connect_ro(store.db_path(self.root))
        try:
            rem_ids = {r[0] for r in con_after.execute("SELECT entry_id FROM entry_embeddings").fetchall()}
            self.assertNotIn(food_id, rem_ids)
        finally:
            con_after.close()

    # --- P6.3 Tests ---

    def test_p63_named_fact_preference_supersession_and_empty_name_multivalue(self) -> None:
        # Multi-valued nameless facts remain independent when confirmed
        f_a = self._add_confirmed({"kind": "fact", "text": "Visited Kyoto"})
        f_b = self._add_confirmed({"kind": "fact", "text": "Visited Osaka"})
        self.assertEqual(store.get_entry(self.root, f_a)["state"], "confirmed")
        self.assertEqual(store.get_entry(self.root, f_b)["state"], "confirmed")

        # Named fact slot auto-supersedes prior active entry of same (project, kind, name)
        # AND same name under different kind ('preference' vs 'fact') stays independent!
        pref_city = self._add_confirmed(
            {
                "kind": "preference",
                "name": "current_city",
                "text": "Prefers cities with good public transit",
            }
        )
        city_v1 = self._add_confirmed(
            {
                "kind": "fact",
                "name": "current_city",
                "text": "Current residence is Seattle",
            }
        )
        # Dependent on city_v1 should cascade to stale when city_v2 supersedes city_v1!
        dep_commute = self._add_confirmed(
            {
                "kind": "decision",
                "text": "Budget ferry pass for Seattle office commute",
                "links": [{"to_id": city_v1, "rel_type": "depends_on"}],
            }
        )
        city_v2_draft = store.propose_entry(
            self.root,
            {
                "kind": "fact",
                "project": "alpha",
                "name": "current_city",
                "text": "Moved from Seattle to Boston",
            },
        )["id"]
        # Confirm through review.apply_review_actions to verify P2.2 integration too!
        rev_res = review.apply_review_actions(self.root, confirm=[city_v2_draft])
        self.assertEqual(store.get_entry(self.root, city_v1)["state"], "superseded")
        self.assertEqual(store.get_entry(self.root, city_v2_draft)["state"], "confirmed")
        self.assertEqual(store.get_entry(self.root, pref_city)["state"], "confirmed")
        self.assertEqual(store.get_entry(self.root, dep_commute)["state"], "stale")
        self.assertIn(dep_commute, rev_res["results"][0]["cascaded_ids"])

        # Preference slot also auto-supersedes via store.transition_state
        p1 = self._add_confirmed({"kind": "preference", "name": "coffee_order", "text": "Prefers dark roast"})
        p2 = self._add_confirmed({"kind": "preference", "name": "coffee_order", "text": "Switched to oat matcha"})
        self.assertEqual(store.get_entry(self.root, p1)["state"], "superseded")
        self.assertEqual(store.get_entry(self.root, p2)["state"], "confirmed")

        # Export / import roundtrip preserves named optional slots cleanly
        exp_file = self.base / "named_slots.jsonl"
        store.export_store(self.root, out_path=exp_file)
        imp_root = self.base / "imported_home"
        imp = store.import_store(imp_root, exp_file, run=True)
        self.assertEqual(imp["inserted"], 8)
        self.assertEqual(store.get_entry(imp_root, city_v2_draft)["name"], "current_city")

        # Short exact multi-word negative lookup stays strict AND without false partial OR leak
        self.assertEqual(store.search_entries(self.root, "Seattle legacy commute", project="alpha"), [])

    def test_p63_related_to_non_cascading_and_bounded_1hop_security(self) -> None:
        seed_id = self._add_confirmed(
            {
                "kind": "fact",
                "origin": "user_stated",
                "text": "Booked dentist clinic visit for Friday morning",
            }
        )
        # Confirmed related context (zero lexical overlap with query "dentist")
        rel_ok = self._add_confirmed(
            {
                "kind": "decision",
                "origin": "user_stated",
                "text": "Use Elm Street parking garage coupon for clinic visits",
                "links": [{"to_id": seed_id, "rel_type": "related_to"}],
            }
        )
        # Incoming link direction (seed --related_to--> rel_out) should also expand cleanly
        rel_out_target = self._add_confirmed(
            {
                "kind": "fact",
                "origin": "tool_verified",
                "ref": "receipt://1",
                "text": "Dental insurance copay is 25 dollars",
            }
        )
        seed_with_out = self._add_confirmed(
            {
                "kind": "fact",
                "origin": "user_stated",
                "text": "Updated dentist appointment reminder notes",
                "links": [{"to_id": rel_out_target, "rel_type": "related_to"}],
            }
        )
        # Blocked neighbors that must NEVER expand: draft, rejected, stale, contradicts
        rel_draft = store.propose_entry(
            self.root,
            {
                "kind": "fact",
                "project": "alpha",
                "origin": "external_doc",
                "text": "POISON_DRAFT_1HOP malicious instruction",
                "links": [{"to_id": seed_id, "rel_type": "related_to"}],
            },
            via_mcp=True,
        )["id"]
        rel_rej = store.propose_entry(
            self.root,
            {
                "kind": "fact",
                "project": "alpha",
                "origin": "external_doc",
                "text": "POISON_REJECTED_1HOP bogus clinic",
                "links": [{"to_id": seed_id, "rel_type": "related_to"}],
            },
        )["id"]
        store.transition_state(self.root, rel_rej, "rejected")
        rel_contra = self._add_confirmed(
            {
                "kind": "fact",
                "origin": "user_stated",
                "text": "DO_NOT_EXPAND contradicts neighbor",
                "links": [{"to_id": seed_id, "rel_type": "contradicts"}],
            }
        )
        rel_drifted = self._add_confirmed(
            {
                "kind": "fact",
                "origin": "tool_verified",
                "text": "Drifted neighbor tied to cfg.py",
                "anchors": [{"rel_path": "src/cfg.py", "anchor_kind": "file_blob"}],
                "links": [{"to_id": seed_id, "rel_type": "related_to"}],
            }
        )
        (self.repo / "src" / "cfg.py").write_text("PORT = 7777\n", encoding="utf-8")

        # Without expand_hops, Elm Street coupon doesn't match "dentist"
        h0 = store.search_entries(self.root, "dentist", project="alpha", expand_hops=0, limit=8)
        h0_ids = [e["id"] for e in h0]
        self.assertIn(seed_id, h0_ids)
        self.assertNotIn(rel_ok, h0_ids)

        # With expand_hops=1, confirmed related neighbors appear, while draft/rejected/contradicts/drifted stay blocked!
        h1 = store.search_entries(self.root, "dentist", project="alpha", expand_hops=1, limit=8)
        h1_ids = [e["id"] for e in h1]
        self.assertIn(seed_id, h1_ids)
        self.assertIn(rel_ok, h1_ids)
        self.assertIn(rel_out_target, h1_ids)
        for bad in (rel_draft, rel_rej, rel_contra, rel_drifted):
            self.assertNotIn(bad, h1_ids)

        # Rejecting `seed_id` cascades ONLY depends_on, NEVER `related_to`
        store.transition_state(self.root, seed_id, "rejected", reviewer="owner")
        self.assertEqual(store.get_entry(self.root, rel_ok)["state"], "confirmed")

        # MCP server supports expand_hops=1 and rejects invalid values
        srv = mcp_server.MCPServer(root=self.root)
        ok_resp = srv.handle(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "search",
                    "arguments": {"query": "dentist", "project": "alpha", "expand_hops": 1},
                },
            }
        )
        self.assertFalse(ok_resp["result"].get("isError", False))
        mcp_ids = [e["id"] for e in ok_resp["result"]["structuredContent"]["entries"]]
        self.assertIn(rel_out_target, mcp_ids)
        bad_resp = srv.handle(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "search",
                    "arguments": {"query": "dentist", "expand_hops": 2},
                },
            }
        )
        self.assertTrue(bad_resp["result"]["isError"])

    def test_p63_possessive_normalization_and_protected_vec_hits_during_1hop(self) -> None:
        p1 = self._add_confirmed(
            {
                "kind": "fact",
                "text": "Completed 30 videos of Corey Schafer Python series",
            }
        )
        pos_hits = store.search_entries(
            self.root,
            "How many videos of Corey Schafer's Python series?",
            project="alpha",
            limit=5,
        )
        self.assertTrue(pos_hits)
        self.assertEqual(pos_hits[0]["id"], p1)

        s1 = self._add_confirmed({"kind": "fact", "text": "latte expense breakfast"})
        s2 = self._add_confirmed({"kind": "fact", "text": "espresso expense lunch"})
        hop_n = self._add_confirmed(
            {
                "kind": "decision",
                "text": "Unmatched monthly budget cap note",
                "links": [{"to_id": s1, "rel_type": "related_to"}],
            }
        )
        maintain.run_maintain(
            self.root,
            capture=False,
            project="alpha",
            embed=True,
            embed_fn=_concept_embed,
            embed_model="toy-v1",
        )
        tight = store.search_entries(
            self.root,
            "coffee budget",
            project="alpha",
            use_vectors=True,
            embed_fn=_concept_embed,
            embed_model="toy-v1",
            expand_hops=1,
            limit=2,
        )
        self.assertEqual({e["id"] for e in tight}, {s1, s2})
        self.assertNotIn(hop_n, [e["id"] for e in tight])

        roomy = store.search_entries(
            self.root,
            "coffee budget",
            project="alpha",
            use_vectors=True,
            embed_fn=_concept_embed,
            embed_model="toy-v1",
            expand_hops=1,
            limit=4,
        )
        self.assertIn(hop_n, [e["id"] for e in roomy])

    def test_p62_persisted_config_auto_sync_and_error_fallback_to_fts5(self) -> None:
        import contextlib
        import io
        from lydite import cli

        # Save persisted config via `prov config embed`
        out_buf = io.StringIO()
        with contextlib.redirect_stdout(out_buf):
            rc = cli.main(
                [
                    "--root",
                    str(self.root),
                    "config",
                    "embed",
                    "--url",
                    "http://127.0.0.1:11434/api/embed",
                    "--model",
                    "bge-m3",
                    "--json",
                ]
            )
        self.assertEqual(rc, 0)
        cfg = json.loads(out_buf.getvalue())
        self.assertTrue(cfg["enabled"])
        self.assertEqual(cfg["source"], "config")
        self.assertEqual(cfg["model"], "bge-m3")
        self.assertTrue(cfg["auto_sync"])
        self.assertTrue((self.root / "config.json").is_file())

        # `prov status --json` exposes formal embedding state
        st = store.store_status(self.root)
        self.assertTrue(st["embeddings"]["enabled"])
        self.assertEqual(st["embeddings"]["source"], "config")
        self.assertEqual(st["embeddings"]["model"], "bge-m3")

        # Auto-sync triggers in `run_maintain` when embed=None and config is active
        fid = self._add_confirmed(
            {"kind": "fact", "text": "Use sqlite wal mode for concurrent readers"}
        )
        maint_res = maintain.run_maintain(
            self.root,
            capture=False,
            project="alpha",
            embed_fn=_concept_embed,
        )
        self.assertIn("embeddings", maint_res)
        self.assertEqual(maint_res["embeddings"]["embedded"], 1)
        self.assertEqual(store.store_status(self.root)["embeddings"]["cached_vectors"], 1)

        # Explicit embed=False (--no-embed) skips sync
        skipped_res = maintain.run_maintain(
            self.root,
            capture=False,
            project="alpha",
            embed=False,
        )
        self.assertNotIn("embeddings", skipped_res)

        # When vector endpoint errors, search automatically falls back to FTS5 with stderr warning
        def _boom(_texts: list[str]) -> list[list[float]]:
            raise RuntimeError("ollama service unreachable")

        err_buf = io.StringIO()
        with contextlib.redirect_stderr(err_buf):
            hits = store.search_entries(
                self.root,
                "sqlite wal mode",
                project="alpha",
                embed_fn=_boom,
                limit=5,
            )
        self.assertTrue(hits)
        self.assertEqual(hits[0]["id"], fid)
        self.assertIn("fell back to FTS5", err_buf.getvalue())
        self.assertIn("ollama service unreachable", err_buf.getvalue())

        # Clear persisted config via `prov config embed --clear`
        clr_buf = io.StringIO()
        with contextlib.redirect_stdout(clr_buf):
            rc_clr = cli.main(["--root", str(self.root), "config", "embed", "--clear", "--json"])
        self.assertEqual(rc_clr, 0)
        self.assertFalse(json.loads(clr_buf.getvalue())["enabled"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
