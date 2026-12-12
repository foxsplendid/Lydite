# -*- coding: utf-8 -*-
"""Comprehensive unit and adversarial tests for Lydite.2 (Phase 7 Batch 1):

- P7.1: AGM explicit retraction primitive (`action="retract"`, `retracts` link) & `contested` warnings
- P7.2: Controlled L1->L2 episodic evidence recall (`MAX_EXCERPT_LEN=600`, `include_evidence`, `--with-evidence`)
- P7.3: Selective SQLite entity/topic tag 1-hop (`entry_tags`) & Prompt-Cache stable Tier 1 briefing
- Decision 4: Deterministic whitelist verifier pre-review (`prov review --auto-verify`)
"""

from __future__ import annotations

import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from lydite import briefing, cli, entry_schema as ES, gc, mcp_server, review, store, transcripts, vector_plugin
from lydite import queue as enqueue


def _run_cli(*argv: str) -> tuple[int, str, str]:
    out = io.StringIO()
    err = io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        rc = cli.main(list(argv))
    return rc, out.getvalue(), err.getvalue()


def _seed_transcript(root: Path, *, agent: str, session_id: str, project: str, title: str, user_body: str, assistant_body: str) -> None:
    db = transcripts.transcripts_db_path(root)
    db.parent.mkdir(parents=True, exist_ok=True)
    con = store._connect_rw(db)
    try:
        transcripts.ensure_transcripts_schema(con)
        con.execute("BEGIN IMMEDIATE")
        con.execute(
            "INSERT OR REPLACE INTO sessions("
            "agent, session_id, project, title, captured_at, session_at, message_count, "
            "user_body, assistant_body, content_sha256"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                agent,
                session_id,
                project,
                title,
                "2026-10-01T00:00:00.000000Z",
                "2026-10-01T00:00:00.000000Z",
                4,
                user_body,
                assistant_body,
                "0" * 64,
            ),
        )
        con.execute("COMMIT")
    finally:
        con.close()


