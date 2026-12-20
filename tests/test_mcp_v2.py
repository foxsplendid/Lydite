# -*- coding: utf-8 -*-
"""Comprehensive unit & protocol tests for Lydite MCP server (P3.2)."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from lydite import entry_schema as ES
from lydite import mcp_server, store, transcripts

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures" / "mcp"


def _assert_matches_schema(tc: unittest.TestCase, value: object, schema: dict, path: str = "$") -> None:
    expected = schema.get("type")
    if expected is not None:
        types = expected if isinstance(expected, list) else [expected]
        ok = False
        for t in types:
            if t == "null" and value is None:
                ok = True
            elif t == "boolean" and isinstance(value, bool):
                ok = True
            elif t == "integer" and isinstance(value, int) and not isinstance(value, bool):
                ok = True
            elif t == "string" and isinstance(value, str):
                ok = True
            elif t == "array" and isinstance(value, list):
                ok = True
            elif t == "object" and isinstance(value, dict):
                ok = True
        tc.assertTrue(ok, f"{path}: {value!r} does not match {expected!r}")
    if isinstance(value, dict):
        for req in schema.get("required", ()):
            tc.assertIn(req, value, f"{path}: missing required key {req!r}")
        for prop, sub in (schema.get("properties") or {}).items():
            if prop in value:
                _assert_matches_schema(tc, value[prop], sub, f"{path}.{prop}")
    elif isinstance(value, list) and "items" in schema:
        for idx, item in enumerate(value):
            _assert_matches_schema(tc, item, schema["items"], f"{path}[{idx}]")


def _proc_payload(trigger: str, steps: list[str], verification: str = "Run pytest smoke check") -> dict:
    return {
        "trigger": trigger,
        "steps": steps,
        "pitfalls": ["Check exit status"],
        "verification": verification,
    }


class TestMCPV2Server(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.addCleanup(self.td.cleanup)
        self.base = Path(self.td.name)
        self.root = self.base / "store"
        self.repo = self.base / "repo"
        self.repo.mkdir(parents=True)
        (self.repo / "src").mkdir()
        self.anchor_file = self.repo / "src" / "app.py"
        self.anchor_file.write_text("print('v1')\n", encoding="utf-8")
        store.init_store(self.root)
        store.register_project(self.root, "proj", self.repo, title="Test Project")
        self.server = mcp_server.MCPServer(root=self.root)

    def _call(self, name: str, arguments: dict | None = None, *, req_id: int = 10, meta: dict | None = None) -> dict:
        params: dict = {"name": name, "arguments": arguments if arguments is not None else {}}
        if meta is not None:
            params["_meta"] = meta
        resp = self.server.handle({"jsonrpc": "2.0", "id": req_id, "method": "tools/call", "params": params})
        self.assertIsNotNone(resp)
        return resp

    def test_protocol_versions_discover_notifications_and_recorded_fixtures(self):
        for pv in ("2024-11-05", "2025-06-18", "2025-11-25", "2026-07-28"):
            with self.subTest(pv=pv):
                srv = mcp_server.MCPServer(root=self.root)
                r = srv.handle({
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {"protocolVersion": pv, "clientInfo": {"name": "codex-mcp-client"}},
                })
                self.assertEqual(r["result"]["protocolVersion"], pv)
                self.assertEqual(r["result"]["serverInfo"]["version"], mcp_server.VERSION)
                self.assertIn("lyd review", r["result"]["instructions"])

        fallback = self.server.handle({
            "jsonrpc": "2.0",
            "id": 2,
            "method": "initialize",
            "params": {"protocolVersion": "1999-01-01"},
        })
        self.assertEqual(fallback["result"]["protocolVersion"], mcp_server.DEFAULT_PROTOCOL)

        disc = self.server.handle({
            "jsonrpc": "2.0",
            "id": 3,
            "method": "server/discover",
            "params": {"_meta": {"traceId": "t-1"}},
        })
        self.assertEqual(disc["result"]["protocolVersion"], "2026-07-28")
        self.assertEqual(len(disc["result"]["tools"]), 10)

        self.assertEqual(self.server.handle({"jsonrpc": "2.0", "id": 4, "method": "ping"})["result"], {})
        self.assertIsNone(self.server.handle({"jsonrpc": "2.0", "method": "notifications/initialized"}))
        self.assertEqual(
            self.server.handle({"jsonrpc": "2.0", "id": 5, "method": "nope/method"})["error"]["code"],
            -32601,
        )
        self.assertEqual(
            self.server.handle({"jsonrpc": "2.0", "id": 6, "method": "tools/call", "params": {"name": "bad"}})["error"]["code"],
            -32602,
        )

        # Replay recorded P3.1 fixtures through fresh MCPServer instances
        for fname in ("claude_code_handshake.json", "codex_handshake.json"):
            doc = json.loads((FIXTURES_DIR / fname).read_text(encoding="utf-8"))
            srv = mcp_server.MCPServer(root=self.root)
            resps = [srv.handle(req) for req in doc["requests"]]
            self.assertEqual(resps[0]["result"]["protocolVersion"], doc["requests"][0]["params"]["protocolVersion"])
            self.assertIsNone(resps[1])
            self.assertEqual(len(resps[2]["result"]["tools"]), 10)

        # Verify readOnlyHint metadata accurately separates read vs write tools
        by_name = {t["name"]: t for t in mcp_server.TOOLS}
        for rname in ("get_briefing", "search", "recall_procedures", "get_entry",
                      "plan_fold", "resume_task", "get_continuation_frame"):
            self.assertTrue(by_name[rname]["annotations"]["readOnlyHint"])
        for wname in ("propose_entries", "record_outcome", "fold_context"):
            self.assertFalse(by_name[wname]["annotations"]["readOnlyHint"])

    def test_ro_reads_on_uninitialized_store_create_zero_files(self):
        empty_root = self.base / "never_created"
        srv = mcp_server.MCPServer(root=empty_root)
        b = srv.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "get_briefing", "arguments": {}}})
        s = srv.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "search", "arguments": {"query": "alpha", "include_transcripts": True}}})
        rp = srv.handle({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "recall_procedures", "arguments": {"query": "alpha"}}})
        ge = srv.handle({"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "get_entry", "arguments": {"id": "e_0123456789ab"}}})
        cf = srv.handle({"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "get_continuation_frame", "arguments": {"project": "proj"}}})
        self.assertFalse(empty_root.exists())
        self.assertFalse(b["result"]["structuredContent"]["db_exists"])
        self.assertFalse(cf["result"]["structuredContent"]["db_exists"])
        self.assertEqual(s["result"]["structuredContent"]["count"], 0)
        self.assertEqual(s["result"]["structuredContent"]["transcript_count"], 0)
        self.assertEqual(rp["result"]["structuredContent"]["count"], 0)
        self.assertTrue(ge["result"]["isError"])

    def test_propose_entries_atomicity_anti_laundering_and_agent_normalization(self):
        # Empty and >20 batches rejected
        self.assertTrue(self._call("propose_entries", {"entries": []})["result"]["isError"])
        too_many = [{"kind": "fact", "project": "proj", "text": f"Fact {i}"} for i in range(21)]
        self.assertTrue(self._call("propose_entries", {"entries": too_many})["result"]["isError"])

        # Initialize as codex-mcp-client -> normalized default agent 'codex'
        self.server.handle({
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"protocolVersion": "2025-06-18", "clientInfo": {"name": "codex-mcp-client"}},
        })

        # Item #1 is valid, Item #2 has invalid origin='user_stated' -> entire batch rolls back atomically
        mixed_batch = [
            {"kind": "fact", "project": "proj", "text": "Must never persist on batch failure"},
            {"kind": "fact", "project": "proj", "text": "Blocked", "origin": "user_stated"},
        ]
        bad_resp = self._call("propose_entries", {"entries": mixed_batch})
        self.assertTrue(bad_resp["result"]["isError"])
        self.assertEqual(store.search_entries(self.root, "Must never persist", states=["draft"]), [])

        # Missing tool_verified proof, unverified procedure, and forged link from_id all fail
        for bad_item in (
            {"kind": "fact", "project": "proj", "text": "Claim verified", "origin": "tool_verified"},
            {
                "kind": "procedure",
                "project": "proj",
                "text": "Unverified proc",
                "payload": {"trigger": "test", "steps": ["do x"], "verification": "TBD"},
            },
            {
                "kind": "fact",
                "project": "proj",
                "text": "Forged edge",
                "links": [{"from_id": "e_ffffffffffff", "to_id": "e_000000000000", "rel_type": "depends_on"}],
            },
        ):
            r = self._call("propose_entries", {"entries": [bad_item]})
            self.assertTrue(r["result"]["isError"], f"Expected error for {bad_item}")

        # Valid external_doc parent + tool_verified child + state='confirmed' attempt -> forced draft & clamped
        ext_id = ES.compute_entry_id("fact", "proj", "", "External doc claim")
        batch_ok = self._call(
            "propose_entries",
            {
                "entries": [
                    {
                        "kind": "fact",
                        "project": "proj",
                        "text": "External doc claim",
                        "origin": "external_doc",
                        "state": "confirmed",  # must be ignored
                    },
                    {
                        "kind": "decision",
                        "project": "proj",
                        "text": "Derived decision",
                        "why": "Built from external note",
                        "agent": "claude-code",
                        "session": "override",
                        "origin": "tool_verified",
                        "ref": "tool:unittest#1",
                        "links": [{"to_id": ext_id, "rel_type": "derived_from"}],
                    },
                ]
            },
            meta={"session": "cx-sess-1"},
        )
        sc = batch_ok["result"]["structuredContent"]
        self.assertEqual(sc["count"], 2)
        self.assertEqual(sc["results"][0]["state"], "draft")
        self.assertEqual(sc["results"][1]["state"], "draft")
        self.assertEqual(sc["results"][1]["origin"], "external_doc")
        self.assertTrue(sc["results"][1]["origin_clamped"])

        # get_entry confirms agent normalized from codex-mcp-client -> codex & session captured via _meta
        ge = self._call("get_entry", {"id": sc["results"][1]["id"]})["result"]["structuredContent"]["entry"]
        self.assertEqual(ge["state"], "draft")
        self.assertEqual(ge["sources"][0]["agent"], "codex")
        self.assertEqual(ge["sources"][0]["session"], "cx-sess-1")

    def test_record_outcome_dedup_and_upgrade_rules(self):
        draft_res = store.propose_entry(self.root, {"kind": "fact", "project": "proj", "text": "Only draft"})
        self.assertTrue(
            self._call("record_outcome", {"entry_id": draft_res["id"], "outcome": "helped"})["result"]["isError"]
        )

        proc = store.propose_entry(
            self.root,
            {
                "kind": "procedure",
                "project": "proj",
                "text": "Rebuild sqlite index cleanly",
                "payload": _proc_payload("sqlite index", ["run prov status", "check counts"]),
            },
        )
        store.transition_state(self.root, proc["id"], "confirmed", reviewer="owner")

        r1 = self._call("record_outcome", {"entry_id": proc["id"], "outcome": "used", "session": "s1"})["result"]["structuredContent"]
        self.assertTrue(r1["applied"])
        self.assertFalse(r1["upgraded"])
        self.assertEqual((r1["used_count"], r1["helped_count"], r1["failed_count"]), (1, 0, 0))

        # Upgrade 'used' -> 'helped' in same session: helped_count += 1, used_count stays 1!
        r2 = self._call("record_outcome", {"entry_id": proc["id"], "outcome": "helped", "session": "s1"})["result"]["structuredContent"]
        self.assertTrue(r2["applied"])
        self.assertTrue(r2["upgraded"])
        self.assertEqual((r2["used_count"], r2["helped_count"], r2["failed_count"]), (1, 1, 0))

        # Repeated helped or trying to flip helped -> failed in same session is deduplicated no-op
        r3 = self._call("record_outcome", {"entry_id": proc["id"], "outcome": "failed", "session": "s1"})["result"]["structuredContent"]
        self.assertFalse(r3["applied"])
        self.assertTrue(r3["deduplicated"])
        self.assertEqual(r3["previous_outcome"], "helped")
        self.assertEqual((r3["used_count"], r3["helped_count"], r3["failed_count"]), (1, 1, 0))

        # Session s2 fails cleanly; sessionless increments directly
        r4 = self._call("record_outcome", {"entry_id": proc["id"], "outcome": "failed", "session": "s2"})["result"]["structuredContent"]
        self.assertEqual((r4["used_count"], r4["helped_count"], r4["failed_count"]), (2, 1, 1))
        r5 = self._call("record_outcome", {"entry_id": proc["id"], "outcome": "used"})["result"]["structuredContent"]
        self.assertEqual((r5["used_count"], r5["helped_count"], r5["failed_count"]), (3, 1, 1))
        self.assertLessEqual(r5["helped_count"] + r5["failed_count"], r5["used_count"])

    def test_recall_procedures_utility_ranking_and_live_anchor_filter(self):
        p_low = store.propose_entry(
            self.root,
            {
                "kind": "procedure",
                "project": "proj",
                "text": "Fix alembic migration drift",
                "payload": _proc_payload("migration drift", ["inspect alembic head"]),
                "recorded_at": "2026-11-22T01:00:00.000000Z",
            },
        )
        p_high = store.propose_entry(
            self.root,
            {
                "kind": "procedure",
                "project": "proj",
                "text": "Fix alembic migration drift cleanly",
                "payload": _proc_payload("migration drift", ["stamp head and upgrade"]),
                "recorded_at": "2026-11-22T01:00:00.000000Z",
            },
        )
        p_anchored = store.propose_entry(
            self.root,
            {
                "kind": "procedure",
                "project": "proj",
                "text": "Run src/app.py migration drift smoke check",
                "payload": _proc_payload("migration drift", ["python src/app.py"]),
                "anchors": [{"repo_root": str(self.repo), "rel_path": "src/app.py", "anchor_kind": "file_blob"}],
                "recorded_at": "2026-11-22T01:00:00.000000Z",
            },
        )
        for p in (p_low, p_high, p_anchored):
            store.transition_state(self.root, p["id"], "confirmed", reviewer="owner")

        for s in ("u1", "u2"):
            store.record_outcome(self.root, p_low["id"], "failed", session=s)
        for s in ("h1", "h2", "h3"):
            store.record_outcome(self.root, p_high["id"], "helped", session=s)

        # Modify anchored file -> live check excludes p_anchored lock-free without mutating DB
        self.anchor_file.write_text("print('v2 changed')\n", encoding="utf-8")

        res = self._call("recall_procedures", {"query": "alembic migration", "project": "proj", "limit": 5})["result"]["structuredContent"]
        ids = [p["id"] for p in res["procedures"]]
        self.assertNotIn(p_anchored["id"], ids)
        self.assertEqual(ids, [p_high["id"], p_low["id"]])
        self.assertGreater(res["procedures"][0]["score"], res["procedures"][1]["score"])
        self.assertEqual(store.get_entry(self.root, p_anchored["id"])["state"], "confirmed")

        # <3-char query also matches cleanly
        short_res = self._call("recall_procedures", {"query": "p_", "project": "proj"})
        self.assertEqual(short_res["result"]["structuredContent"]["count"], 0)
        hit_ci = self._call("recall_procedures", {"query": "al", "project": "proj"})["result"]["structuredContent"]
        self.assertEqual([p["id"] for p in hit_ci["procedures"]], [p_high["id"], p_low["id"]])

    def test_search_filters_live_drift_o3_drafts_and_transcripts(self):
        # Seed confirmed, draft, stale, anchored-drifted confirmed, and transcripts.db
        conf = store.propose_entry(self.root, {"kind": "decision", "project": "proj", "text": "Use sqlite WAL mode", "why": "Fast concurrent reads"})
        drifted = store.propose_entry(
            self.root,
            {
                "kind": "fact",
                "project": "proj",
                "text": "WAL mode helper in src/app.py",
                "anchors": [{"repo_root": str(self.repo), "rel_path": "src/app.py", "anchor_kind": "file_blob"}],
            },
        )
        draft = store.propose_entry(self.root, {"kind": "todo", "project": "proj", "text": "Pending draft about WAL mode"})
        rej = store.propose_entry(self.root, {"kind": "fact", "project": "proj", "text": "Poisoned WAL mode note"})
        store.transition_state(self.root, conf["id"], "confirmed", reviewer="owner")
        store.transition_state(self.root, drifted["id"], "confirmed", reviewer="owner")
        store.transition_state(self.root, rej["id"], "rejected", reviewer="owner")
        self.anchor_file.write_text("print('changed')\n", encoding="utf-8")

        # Populate transcripts.db directly to verify include_transcripts separation
        con = sqlite3.connect(transcripts.transcripts_db_path(self.root), isolation_level=None)
        try:
            transcripts.ensure_transcripts_schema(con)
            con.execute(
                "INSERT INTO sessions(agent, session_id, project, title, captured_at, session_at, message_count, user_body, assistant_body, content_sha256) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    "codex",
                    "sess-tx-1",
                    "proj",
                    "WAL discussion",
                    "2026-11-22T02:00:00.000000Z",
                    "2026-11-22T01:55:00.000000Z",
                    2,
                    "Why choose WAL mode?",
                    "WAL mode gives lock-free reads.",
                    "deadbeef" * 8,
                ),
            )
        finally:
            con.close()

        default_search = self._call("search", {"query": "WAL", "project": "proj"})["result"]["structuredContent"]
        self.assertEqual([e["id"] for e in default_search["entries"]], [conf["id"]])
        self.assertEqual(default_search["transcript_count"], 0)
        self.assertEqual(default_search["transcripts"], [])

        with_tx = self._call(
            "search",
            {"query": "WAL", "project": "proj", "include_transcripts": True},
        )["result"]["structuredContent"]
        self.assertEqual([e["id"] for e in with_tx["entries"]], [conf["id"]])
        self.assertEqual(with_tx["transcript_count"], 1)
        self.assertEqual(with_tx["transcripts"][0]["session_id"], "sess-tx-1")

        # O3 review assistance: explicit states=['draft', 'stale'] surfaces draft without leaking confirmed/rejected
        review_q = self._call(
            "search",
            {"states": ["draft", "stale"], "project": "proj"},
        )["result"]["structuredContent"]
        self.assertEqual([e["id"] for e in review_q["entries"]], [draft["id"]])

        # Boolean/type strictness check
        self.assertTrue(
            self._call("search", {"query": "WAL", "include_transcripts": "false"})["result"]["isError"]
        )

    def test_stdio_cli_prov_mcp_and_parse_error(self):
        env = os.environ.copy()
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env["PYTHONPATH"] = str(REPO_ROOT)
        stdin_payload = "\n".join([
            "not valid json",
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-11-25"}}),
            json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
            json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "get_briefing", "arguments": {}}}),
        ]) + "\n"
        proc = subprocess.run(
            [sys.executable, "-m", "lydite.cli", "--root", str(self.root), "mcp", "--agent", "claude-code"],
            input=stdin_payload,
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=env,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        lines = [json.loads(ln) for ln in proc.stdout.splitlines() if ln.strip()]
        self.assertEqual(len(lines), 3)
        self.assertEqual(lines[0]["error"]["code"], -32700)
        self.assertEqual(lines[1]["result"]["protocolVersion"], "2025-11-25")
        self.assertIn("[Lydite] project=", lines[2]["result"]["structuredContent"]["text"])

    def test_adversarial_regression_contract_and_negative_cases(self):
        schema_by_tool = {t["name"]: t["outputSchema"] for t in mcp_server.TOOLS}

        # 1. Validate outputSchema across empty and populated calls
        empty_srv = mcp_server.MCPServer(root=self.base / "no_store_schema")
        for tool, args in (
            ("get_briefing", {}),
            ("search", {"query": "x"}),
            ("recall_procedures", {}),
        ):
            r = empty_srv.handle({"jsonrpc": "2.0", "id": 0, "method": "tools/call", "params": {"name": tool, "arguments": args}})
            self.assertEqual(r["id"], 0)
            _assert_matches_schema(self, r["result"]["structuredContent"], schema_by_tool[tool])

        # 2. id=0, notifications without id (including ping/tools/list/initialize), unhashable name, bad params
        self.assertEqual(self.server.handle({"jsonrpc": "2.0", "id": 0, "method": "ping"}), {"jsonrpc": "2.0", "id": 0, "result": {}})
        self.assertIsNone(self.server.handle({"jsonrpc": "2.0", "method": "ping"}))
        self.assertIsNone(self.server.handle({"jsonrpc": "2.0", "method": "tools/list"}))
        self.assertIsNone(self.server.handle({"jsonrpc": "2.0", "method": "server/discover"}))
        self.assertIsNone(self.server.handle({"jsonrpc": "2.0", "method": "initialize", "params": {"protocolVersion": "2025-11-25"}}))

        for bad_name in (["search"], {"x": 1}, 123, ""):
            err = self.server.handle({"jsonrpc": "2.0", "id": 0, "method": "tools/call", "params": {"name": bad_name, "arguments": {}}})
            self.assertEqual(err["error"]["code"], -32602)

        self.assertEqual(self.server.handle({"jsonrpc": "2.0", "id": 7, "method": "ping", "params": []})["error"]["code"], -32602)
        self.assertTrue(self.server.handle({"jsonrpc": "2.0", "id": 8, "method": "tools/call", "params": {"name": "search", "arguments": "bad"}})["result"]["isError"])

        for bad_search in (
            {"states": {"draft": 1}},
            {"kinds": {"fact": 1}},
            {"origins": {"agent_inferred": 1}},
            {"limit": True},
            {"limit": 0},
            {"limit": 51},
        ):
            r = self._call("search", bad_search)
            self.assertTrue(r["result"]["isError"], f"Expected isError for {bad_search}")

        # 3. Falsy non-string types in entry proposals rejected instead of silently coerced
        for bad_prop in (
            {"kind": "fact", "project": "proj", "text": "Bad origin bool", "origin": False},
            {"kind": "fact", "project": "proj", "text": "Bad valid_from int", "valid_from": 0},
            {"kind": "fact", "project": "proj", "text": "Bad recorded_at bool", "recorded_at": False},
            {"kind": "fact", "project": "proj", "text": "Bad anchor kind", "anchors": [{"rel_path": "src/app.py", "anchor_kind": False}]},
        ):
            self.assertTrue(self._call("propose_entries", {"entries": [bad_prop]})["result"]["isError"])

        # 4. Control chars in _meta.agent, _meta.session, items[i].agent, and top-level req._meta
        self.assertTrue(self._call("propose_entries", {"entries": [{"kind": "fact", "project": "proj", "text": "Meta ctrl"}]}, meta={"agent": "\n"})["result"]["isError"])
        self.assertTrue(self._call("propose_entries", {"entries": [{"kind": "fact", "project": "proj", "text": "Meta sess"}]}, meta={"session": "\r\t"})["result"]["isError"])
        self.assertTrue(self._call("propose_entries", {"entries": [{"kind": "fact", "project": "proj", "text": "Item ctrl", "agent": "\n"}]})["result"]["isError"])

        top_meta_resp = self.server.handle({
            "jsonrpc": "2.0",
            "id": 22,
            "method": "tools/call",
            "params": {"name": "propose_entries", "arguments": {"entries": [{"kind": "fact", "project": "proj", "text": "Top meta entry"}]}},
            "_meta": {"agent": "claude-code", "session": "top-s1"},
        })
        top_eid = top_meta_resp["result"]["structuredContent"]["results"][0]["id"]
        _assert_matches_schema(self, top_meta_resp["result"]["structuredContent"], schema_by_tool["propose_entries"])
        top_entry = self._call("get_entry", {"id": top_eid})["result"]["structuredContent"]
        _assert_matches_schema(self, top_entry, schema_by_tool["get_entry"])
        self.assertEqual(top_entry["entry"]["sources"][0]["agent"], "claude-code")
        self.assertEqual(top_entry["entry"]["sources"][0]["session"], "top-s1")

        # 5. In-transaction rollback when item #2 fails _resolve_and_hash_anchor inside SQLite TX
        tx_fail = self._call(
            "propose_entries",
            {
                "entries": [
                    {"kind": "fact", "project": "proj", "text": "Atomic rollback anchor probe"},
                    {
                        "kind": "fact",
                        "project": "proj",
                        "text": "Missing anchor fails inside TX",
                        "origin": "tool_verified",
                        "anchors": [{"repo_root": str(self.repo), "rel_path": "src/does_not_exist.py", "anchor_kind": "file_blob"}],
                    },
                ]
            },
        )
        self.assertTrue(tx_fail["result"]["isError"])
        self.assertEqual(store.search_entries(self.root, "Atomic rollback anchor probe", states=["draft"]), [])

        # 6. MCP re-proposal invariants: rejected + tombstoned, confirmed non-mutation, superseded reopen + export/import
        rej = store.propose_entry(self.root, {"kind": "fact", "project": "proj", "text": "Blocked re-proposal"})
        store.transition_state(self.root, rej["id"], "rejected", reviewer="owner")
        re_rej = self._call("propose_entries", {"entries": [{"kind": "fact", "project": "proj", "text": "Blocked re-proposal"}]})
        self.assertEqual(re_rej["result"]["structuredContent"]["results"][0]["status"], "already_rejected")

        conf_anch = store.propose_entry(
            self.root,
            {
                "kind": "fact",
                "project": "proj",
                "text": "Confirmed immutable metadata",
                "origin": "tool_verified",
                "anchors": [{"repo_root": str(self.repo), "rel_path": "src/app.py", "anchor_kind": "file_blob"}],
            },
        )
        store.transition_state(self.root, conf_anch["id"], "confirmed", reviewer="owner")
        re_conf = self._call(
            "propose_entries",
            {"entries": [{"kind": "fact", "project": "proj", "text": "Confirmed immutable metadata", "origin": "external_doc", "ref": "new-src"}]},
        )["result"]["structuredContent"]
        self.assertEqual(re_conf["results"][0]["status"], "source_added")
        loaded_conf = store.get_entry(self.root, conf_anch["id"])
        self.assertEqual(loaded_conf["origin"], "tool_verified")
        self.assertEqual(len(loaded_conf["anchors"]), 1)
        self.assertEqual(len(loaded_conf["sources"]), 2)

        # record_outcome rejected on stale, superseded, and rejected entries
        stale_e = store.propose_entry(self.root, {"kind": "fact", "project": "proj", "text": "Stale entry outcome test"})
        store.transition_state(self.root, stale_e["id"], "confirmed", reviewer="owner")
        store.transition_state(self.root, stale_e["id"], "stale", stale_reason="anchor_changed")
        self.assertTrue(self._call("record_outcome", {"entry_id": stale_e["id"], "outcome": "helped"})["result"]["isError"])
        self.assertTrue(self._call("record_outcome", {"entry_id": rej["id"], "outcome": "used"})["result"]["isError"])

        sup_e = store.propose_entry(self.root, {"kind": "state", "name": "phase", "project": "proj", "text": "alpha-active"})
        store.transition_state(self.root, sup_e["id"], "confirmed", reviewer="owner")
        out_ok = self._call("record_outcome", {"entry_id": sup_e["id"], "outcome": "helped", "session": "o-1"})["result"]["structuredContent"]
        _assert_matches_schema(self, out_ok, schema_by_tool["record_outcome"])
        store.transition_state(self.root, sup_e["id"], "superseded")
        self.assertTrue(self._call("record_outcome", {"entry_id": sup_e["id"], "outcome": "used"})["result"]["isError"])

        # Reopen superseded state entry after record_outcome -> counters reset -> export/import stays lossless
        reopened = self._call("propose_entries", {"entries": [{"kind": "state", "name": "phase", "project": "proj", "text": "alpha-active"}]})["result"]["structuredContent"]
        self.assertEqual(reopened["results"][0]["status"], "reopened_draft")
        reopened_ent = store.get_entry(self.root, sup_e["id"])
        self.assertEqual((reopened_ent["used_count"], reopened_ent["helped_count"], reopened_ent["failed_count"]), (0, 0, 0))
        self.assertIsNone(reopened_ent["last_used_at"])
        exp_path = self.base / "roundtrip.jsonl"
        store.export_store(self.root, out_path=exp_path)
        dst = self.base / "reimported"
        store.init_store(dst)
        imp = store.import_store(dst, exp_path, run=True)
        self.assertEqual(imp["inserted"], store.import_store(self.base / "reimported2", exp_path, run=False)["inserted"])

        # serve() rejects JSON batch arrays with -32600 rather than slicing into -32700
        env = os.environ.copy()
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env["PYTHONPATH"] = str(REPO_ROOT)
        batch_proc = subprocess.run(
            [sys.executable, "-m", "lydite.cli", "--root", str(self.root), "mcp"],
            input=json.dumps([{"jsonrpc": "2.0", "id": 1, "method": "ping"}]) + "\n",
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=env,
        )
        self.assertEqual(batch_proc.returncode, 0)
        self.assertEqual(json.loads(batch_proc.stdout.strip())["error"]["code"], -32600)


if __name__ == "__main__":
    unittest.main(verbosity=2)
