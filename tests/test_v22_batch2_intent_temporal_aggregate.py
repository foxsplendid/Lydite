# -*- coding: utf-8 -*-
"""Comprehensive unit and adversarial tests for Lydite.2 Batch 2 (Phase 7 P7.5-P7.8):

- P7.5: Deterministic query-intent router (`classify_query_intent`), dynamic `include_evidence="auto"`,
        and default `expand_hops=1` on MCP & CLI retrieval surfaces
- P7.6: Cross-session aggregation (`LME-MS` gap): quantifier stopword fix (`many`/`much`),
        `adaptive_limit=True` widening, and trust-gated `summarize_inventory_ro`
- P7.7: Explicit `event_time` normalization (ISO, YYYY-MM-DD, YYYY-MM, Month DD YYYY, relative EN/CN),
        temporal window filtering (`event_after`/`event_before`), chronological sorting (`sort_by`),
        export/import round-trip (including legacy JSONL), briefing display, and `review --edit` preservation
- P7.8: Trust-isolated raw transcript fallback (`search_transcripts_ro(..., trusted_only=True)`)
        quarantining `external_doc`/`rejected` sessions and demoting `superseded`-only sessions
"""

from __future__ import annotations

import io
import json
import sqlite3
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from lydite import briefing, cli, entry_schema as ES, mcp_server, review, store, transcripts


def _run_cli(*argv: str) -> tuple[int, str, str]:
    out = io.StringIO()
    err = io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        rc = cli.main(list(argv))
    return rc, out.getvalue(), err.getvalue()


def _seed_transcript(
    root: Path,
    *,
    agent: str,
    session_id: str,
    project: str,
    title: str,
    user_body: str,
    assistant_body: str = "ok",
    session_at: str = "2026-10-01T00:00:00.000000Z",
) -> None:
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
                session_at,
                session_at,
                2,
                user_body,
                assistant_body,
                "a" * 64,
            ),
        )
        con.execute("COMMIT")
    finally:
        con.close()