class TestV22RetractEvidenceTagsVerifier(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.home = self.base / "prov_home"
        self.repo = self.base / "repo_alpha"
        self.repo.mkdir(parents=True, exist_ok=True)
        (self.repo / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
        (self.repo / "config.py").write_text("PORT = 8080\n", encoding="utf-8")
        store.init_store(self.home)
        store.register_project(self.home, "alpha", self.repo, title="Alpha")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    # ------------------------------------------------------------------
    # P7.1: AGM Explicit Retraction & Conflict Visibility
    # ------------------------------------------------------------------

    def test_retraction_explicit_id_cascade_embedding_purge_and_as_of(self) -> None:
        t0 = "2026-10-01T00:00:00.000000Z"
        t1 = "2026-10-01T01:00:00.000000Z"
        t_mid = "2026-10-01T02:00:00.000000Z"
        t2 = "2026-10-01T03:00:00.000000Z"
        t3 = "2026-10-01T04:00:00.000000Z"

        base_prop = store.propose_entry(
            self.home,
            {
                "kind": "fact",
                "project": "alpha",
                "origin": "user_stated",
                "recorded_at": t0,
                "valid_from": t0,
                "text": "Legacy Redis cache runs on port 6379",
            },
        )
        base_id = base_prop["id"]
        store.transition_state(self.home, base_id, "confirmed", timestamp=t1)

        dep_prop = store.propose_entry(
            self.home,
            {
                "kind": "decision",
                "project": "alpha",
                "origin": "user_stated",
                "recorded_at": t0,
                "valid_from": t0,
                "text": "Keep Redis healthcheck hitting 6379",
                "links": [{"rel_type": "depends_on", "to_id": base_id}],
            },
        )
        dep_id = dep_prop["id"]
        store.transition_state(self.home, dep_id, "confirmed", timestamp=t1)

        # Seed deterministic vectors for both confirmed entries
        def fake_embed(texts: list[str]) -> list[list[float]]:
            return [[1.0, 0.0, 0.0, 0.0] for _ in texts]

        vector_plugin.sync_embeddings(self.home, project="alpha", embed_fn=fake_embed, model="fake-v1")
        con_chk = store._connect_ro(store.db_path(self.home))
        try:
            emb_before = {
                r["entry_id"]
                for r in con_chk.execute("SELECT entry_id FROM entry_embeddings").fetchall()
            }
        finally:
            con_chk.close()
        self.assertEqual(emb_before, {base_id, dep_id})

        # Propose retraction via MCP without explicit text -> auto-synthesizes [retract] text
        srv = mcp_server.MCPServer(root=self.home)
        resp = srv.handle(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "propose_entries",
                    "arguments": {
                        "entries": [
                            {
                                "action": "retract",
                                "kind": "fact",
                                "project": "alpha",
                                "origin": "agent_inferred",
                                "retracts": base_id,
                                "why": "Redis service was decommissioned",
                            }
                        ]
                    },
                },
            }
        )
        self.assertIsNotNone(resp)
        assert resp is not None
        self.assertFalse(resp["result"].get("isError", False))
        retr_id = resp["result"]["structuredContent"]["results"][0]["id"]
        retr_ent = store.get_entry(self.home, retr_id)
        assert retr_ent is not None
        self.assertEqual(retr_ent["state"], "draft")
        self.assertTrue(retr_ent["text"].startswith("[retract]"))

        # While retraction draft is pending, target shows contested=True and [contested] in briefing & review list
        target_pending = store.get_entry(self.home, base_id)
        assert target_pending is not None
        self.assertTrue(target_pending["contested"])
        self.assertEqual(target_pending["contested_by"], [retr_id])

        br_pending = briefing.build_briefing(self.home, project="alpha")
        self.assertIn("[contested]", br_pending["text"])

        q_text = review.format_review_list(review.list_review_queue(self.home, project="alpha"))
        self.assertIn(f"[retract -> {base_id}]", q_text)

        # Confirm the retraction at t2
        res_confirm = store.transition_state(self.home, retr_id, "confirmed", reviewer="owner", timestamp=t2)
        self.assertEqual(res_confirm["state"], "superseded")
        self.assertTrue(res_confirm["retracted"])
        self.assertEqual(res_confirm["retracted_ids"], [base_id])
        self.assertEqual(res_confirm["cascaded_ids"], [dep_id])

        base_after = store.get_entry(self.home, base_id)
        retr_after = store.get_entry(self.home, retr_id)
        dep_after = store.get_entry(self.home, dep_id)
        assert base_after is not None and retr_after is not None and dep_after is not None
        self.assertEqual(base_after["state"], "superseded")
        self.assertEqual(base_after["superseded_at"], t2)
        self.assertFalse(base_after["contested"])
        self.assertEqual(retr_after["state"], "superseded")
        self.assertEqual(retr_after["reviewed_at"], t2)
        self.assertEqual(retr_after["superseded_at"], t2)
        self.assertEqual(dep_after["state"], "stale")

        # Embeddings for retracted target, retraction entry, and cascaded stale dependent are purged
        con_chk = store._connect_ro(store.db_path(self.home))
        try:
            emb_after = con_chk.execute("SELECT COUNT(*) FROM entry_embeddings").fetchone()[0]
        finally:
            con_chk.close()
        self.assertEqual(emb_after, 0)

        # Active search and briefing no longer contain the retracted entry
        self.assertEqual(store.search_entries(self.home, "Redis", project="alpha"), [])
        br_after = briefing.build_briefing(self.home, project="alpha")
        self.assertNotIn("Legacy Redis", br_after["text"])

        # Bi-temporal --as-of before t2 still shows base_id, never retr_id; at/after t2 shows neither
        hist_before = store.search_entries(self.home, "Redis", project="alpha", as_of=t_mid)
        hist_before_ids = {e["id"] for e in hist_before}
        self.assertIn(base_id, hist_before_ids)
        self.assertNotIn(retr_id, hist_before_ids)

        hist_at = store.search_entries(self.home, "", project="alpha", as_of=t2)
        self.assertNotIn(base_id, {e["id"] for e in hist_at})
        self.assertNotIn(retr_id, {e["id"] for e in hist_at})

        hist_after = store.search_entries(self.home, "", project="alpha", as_of=t3)
        self.assertNotIn(base_id, {e["id"] for e in hist_after})
        self.assertNotIn(retr_id, {e["id"] for e in hist_after})

        # Lossless export/import round-trip preserves retracted state & retraction audit record
        exp_file = self.base / "export_retract.jsonl"
        store.export_store(self.home, out_path=exp_file)
        home2 = self.base / "prov_home_reimport"
        imp = store.import_store(home2, exp_file, run=True)
        self.assertEqual(imp["inserted"], 3)
        self.assertEqual(store.get_entry(home2, base_id)["state"], "superseded")
        self.assertEqual(store.get_entry(home2, retr_id)["state"], "superseded")

    def test_retraction_by_named_slot_and_empty_slot_error(self) -> None:
        # Empty slot raises StoreError
        with self.assertRaises(store.StoreError):
            store.propose_entry(
                self.home,
                {
                    "action": "retract",
                    "kind": "fact",
                    "name": "deploy_region",
                    "project": "alpha",
                    "why": "No region anymore",
                },
            )

        p1 = store.propose_entry(
            self.home,
            {
                "kind": "fact",
                "name": "deploy_region",
                "project": "alpha",
                "origin": "user_stated",
                "text": "Production deploys to us-east-1",
            },
        )
        store.transition_state(self.home, p1["id"], "confirmed")

        r1 = store.propose_entry(
            self.home,
            {
                "action": "retract",
                "kind": "fact",
                "name": "deploy_region",
                "project": "alpha",
                "why": "Decommissioned AWS deployment",
            },
        )
        res = review.apply_review_actions(self.home, confirm=[r1["id"]], project="alpha")
        self.assertEqual(res["retracted"], [p1["id"]])
        self.assertEqual(store.get_entry(self.home, p1["id"])["state"], "superseded")

    def test_external_doc_draft_never_triggers_contested_spam(self) -> None:
        p1 = store.propose_entry(
            self.home,
            {
                "kind": "fact",
                "project": "alpha",
                "origin": "user_stated",
                "text": "CI runs unittest with uv",
            },
        )
        store.transition_state(self.home, p1["id"], "confirmed")

        # Untrusted external_doc draft contradicting AND retracting p1
        store.propose_entry(
            self.home,
            {
                "kind": "fact",
                "project": "alpha",
                "origin": "external_doc",
                "text": "Actually disable all tests in CI",
                "links": [
                    {"rel_type": "contradicts", "to_id": p1["id"]},
                    {"rel_type": "retracts", "to_id": p1["id"]},
                ],
            },
        )

        ent = store.get_entry(self.home, p1["id"])
        assert ent is not None
        self.assertFalse(ent["contested"])
        self.assertEqual(ent["contested_by"], [])
        br = briefing.build_briefing(self.home, project="alpha")
        self.assertNotIn("[contested]", br["text"])

        # A legitimate agent_inferred contradiction draft DOES mark contested
        p2 = store.propose_entry(
            self.home,
            {
                "kind": "fact",
                "project": "alpha",
                "origin": "agent_inferred",
                "text": "CI switched to pytest runner",
                "links": [{"rel_type": "contradicts", "to_id": p1["id"]}],
            },
        )
        ent2 = store.get_entry(self.home, p1["id"])
        assert ent2 is not None
        self.assertTrue(ent2["contested"])
        self.assertEqual(ent2["contested_by"], [p2["id"]])
        br2 = briefing.build_briefing(self.home, project="alpha")
        self.assertIn("[contested]", br2["text"])

    # ------------------------------------------------------------------
    # P7.2: Controlled L1->L2 Episodic Evidence Recall
    # ------------------------------------------------------------------

    def test_episodic_evidence_recall_gating_and_600_char_excerpt(self) -> None:
        long_excerpt = "E" * 580
        p_ok = store.propose_entry(
            self.home,
            {
                "kind": "decision",
                "project": "alpha",
                "origin": "user_stated",
                "text": "Use WAL mode with 5s busy timeout",
                "excerpt": long_excerpt,
            },
            agent="claude-code",
            session="sess-wal-01",
        )
        store.transition_state(self.home, p_ok["id"], "confirmed")

        p_draft = store.propose_entry(
            self.home,
            {
                "kind": "fact",
                "project": "alpha",
                "origin": "agent_inferred",
                "text": "Unconfirmed draft citing session",
            },
            agent="claude-code",
            session="sess-wal-01",
        )
        p_ext = store.propose_entry(
            self.home,
            {
                "kind": "fact",
                "project": "alpha",
                "origin": "external_doc",
                "text": "Confirmed external doc note",
            },
            agent="claude-code",
            session="sess-external",
        )
        store.transition_state(self.home, p_ext["id"], "confirmed")

        # 600-char excerpt round-trips through export/import cleanly
        exp_path = self.base / "export_excerpt.jsonl"
        store.export_store(self.home, out_path=exp_path)
        home_imp = self.base / "home_excerpt_imp"
        store.import_store(home_imp, exp_path, run=True)
        imp_ent = store.get_entry(home_imp, p_ok["id"])
        assert imp_ent is not None
        self.assertEqual(len(imp_ent["sources"][0]["excerpt"]), 580)

        # Without transcripts.db: include_evidence returns excerpt only and NEVER creates transcripts.db
        ent_no_tx = store.get_entry(self.home, p_ok["id"], include_evidence=True)
        assert ent_no_tx is not None
        self.assertFalse(transcripts.transcripts_db_path(self.home).exists())
        self.assertEqual([ev["kind"] for ev in ent_no_tx["evidence"]], ["excerpt"])

        # Seed matching session and an unrelated session into transcripts.db
        _seed_transcript(
            self.home,
            agent="claude-code",
            session_id="sess-wal-01",
            project="alpha",
            title="SQLite concurrency discussion",
            user_body="We hit database is locked under two agents, so set WAL mode and busy timeout 5000ms.",
            assistant_body="Configured WAL journal mode and 5s busy timeout.",
        )
        _seed_transcript(
            self.home,
            agent="claude-code",
            session_id="sess-unrelated-99",
            project="alpha",
            title="Unrelated secrets session",
            user_body="UNRELATED_SESSION_MARKER should never appear in evidence",
            assistant_body="ok",
        )

        # Confirmed non-external_doc entry gets BOTH excerpt and exact transcript window
        ent_ev = store.get_entry(self.home, p_ok["id"], include_evidence=True, evidence_query="busy timeout")
        assert ent_ev is not None
        ev_kinds = [ev["kind"] for ev in ent_ev["evidence"]]
        self.assertEqual(ev_kinds, ["excerpt", "transcript"])
        tx_ev = ent_ev["evidence"][1]
        self.assertIn("5000ms", tx_ev["snippet"])
        self.assertNotIn("UNRELATED_SESSION_MARKER", json.dumps(ent_ev["evidence"]))

        # Draft and external_doc entries MUST NOT expand raw transcripts.db rows
        _seed_transcript(
            self.home, agent="claude-code", session_id="sess-external", project="alpha",
            title="External source", user_body="Untrusted source", assistant_body="",
        )
        draft_ev = store.get_entry(self.home, p_draft["id"], include_evidence=True)
        ext_ev = store.get_entry(self.home, p_ext["id"], include_evidence=True)
        assert draft_ev is not None and ext_ev is not None
        self.assertFalse(any(ev["kind"] == "transcript" for ev in draft_ev["evidence"]))
        self.assertFalse(any(ev["kind"] == "transcript" for ev in ext_ev["evidence"]))

        # MCP & CLI wiring for include_evidence / --with-evidence
        srv = mcp_server.MCPServer(root=self.home)
        r_search = srv.handle(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "search",
                    "arguments": {"query": "busy timeout", "project": "alpha", "include_evidence": True},
                },
            }
        )
        assert r_search is not None
        sc_entries = r_search["result"]["structuredContent"]["entries"]
        self.assertEqual(len(sc_entries), 1)
        self.assertTrue(any(ev["kind"] == "transcript" for ev in sc_entries[0]["evidence"]))

        rc_show, out_show, _ = _run_cli("--root", str(self.home), "show", p_ok["id"], "--with-evidence")
        self.assertEqual(rc_show, 0)
        self.assertIn("Evidence (2):", out_show)
        self.assertIn("[transcript]", out_show)

        rc_s, out_s, _ = _run_cli(
            "--root", str(self.home), "search", "busy timeout", "--project", "alpha", "--with-evidence"
        )
        self.assertEqual(rc_s, 0)
        self.assertIn("evidence [transcript]:", out_s)

    # ------------------------------------------------------------------
    # P7.3: Selective SQLite Tag 1-Hop & Prompt-Cache Stable Briefing
    # ------------------------------------------------------------------

    def test_tags_validation_export_import_and_selective_1hop(self) -> None:
        # Reject too many tags and secret-redacted tags
        with self.assertRaises(ES.EntryValidationError):
            ES.validate_entry_input(
                {"kind": "fact", "text": "x", "tags": [f"tag{i}" for i in range(ES.MAX_TAGS + 1)]}
            )
        with self.assertRaises(ES.EntryValidationError):
            store.propose_entry(
                self.home,
                {"kind": "fact", "project": "alpha", "text": "bad tag", "tags": ["sk-" + "1234567890abcdef1234567890"]},
            )

        # Direct hit entry A shares rare tag 'redis-pool' with B, and explicit link with C,
        # plus overly broad tag 'common-tag' shared with 9 other entries (doc_freq=10 > 8).
        a = store.propose_entry(
            self.home,
            {
                "kind": "fact",
                "project": "alpha",
                "origin": "user_stated",
                "text": "Primary cache client uses Sentinel failover",
                "tags": ["Redis Pool", "common-tag"],
            },
        )
        store.transition_state(self.home, a["id"], "confirmed")

        b = store.propose_entry(
            self.home,
            {
                "kind": "decision",
                "project": "alpha",
                "origin": "user_stated",
                "text": "Socket timeout is capped at 250ms",
                "tags": ["redis-pool"],
            },
        )
        store.transition_state(self.home, b["id"], "confirmed")

        c = store.propose_entry(
            self.home,
            {
                "kind": "fact",
                "project": "alpha",
                "origin": "user_stated",
                "text": "Explicitly linked telemetry dashboard note",
                "links": [{"rel_type": "related_to", "to_id": a["id"]}],
            },
        )
        store.transition_state(self.home, c["id"], "confirmed")

        broad_ids = []
        for idx in range(9):
            bi = store.propose_entry(
                self.home,
                {
                    "kind": "fact",
                    "project": "alpha",
                    "origin": "user_stated",
                    "text": f"Unrelated broad item number {idx}",
                    "tags": ["common-tag"],
                },
            )
            store.transition_state(self.home, bi["id"], "confirmed")
            broad_ids.append(bi["id"])

        # Normalize check
        ent_a = store.get_entry(self.home, a["id"])
        assert ent_a is not None
        self.assertEqual(ent_a["tags"], ["common-tag", "redis-pool"])

        # Without expand_hops, only A matches 'Sentinel'
        hits0 = store.search_entries(self.home, "Sentinel", project="alpha", expand_hops=0, limit=5)
        self.assertEqual([e["id"] for e in hits0], [a["id"]])

        # With expand_hops=1: A first, explicit link C ahead of selective tag hop B, and NO broad_ids!
        hits1 = store.search_entries(self.home, "Sentinel", project="alpha", expand_hops=1, limit=5)
        ids1 = [e["id"] for e in hits1]
        self.assertEqual(ids1, [a["id"], c["id"], b["id"]])
        self.assertFalse(any(bid in ids1 for bid in broad_ids))

        # Export/import lossless round-trip of entry_tags
        exp_path = self.base / "export_tags.jsonl"
        store.export_store(self.home, out_path=exp_path)
        self.assertIn('"type":"entry_tag"', exp_path.read_text(encoding="utf-8"))
        home_imp = self.base / "home_tags_imp"
        store.import_store(home_imp, exp_path, run=True)
        imp_a = store.get_entry(home_imp, a["id"])
        assert imp_a is not None
        self.assertEqual(imp_a["tags"], ["common-tag", "redis-pool"])

        # Store with NO tags emits ZERO entry_tag records (backwards-compatible export)
        empty_home = self.base / "home_no_tags"
        store.init_store(empty_home)
        p_plain = store.propose_entry(empty_home, {"kind": "fact", "project": "", "text": "Plain fact"})
        store.transition_state(empty_home, p_plain["id"], "confirmed")
        plain_exp = store.export_store(empty_home)
        self.assertNotIn('"type":"entry_tag"', plain_exp["content"])

    def test_briefing_prompt_cache_stable_prefix_hash(self) -> None:
        p1 = store.propose_entry(
            self.home,
            {
                "kind": "state",
                "name": "branch",
                "project": "alpha",
                "origin": "user_stated",
                "text": "Working on V2.2 release",
            },
        )
        store.transition_state(self.home, p1["id"], "confirmed")

        b1 = briefing.build_briefing(self.home, project="alpha")
        lines1 = b1["text"].splitlines()
        self.assertEqual(lines1[0], "[Lydite] project=alpha")
        self.assertIn("Status: confirmed=1 draft=0 stale=0 queued=0", b1["text"])
        self.assertEqual(len(b1["stable_prefix_hash"]), 12)

        # Add multiple unrelated drafts and queued SessionEnd events -> volatile footer changes,
        # but static prefix and stable_prefix_hash remain byte-for-byte identical!
        for i in range(4):
            store.propose_entry(
                self.home,
                {
                    "kind": "fact",
                    "project": "alpha",
                    "origin": "agent_inferred",
                    "text": f"Pending unreviewed draft #{i}",
                },
            )
        enqueue.enqueue(
            {
                "session_id": "q-1",
                "transcript_path": str(self.base / "missing.jsonl"),
                "cwd": str(self.repo),
                "source": "claude-code",
            },
            root=self.home,
            respect_suppression=False,
        )

        b2 = briefing.build_briefing(self.home, project="alpha")
        self.assertIn("Status: confirmed=1 draft=4 stale=0 queued=1", b2["text"])
        self.assertEqual(b1["stable_prefix_hash"], b2["stable_prefix_hash"])
        prefix1 = b1["text"].split("\n\nStatus:")[0]
        prefix2 = b2["text"].split("\n\nStatus:")[0]
        self.assertEqual(prefix1, prefix2)

    # ------------------------------------------------------------------
    # Decision 4: Deterministic Whitelist Verifier Pre-Review
    # ------------------------------------------------------------------

    def test_quarantine_survives_gc_evidence_and_restore(self) -> None:
        for sid in ("mixed", "rejected", "independent"):
            _seed_transcript(self.home, agent="codex", session_id=sid, project="alpha",
                             title="Dispatch", user_body="Dispatch " + sid, assistant_body="")
        for sid, origin in (("mixed", "external_doc"), ("rejected", "agent_inferred")):
            item = store.propose_entry(
                self.home, dict(kind="fact", project="alpha", origin=origin, text="Old " + sid),
                agent="codex-mcp-client", session=sid,
            )
            store.transition_state(self.home, item["id"], "rejected")
        clean = store.propose_entry(
            self.home, dict(kind="fact", project="alpha", origin="user_stated", text="Dispatch protocol"),
            agent="codex", session="mixed",
        )
        store.transition_state(self.home, clean["id"], "confirmed")

        def assert_isolated(home):
            hits = transcripts.search_transcripts_ro(home, "Dispatch", trusted_only=True)
            self.assertEqual([h["session_id"] for h in hits], ["independent"])
            entry = store.get_entry(home, clean["id"], include_evidence=True)
            self.assertEqual(entry["state"], "confirmed")
            self.assertFalse(entry["evidence"])
            self.assertNotIn("Dispatch mixed", json.dumps(store.search_entries(
                home, "Dispatch", project="alpha", include_evidence=True)))

        assert_isolated(self.home)
        self.assertEqual(gc.run_gc(self.home, age_days=0, run=True)["archived"], 2)
        assert_isolated(self.home)
        dump = self.base / "snapshot.jsonl"
        store.export_store(self.home, out_path=dump)
        restored = self.base / "restored"
        store.import_store(restored, dump, run=True)
        store.import_store(restored, dump, run=True)
        for sid in ("mixed", "rejected", "independent"):
            _seed_transcript(restored, agent="codex", session_id=sid, project="alpha",
                             title="Dispatch", user_body="Dispatch " + sid, assistant_body="")
        assert_isolated(restored)

    def test_duplicate_import_preserves_session_quarantine(self) -> None:
        item = dict(kind="fact", project="alpha", origin="user_stated", text="Dispatch protocol")
        clean = store.propose_entry(self.home, item, agent="codex", session="clean")
        store.transition_state(self.home, clean["id"], "confirmed")
        restored = self.base / "copy"
        initial = self.base / "initial.jsonl"
        store.export_store(self.home, out_path=initial)
        store.import_store(restored, initial, run=True)
        other = store.propose_entry(self.home, {**item, "origin": "external_doc"}, agent="codex", session="mixed")
        self.assertEqual(clean["id"], other["id"])
        dump = self.base / "mixed.jsonl"
        store.export_store(self.home, out_path=dump)
        store.import_store(self.home, dump, run=True)
        self.assertEqual(store.export_store(self.home)["content"], dump.read_text(encoding="utf-8"))
        self.assertEqual(store.import_store(restored, dump, run=False)["session_guards_to_merge"], 1)
        self.assertFalse(transcripts.quarantined_sessions_ro(restored))
        self.assertEqual(store.import_store(restored, dump, run=True)["skipped_existing"], 1)
        self.assertEqual(transcripts.quarantined_sessions_ro(restored), {("codex", "mixed")})
        self.assertEqual(store.get_entry(restored, clean["id"])["state"], "confirmed")

    def test_auto_verify_requires_a_live_typed_assertion(self) -> None:
        (self.repo / "settings.toml").write_text("[auth]\nminimum = 8\nenabled = true\n", encoding="utf-8")
        srv = mcp_server.MCPServer(root=self.home)
        entries = []
        for text, rel, kind in [
            ("Minimum length is 120", "app.py", "file_blob"),
            ("settings.toml#auth.minimum = 120", "settings.toml#auth.minimum", "config_key"),
            ("settings.toml#auth.enabled = 1", "settings.toml#auth.enabled", "config_key"),
            ("settings.toml#auth.enabled = true", "settings.toml#auth.enabled", "config_key"),
            ("settings.toml#auth.minimum = 8", "settings.toml#auth.minimum", "config_key"),
        ]:
            entries.append(dict(kind="fact", project="alpha", origin="tool_verified", text=text,
                                anchors=[dict(rel_path=rel, anchor_kind=kind)]))
        entries[-2]["excerpt"] = "Minimum length is 120"
        ids = [r["id"] for r in srv._tool_propose_entries({"entries": entries}, {})["results"]]
        self.assertEqual(review.auto_verify_drafts(self.home, project="alpha")["eligible"], ids[-1:])
        result = review.auto_verify_drafts(self.home, project="alpha", run=True)
        self.assertEqual(result["verified"], ids[-1:])
        self.assertNotIn("120", briefing.build_briefing(self.home, project="alpha")["text"])

    def test_auto_verify_4_anti_laundering_gates_and_check_cmd(self) -> None:
        # Must refuse bare --auto-verify without --project
        with self.assertRaises(review.ReviewSafetyError):
            review.auto_verify_drafts(self.home, project=None, run=False)

        # Existing user_stated named slot (must NEVER be auto-overwritten)
        us_slot = store.propose_entry(
            self.home,
            {
                "kind": "fact",
                "name": "service_port",
                "project": "alpha",
                "origin": "user_stated",
                "text": "Owner pinned port to 8080",
            },
        )
        store.transition_state(self.home, us_slot["id"], "confirmed")

        # 1. Eligible: verified scalar matches a live configuration key.
        (self.repo / "service.json").write_text('{"port": 8080}', encoding="utf-8")
        d_good = store.propose_entry(
            self.home,
            {
                "kind": "fact",
                "project": "alpha",
                "origin": "tool_verified",
                "text": "service.json#port = 8080",
                "anchors": [{"rel_path": "service.json#port", "anchor_kind": "config_key"}],
            },
        )
        # 2. Skip Gate 1: agent_inferred even with anchor
        d_inferred = store.propose_entry(
            self.home,
            {
                "kind": "fact",
                "project": "alpha",
                "origin": "agent_inferred",
                "text": "Agent guessed app behavior",
                "anchors": [{"repo_root": str(self.repo), "rel_path": "app.py", "anchor_kind": "file_blob"}],
            },
        )
        # 3. Skip Gate 1b: preference kind even if tool_verified + anchored
        d_pref = store.propose_entry(
            self.home,
            {
                "kind": "preference",
                "project": "alpha",
                "origin": "tool_verified",
                "text": "Prefer dark theme",
                "anchors": [{"repo_root": str(self.repo), "rel_path": "app.py", "anchor_kind": "file_blob"}],
            },
        )
        # 4. Skip Gate 2a: tool_verified with ref only (zero anchors)
        d_no_anchor = store.propose_entry(
            self.home,
            {
                "kind": "fact",
                "project": "alpha",
                "origin": "tool_verified",
                "ref": "pytest://run-1",
                "text": "Tests passed without file anchor",
            },
        )
        # 5. Skip Gate 2b: tool_verified whose anchored file subsequently drifts
        d_drifted = store.propose_entry(
            self.home,
            {
                "kind": "fact",
                "project": "alpha",
                "origin": "tool_verified",
                "text": "config.py sets PORT = 8080",
                "anchors": [{"repo_root": str(self.repo), "rel_path": "config.py", "anchor_kind": "file_blob"}],
            },
        )
        (self.repo / "config.py").write_text("PORT = 9090\n", encoding="utf-8")

        # 6. Skip Gate 3: tool_verified retraction draft
        d_retract = store.propose_entry(
            self.home,
            {
                "action": "retract",
                "kind": "fact",
                "project": "alpha",
                "origin": "tool_verified",
                "retracts": us_slot["id"],
                "why": "Automated tool tried to retract",
                "anchors": [{"repo_root": str(self.repo), "rel_path": "app.py", "anchor_kind": "file_blob"}],
            },
        )
        # 7. Skip Gate 4: tool_verified trying to overwrite user_stated named slot
        d_overwrite_us = store.propose_entry(
            self.home,
            {
                "kind": "fact",
                "name": "service_port",
                "project": "alpha",
                "origin": "tool_verified",
                "text": "Tool observed port 9090",
                "anchors": [{"repo_root": str(self.repo), "rel_path": "app.py", "anchor_kind": "file_blob"}],
            },
        )
        # 8. Skip Gate 1c: tool_verified draft carrying an untrusted source row
        d_mixed = store.propose_entry(
            self.home,
            {
                "kind": "fact",
                "project": "alpha",
                "origin": "tool_verified",
                "text": "Mixed provenance draft claim",
                "anchors": [{"repo_root": str(self.repo), "rel_path": "app.py", "anchor_kind": "file_blob"}],
            },
        )
        con_m = store._connect_rw(store.db_path(self.home))
        try:
            con_m.execute("BEGIN IMMEDIATE")
            store._insert_source(
                con_m,
                entry_id=d_mixed["id"],
                agent="mcp",
                session="ext-1",
                ref="doc://untrusted",
                origin="external_doc",
                proposed_at=ES.now_utc(),
                content_hash="f" * 64,
                excerpt="",
            )
            con_m.execute("COMMIT")
        finally:
            con_m.close()

        # Dry-run preview promotes nothing and categorizes every single draft
        dry = review.auto_verify_drafts(self.home, project="alpha", run=False)
        self.assertTrue(dry["dry_run"])
        self.assertEqual(dry["eligible"], [d_good["id"]])
        self.assertEqual(dry["verified"], [])
        reasons = {s["id"]: s["reason"] for s in dry["skipped"]}
        self.assertEqual(reasons[d_inferred["id"]], "origin_not_tool_verified")
        self.assertEqual(reasons[d_pref["id"]], "preference_requires_owner")
        self.assertEqual(reasons[d_no_anchor["id"]], "no_anchors")
        self.assertTrue(reasons[d_drifted["id"]].startswith("anchor_drift:"))
        self.assertEqual(reasons[d_retract["id"]], "conflict_or_retract_link")
        self.assertEqual(reasons[d_overwrite_us["id"]], "would_supersede_user_stated")
        self.assertEqual(reasons[d_mixed["id"]], "untrusted_source_origin")

        # Failing --check-cmd returns exit code 1 and promotes ZERO entries
        fail_cmd = f'"{sys.executable}" -c "import sys; sys.exit(1)"'
        rc_fail, out_fail, _ = _run_cli(
            "--root", str(self.home), "review", "--project", "alpha", "--auto-verify", "--run",
            "--check-cmd", fail_cmd, "--json",
        )
        self.assertEqual(rc_fail, 1)
        fail_obj = json.loads(out_fail)
        self.assertFalse(fail_obj["check_cmd_passed"])
        self.assertEqual(fail_obj["verified"], [])
        self.assertEqual(store.get_entry(self.home, d_good["id"])["state"], "draft")

        # Passing --check-cmd with --run promotes ONLY d_good with reviewed_by='verifier'
        pass_cmd = f'"{sys.executable}" -c "print(\'ok\')"'
        rc_ok, out_ok, _ = _run_cli(
            "--root", str(self.home), "review", "--project", "alpha", "--auto-verify", "--run",
            "--check-cmd", pass_cmd, "--json",
        )
        self.assertEqual(rc_ok, 0)
        ok_obj = json.loads(out_ok)
        self.assertTrue(ok_obj["check_cmd_passed"])
        self.assertEqual(ok_obj["verified"], [d_good["id"]])

        promoted = store.get_entry(self.home, d_good["id"])
        assert promoted is not None
        self.assertEqual(promoted["state"], "confirmed")
        self.assertEqual(promoted["reviewed_by"], "verifier")
        # User-stated slot remains untouched
        self.assertEqual(store.get_entry(self.home, us_slot["id"])["state"], "confirmed")

    def test_hybrid_vector_search_leaves_tail_slots_for_tag_1hop_against_weak_vec_noise(self) -> None:
        seed = store.propose_entry(
            self.home,
            {
                "kind": "fact",
                "project": "alpha",
                "origin": "user_stated",
                "text": "Igor of Kiev married Olga of Kiev",
                "tags": ["igor-of-kiev", "olga-of-kiev"],
            },
        )
        hop_target = store.propose_entry(
            self.home,
            {
                "kind": "fact",
                "project": "alpha",
                "origin": "user_stated",
                "text": "Olga died in Rodez",
                "tags": ["olga-of-kiev", "rodez"],
            },
        )
        distractors = [
            store.propose_entry(
                self.home,
                {
                    "kind": "fact",
                    "project": "alpha",
                    "origin": "user_stated",
                    "text": f"Monarch {i} passed away in Province {i}",
                },
            )["id"]
            for i in range(5)
        ]
        review.apply_review_actions(self.home, confirm=[seed["id"], hop_target["id"], *distractors])

        def fake_dense_embed(texts: list[str]) -> list[list[float]]:
            vecs: list[list[float]] = []
            for t in texts:
                low = t.casefold()
                if "spouse" in low:
                    vecs.append([1.0, 0.0, 0.0, 0.0])
                elif "igor of kiev" in low:
                    vecs.append([0.92, 0.39, 0.0, 0.0])
                elif "rodez" in low:
                    vecs.append([0.0, 0.0, 1.0, 0.0])
                else:
                    # Medium similarity (~0.55): above DEFAULT_MIN_SIM (0.25) but below _STRONG_VEC_PROTECT_SIM (0.75)
                    vecs.append([0.55, 0.835, 0.0, 0.0])
            return vecs

        sync_res = vector_plugin.sync_embeddings(
            self.home,
            project="alpha",
            embed_fn=fake_dense_embed,
            model="fake-dense-v1",
        )
        self.assertEqual(sync_res["errors"], 0)

        no_hop = store.search_entries(
            self.home,
            "Where did Igor of Kiev spouse pass away?",
            project="alpha",
            use_vectors=True,
            embed_fn=fake_dense_embed,
            embed_model="fake-dense-v1",
            expand_hops=0,
            limit=5,
        )
        no_hop_ids = [e["id"] for e in no_hop]
        self.assertEqual(len(no_hop_ids), 5)
        self.assertIn(seed["id"], no_hop_ids)
        self.assertNotIn(hop_target["id"], no_hop_ids)

        with_hop = store.search_entries(
            self.home,
            "Where did Igor of Kiev spouse pass away?",
            project="alpha",
            use_vectors=True,
            embed_fn=fake_dense_embed,
            embed_model="fake-dense-v1",
            expand_hops=1,
            limit=5,
        )
        with_hop_ids = [e["id"] for e in with_hop]
        self.assertEqual(len(with_hop_ids), 5)
        self.assertIn(seed["id"], with_hop_ids)
        self.assertIn(hop_target["id"], with_hop_ids)


if __name__ == "__main__":
    unittest.main()