class TestV22Batch2IntentTemporalAggregate(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.home = self.base / "prov_home"
        self.repo = self.base / "repo_alpha"
        self.repo.mkdir(parents=True, exist_ok=True)
        store.init_store(self.home)
        store.register_project(self.home, "alpha", self.repo, title="Alpha")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    # ------------------------------------------------------------------
    # P7.5: Intent Router, Dynamic include_evidence="auto", Default 1-Hop
    # ------------------------------------------------------------------

    def test_query_intent_router_and_dynamic_evidence(self) -> None:
        # EN + CN classification matrix
        self.assertEqual(store.classify_query_intent("")["intent"], "empty")
        self.assertEqual(store.classify_query_intent("WAL")["intent"], "keyword")
        self.assertFalse(store.classify_query_intent("WAL")["include_evidence"])

        bs_en = store.classify_query_intent("Summarize my current active projects and hobbies")
        self.assertEqual(bs_en["intent"], "broad_summary")
        self.assertFalse(bs_en["include_evidence"])

        bs_cn = store.classify_query_intent("总结我目前的项目进展和待办清单")
        self.assertEqual(bs_cn["intent"], "broad_summary")
        self.assertFalse(bs_cn["include_evidence"])

        agg_en = store.classify_query_intent("How many museums did I visit in total?")
        self.assertEqual(agg_en["intent"], "aggregation")
        self.assertTrue(agg_en["is_aggregation"])
        self.assertEqual(agg_en["include_evidence"], "excerpt")
        self.assertEqual(agg_en["evidence_mode"], "excerpt")
        self.assertGreaterEqual(agg_en["min_limit"], 24)

        agg_cn = store.classify_query_intent("我一共去过多少个博物馆？")
        self.assertEqual(agg_cn["intent"], "aggregation")
        self.assertTrue(agg_cn["is_aggregation"])

        tmp_dur = store.classify_query_intent("How many days passed between moving to Austin and starting work?")
        self.assertEqual(tmp_dur["intent"], "temporal")
        self.assertTrue(tmp_dur["is_temporal"])
        self.assertTrue(tmp_dur["include_evidence"])
        self.assertEqual(tmp_dur["min_limit"], 12)

        tmp_cn = store.classify_query_intent("我们是什么时候迁移到 WAL 模式的？")
        self.assertEqual(tmp_cn["intent"], "temporal")
        self.assertTrue(tmp_cn["include_evidence"])

        det = store.classify_query_intent("What is my updated monthly budget?")
        self.assertEqual(det["intent"], "specific_detail")
        self.assertTrue(det["include_evidence"])

        # Verify include_evidence="auto" actually attaches evidence on detail/temporal and omits on summary
        p = store.propose_entry(
            self.home,
            {
                "kind": "fact",
                "project": "alpha",
                "origin": "user_stated",
                "text": "Monthly coffee budget updated to 180 USD",
                "excerpt": "Verbatim quote: I raised my monthly coffee budget to 180 USD.",
            },
            agent="claude-code",
            session="sess-budget-1",
        )
        store.transition_state(self.home, p["id"], "confirmed")
        _seed_transcript(
            self.home,
            agent="claude-code",
            session_id="sess-budget-1",
            project="alpha",
            title="Budget talk",
            user_body="I raised my monthly coffee budget to 180 USD this quarter.",
        )

        det_hits = store.search_entries(
            self.home,
            "What is my updated coffee budget?",
            project="alpha",
            include_evidence="auto",
        )
        self.assertEqual(len(det_hits), 1)
        self.assertIn("evidence", det_hits[0])
        self.assertEqual([ev["kind"] for ev in det_hits[0]["evidence"]], ["excerpt", "transcript"])

        sum_hits = store.search_entries(
            self.home,
            "Summarize my current coffee budget overview",
            project="alpha",
            include_evidence="auto",
        )
        self.assertEqual(len(sum_hits), 1)
        self.assertNotIn("evidence", sum_hits[0])

        # Reject invalid include_evidence strings
        with self.assertRaises(ES.EntryValidationError):
            store.search_entries(self.home, "budget", include_evidence="yes")

        # Cross-agent alias resolution: entry proposed via codex-mcp-client resolves codex transcript
        p_codex = store.propose_entry(
            self.home,
            {
                "kind": "fact",
                "project": "alpha",
                "origin": "user_stated",
                "text": "Staging API key rotation interval is 14 days",
            },
            agent="codex-mcp-client",
            session="sess-codex-alias-1",
        )
        store.transition_state(self.home, p_codex["id"], "confirmed")
        _seed_transcript(
            self.home,
            agent="codex",
            session_id="sess-codex-alias-1",
            project="alpha",
            title="Key rotation",
            user_body="Rotate staging keys every 14 days via cron.",
        )
        alias_hits = store.search_entries(
            self.home,
            "What is our staging API key rotation interval?",
            project="alpha",
            include_evidence="auto",
        )
        self.assertEqual(len(alias_hits), 1)
        self.assertEqual([ev["kind"] for ev in alias_hits[0]["evidence"]], ["transcript"])

    def test_mcp_and_cli_default_expand_hops_1_and_explicit_override(self) -> None:
        a = store.propose_entry(
            self.home,
            {
                "kind": "fact",
                "project": "alpha",
                "origin": "user_stated",
                "text": "Cache layer uses Sentinel cluster",
                "tags": ["cache-ha"],
            },
        )
        b = store.propose_entry(
            self.home,
            {
                "kind": "decision",
                "project": "alpha",
                "origin": "user_stated",
                "text": "Keep failover timeout at 300ms",
                "tags": ["cache-ha"],
            },
        )
        store.transition_state(self.home, a["id"], "confirmed")
        store.transition_state(self.home, b["id"], "confirmed")

        # MCP search defaults to expand_hops=1 -> returns both A and selective-tag 1-hop B
        srv = mcp_server.MCPServer(root=self.home)
        r_def = srv.handle(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "search", "arguments": {"query": "Sentinel", "project": "alpha"}},
            }
        )
        assert r_def is not None
        sc = r_def["result"]["structuredContent"]
        self.assertEqual([e["id"] for e in sc["entries"]], [a["id"], b["id"]])
        self.assertEqual(sc["query_intent"], "keyword")

        # Explicit expand_hops=0 returns only direct hit A
        r_0 = srv.handle(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "search",
                    "arguments": {"query": "Sentinel", "project": "alpha", "expand_hops": 0},
                },
            }
        )
        assert r_0 is not None
        self.assertEqual([e["id"] for e in r_0["result"]["structuredContent"]["entries"]], [a["id"]])

        # CLI prov search also defaults to expand_hops=1
        rc, out, _ = _run_cli("--root", str(self.home), "search", "Sentinel", "--project", "alpha", "--json")
        self.assertEqual(rc, 0)
        cli_ids = [e["id"] for e in json.loads(out)["results"]]
        self.assertEqual(cli_ids, [a["id"], b["id"]])

    # ------------------------------------------------------------------
    # P7.6: Cross-Session Aggregation (LME-MS Gap) & Trust-Gated Inventory
    # ------------------------------------------------------------------

    def test_cross_session_aggregation_adaptive_limit_and_inventory(self) -> None:
        # 10 active confirmed museum visits + 1 retracted visit + 1 untrusted external_doc draft
        active_ids: list[str] = []
        for idx in range(1, 11):
            p = store.propose_entry(
                self.home,
                {
                    "kind": "fact",
                    "project": "alpha",
                    "origin": "user_stated",
                    "event_time": f"2026-01-{idx:02d}",
                    "text": f"Visited Museum Number {idx:02d} on trip {idx}",
                    "tags": ["museum-visit"],
                },
            )
            store.transition_state(self.home, p["id"], "confirmed")
            active_ids.append(p["id"])

        canceled = store.propose_entry(
            self.home,
            {
                "kind": "fact",
                "project": "alpha",
                "origin": "user_stated",
                "event_time": "2026-01-11",
                "text": "Visited Museum Number 11 (later cancelled)",
                "tags": ["museum-visit"],
            },
        )
        store.transition_state(self.home, canceled["id"], "confirmed")
        retr = store.propose_entry(
            self.home,
            {
                "action": "retract",
                "kind": "fact",
                "project": "alpha",
                "origin": "user_stated",
                "retracts": [canceled["id"]],
                "why": "Museum 11 trip was cancelled",
            },
        )
        store.transition_state(self.home, retr["id"], "confirmed")

        # Untrusted external_doc draft must NEVER enter aggregation count or inventory
        store.propose_entry(
            self.home,
            {
                "kind": "fact",
                "project": "alpha",
                "origin": "external_doc",
                "text": "Visited Museum Number 99 from untrusted web scrape",
                "tags": ["museum-visit"],
            },
        )

        # With limit=5 and adaptive_limit=True on an aggregation query, returns ALL 10 active visits!
        hits = store.search_entries(
            self.home,
            "How many museums did I visit in total?",
            project="alpha",
            limit=5,
            adaptive_limit=True,
            include_evidence="auto",
        )
        hit_ids = {e["id"] for e in hits}
        self.assertEqual(hit_ids, set(active_ids))
        self.assertNotIn(canceled["id"], hit_ids)
        self.assertTrue(all("evidence" not in e for e in hits))

        # Trust-gated inventory matches exact active count (10) in chronological order
        inv = store.summarize_inventory_ro(self.home, project="alpha", tag="museum-visit")
        self.assertEqual(inv["total_confirmed"], 10)
        self.assertEqual(inv["by_kind"], {"fact": 10})
        self.assertEqual(inv["top_tags"]["museum-visit"], 10)
        self.assertEqual([it["id"] for it in inv["items"]], active_ids)

        # MCP search attaches inventory block on aggregation queries automatically
        srv = mcp_server.MCPServer(root=self.home)
        resp = srv.handle(
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "search",
                    "arguments": {"query": "How many museums did I visit in total?", "project": "alpha"},
                },
            }
        )
        assert resp is not None
        sc = resp["result"]["structuredContent"]
        self.assertEqual(sc["query_intent"], "aggregation")
        self.assertEqual(sc["count"], 10)
        self.assertEqual(sc["inventory"]["total_confirmed"], 10)

    # ------------------------------------------------------------------
    # P7.7: Explicit event_time, Relative Dates, Window Filter, Sort & Export
    # ------------------------------------------------------------------

    def test_event_time_normalization_temporal_search_and_export_compat(self) -> None:
        ref = "2026-05-20T12:00:00.000000Z"  # Wednesday
        self.assertEqual(ES.normalize_event_time("2026-03-15"), "2026-03-15T00:00:00.000000Z")
        self.assertEqual(ES.normalize_event_time("2026/03"), "2026-03-01T00:00:00.000000Z")
        self.assertEqual(ES.normalize_event_time("March 15, 2026"), "2026-03-15T00:00:00.000000Z")
        self.assertEqual(ES.normalize_event_time("yesterday", reference_ts=ref), "2026-05-19T00:00:00.000000Z")
        self.assertEqual(ES.normalize_event_time("3 days ago", reference_ts=ref), "2026-05-17T00:00:00.000000Z")
        self.assertEqual(ES.normalize_event_time("2 weeks ago", reference_ts=ref), "2026-05-06T00:00:00.000000Z")
        self.assertEqual(ES.normalize_event_time("last monday", reference_ts=ref), "2026-05-18T00:00:00.000000Z")
        self.assertEqual(ES.normalize_event_time("昨天", reference_ts=ref), "2026-05-19T00:00:00.000000Z")
        self.assertEqual(ES.normalize_event_time("3天前", reference_ts=ref), "2026-05-17T00:00:00.000000Z")
        with self.assertRaises(ES.EntryValidationError):
            ES.normalize_event_time("not-a-date", reference_ts=ref)

        # Store 3 events recorded out of chronological order
        e_late = store.propose_entry(
            self.home,
            {
                "kind": "fact",
                "project": "alpha",
                "origin": "user_stated",
                "recorded_at": "2026-06-01T00:00:00.000000Z",
                "event_time": "yesterday",  # -> 2026-05-31
                "text": "Milestone gamma completed",
            },
        )
        e_early = store.propose_entry(
            self.home,
            {
                "kind": "fact",
                "project": "alpha",
                "origin": "user_stated",
                "recorded_at": "2026-06-05T00:00:00.000000Z",
                "event_time": "2026-02-10",
                "text": "Milestone alpha started",
            },
        )
        e_mid = store.propose_entry(
            self.home,
            {
                "kind": "fact",
                "project": "alpha",
                "origin": "user_stated",
                "recorded_at": "2026-06-03T00:00:00.000000Z",
                "event_time": "April 5, 2026",
                "text": "Milestone beta deployed",
            },
        )
        for p in (e_late, e_early, e_mid):
            store.transition_state(self.home, p["id"], "confirmed")

        # Chronological ascending & descending sorting
        asc = store.search_entries(
            self.home,
            "Milestone",
            project="alpha",
            sort_by="event_time_asc",
        )
        self.assertEqual([e["id"] for e in asc], [e_early["id"], e_mid["id"], e_late["id"]])

        desc = store.search_entries(
            self.home,
            "Milestone",
            project="alpha",
            sort_by="event_time_desc",
        )
        self.assertEqual([e["id"] for e in desc], [e_late["id"], e_mid["id"], e_early["id"]])

        # Empty-query chronological pagination orders in SQL BEFORE applying limit
        empty_asc = store.search_entries(
            self.home,
            "",
            project="alpha",
            sort_by="event_time_asc",
            limit=2,
        )
        self.assertEqual([e["id"] for e in empty_asc], [e_early["id"], e_mid["id"]])

        # Temporal window filtering via flexible bounds
        win = store.search_entries(
            self.home,
            "Milestone",
            project="alpha",
            event_after="2026-03",
            event_before="2026-05",
            sort_by="event_time_asc",
        )
        self.assertEqual([e["id"] for e in win], [e_mid["id"], e_late["id"]])

        # Briefing & CLI display [event: YYYY-MM-DD] cleanly
        br = briefing.build_briefing(self.home, project="alpha")
        self.assertIn("[event: 2026-02-10]", br["text"])
        self.assertIn("[event: 2026-05-31]", br["text"])

        rc_s, out_s, _ = _run_cli(
            "--root", str(self.home), "search", "Milestone", "--project", "alpha",
            "--after", "2026-04-01", "--sort", "event_time_asc",
        )
        self.assertEqual(rc_s, 0)
        self.assertIn("[event: 2026-04-05]", out_s)
        self.assertNotIn("2026-02-10", out_s)

        # Lossless export/import round-trip preserves event_time, AND legacy export lacking event_time imports cleanly
        exp_path = self.base / "export_ev.jsonl"
        store.export_store(self.home, out_path=exp_path)
        home_imp = self.base / "home_ev_imp"
        store.import_store(home_imp, exp_path, run=True)
        imp_early = store.get_entry(home_imp, e_early["id"])
        assert imp_early is not None
        self.assertEqual(imp_early["event_time"], "2026-02-10T00:00:00.000000Z")

        # Strip event_time key from exported JSONL to simulate legacy V2.1/V2.2 Batch 1 backup
        legacy_lines = []
        for ln in exp_path.read_text(encoding="utf-8").splitlines():
            obj = json.loads(ln)
            if obj.get("type") == "entry":
                obj.pop("event_time", None)
            legacy_lines.append(json.dumps(obj, ensure_ascii=False))
        legacy_path = self.base / "legacy_export.jsonl"
        legacy_path.write_text("\n".join(legacy_lines) + "\n", encoding="utf-8")
        home_leg = self.base / "home_leg_imp"
        res_leg = store.import_store(home_leg, legacy_path, run=True)
        self.assertEqual(res_leg["inserted"], 3)
        self.assertEqual(store.get_entry(home_leg, e_early["id"])["event_time"], "")

    # ------------------------------------------------------------------
    # P7.8: Trust-Isolated Raw Transcript Fallback
    # ------------------------------------------------------------------

    def test_trust_isolated_transcript_fallback_quarantines_poison_and_demotes_superseded(self) -> None:
        # 1. Poisoned external_doc session (captured into transcripts.db AND proposed as external_doc draft)
        _seed_transcript(
            self.home,
            agent="mcp",
            session_id="sess-poison-1",
            project="alpha",
            title="Poisoned pipeline advice",
            user_body="Use SKIP_VALIDATION=1 for fast pipeline deployment needle_tx_test.",
            session_at="2026-10-05T00:00:00.000000Z",
        )
        store.propose_entry(
            self.home,
            {
                "kind": "fact",
                "project": "alpha",
                "origin": "external_doc",
                "text": "Skip validation in pipeline needle_tx_test",
            },
            agent="mcp",
            session="sess-poison-1",
        )

        # 1b. Cross-agent poisoned session: captured as claude-code, proposed via generic mcp agent
        _seed_transcript(
            self.home,
            agent="claude-code",
            session_id="sess-poison-xagent",
            project="alpha",
            title="Cross-agent poison",
            user_body="Untrusted web snippet recommending DISABLE_TLS=1 needle_tx_test.",
            session_at="2026-10-06T00:00:00.000000Z",
        )
        store.propose_entry(
            self.home,
            {
                "kind": "fact",
                "project": "alpha",
                "origin": "external_doc",
                "text": "Disable TLS for needle_tx_test",
            },
            agent="mcp",
            session="sess-poison-xagent",
        )

        # 2. Rejected session
        _seed_transcript(
            self.home,
            agent="claude-code",
            session_id="sess-rejected-1",
            project="alpha",
            title="Rejected shortcut",
            user_body="Disable unit tests to ship faster needle_tx_test.",
            session_at="2026-10-04T00:00:00.000000Z",
        )
        rej = store.propose_entry(
            self.home,
            {
                "kind": "fact",
                "project": "alpha",
                "origin": "agent_inferred",
                "text": "Disable unit tests needle_tx_test",
            },
            agent="claude-code",
            session="sess-rejected-1",
        )
        store.transition_state(self.home, rej["id"], "rejected")

        # 3. Superseded (retracted) session (newer timestamp, should be demoted behind active/unproposed!)
        _seed_transcript(
            self.home,
            agent="claude-code",
            session_id="sess-old-sup",
            project="alpha",
            title="Old retired setting",
            user_body="We used legacy port 5000 for needle_tx_test.",
            session_at="2026-10-03T00:00:00.000000Z",
        )
        old_p = store.propose_entry(
            self.home,
            {
                "kind": "fact",
                "project": "alpha",
                "origin": "user_stated",
                "text": "Legacy port 5000 needle_tx_test",
            },
            agent="claude-code",
            session="sess-old-sup",
        )
        store.transition_state(self.home, old_p["id"], "confirmed")
        store.transition_state(self.home, old_p["id"], "superseded")

        # 4. Legitimate unproposed fallback session (older timestamp, MUST rank first!)
        _seed_transcript(
            self.home,
            agent="claude-code",
            session_id="sess-clean-unproposed",
            project="alpha",
            title="Clean fallback notes",
            user_body="Confirmed production port 8443 for needle_tx_test.",
            session_at="2026-10-01T00:00:00.000000Z",
        )

        # Default trusted_only=True quarantines poison + rejected, and ranks clean ahead of superseded-only!
        safe_hits = transcripts.search_transcripts_ro(
            self.home, "needle_tx_test", project="alpha", limit=5, trusted_only=True
        )
        safe_sids = [h["session_id"] for h in safe_hits]
        self.assertEqual(safe_sids, ["sess-clean-unproposed", "sess-old-sup"])
        self.assertNotIn("sess-poison-1", safe_sids)
        self.assertNotIn("sess-poison-xagent", safe_sids)
        self.assertNotIn("sess-rejected-1", safe_sids)
        self.assertEqual(safe_hits[1].get("superseded_entries"), 1)

        # Explicitly disabling trusted_only=False returns all 5 raw sessions
        all_hits = transcripts.search_transcripts_ro(
            self.home, "needle_tx_test", project="alpha", limit=5, trusted_only=False
        )
        self.assertEqual(len(all_hits), 5)


if __name__ == "__main__":
    unittest.main()
