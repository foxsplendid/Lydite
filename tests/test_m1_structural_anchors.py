#!/usr/bin/env python3
"""M1 structural anchor, evidence versioning, fast-path cache, and reconsolidation tests."""

from __future__ import annotations

import ast
import gzip
import io
import json
import sqlite3
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from lydite import anchors as ANC  # noqa: E402
from lydite import briefing, cli, gc, invalidation, mcp_server, review, skills_export, store, transcripts  # noqa: E402
from lydite import entry_schema as ES  # noqa: E402


class M1StructuralAnchorsTest(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.base = Path(self._td.name)
        self.home = self.base / "lyd_home"
        self.repo = self.base / "repo_m1"
        (self.repo / "src").mkdir(parents=True)

        self.py_file = self.repo / "src" / "pool.py"
        self.py_file.write_text(
            '"""Pool module."""\n\n'
            "class ConnectionPool:\n"
            '    """Manage worker connections."""\n'
            "    def acquire(self, timeout: float = 5.0) -> int:\n"
            '        """Acquire one slot."""\n'
            "        retries = 3\n"
            "        return retries\n\n"
            "    def release(self, slot: int) -> None:\n"
            "        _ = slot\n\n"
            "def helper_fn(x: int) -> int:\n"
            "    return x + 1\n",
            encoding="utf-8",
        )

        self.toml_file = self.repo / "pyproject.toml"
        self.toml_file.write_text(
            '[project]\nname = "demo"\nversion = "0.1.0"\n\n'
            '[tool.pool]\nmax_conns = 4\n"a.b" = { port = 8080 }\n'
            '[tool.pool.a]\nb = { port = 9090 }\n',
            encoding="utf-8",
        )

        self.json_file = self.repo / "config.json"
        self.json_file.write_text(
            json.dumps({"db": {"limit": 16, "api_secret": "super-sensitive-value"}, "other": 1}, indent=2) + "\n",
            encoding="utf-8",
        )

        self.yaml_file = self.repo / "settings.yaml"
        self.yaml_file.write_text(
            "# App settings\n"
            "server:\n"
            "  host: 127.0.0.1\n"
            "  port: 7070\n"
            "feature:\n"
            "  enabled: true\n",
            encoding="utf-8",
        )

        self.ts_file = self.repo / "src" / "client.ts"
        self.ts_file.write_text(
            "// Client transport\n"
            "export async function fetchBatch(limit: number): Promise<number> {\n"
            "  const step = 2;\n"
            "  return limit * step;\n"
            "}\n\n"
            "export function unrelatedHelper(): number {\n"
            "  return 42;\n"
            "}\n",
            encoding="utf-8",
        )

        store.init_store(self.home)
        store.register_project(self.home, "m1", self.repo, title="M1 Repo")

    def test_same_file_multi_symbol_coexistence_and_duplicate_rejection(self) -> None:
        with self.assertRaises(ES.EntryValidationError):
            store.propose_entry(
                self.home,
                {
                    "kind": "fact",
                    "project": "m1",
                    "origin": "tool_verified",
                    "text": "Duplicate anchor key in proposal",
                    "anchors": [
                        {"rel_path": "src/pool.py#ConnectionPool.acquire", "anchor_kind": "symbol_ast"},
                        {
                            "rel_path": "src/pool.py",
                            "anchor_kind": "symbol_ast",
                            "selector": ["ConnectionPool", "acquire"],
                        },
                    ],
                },
            )

        res = store.propose_entry(
            self.home,
            {
                "kind": "decision",
                "project": "m1",
                "origin": "tool_verified",
                "text": "Acquire and release slots symmetrically under max_conns cap",
                "anchors": [
                    {"rel_path": "src/pool.py#ConnectionPool.acquire", "anchor_kind": "symbol_ast"},
                    {"rel_path": "src/pool.py", "anchor_kind": "symbol_ast", "selector": "ConnectionPool.release"},
                    {"rel_path": "pyproject.toml", "anchor_kind": "config_key", "selector": ["tool", "pool", "max_conns"]},
                ],
            },
        )
        store.transition_state(self.home, res["id"], "confirmed")
        loaded = store.get_entry(self.home, res["id"])
        self.assertIsNotNone(loaded)
        assert loaded is not None
        self.assertEqual(len(loaded["anchors"]), 3)
        self.assertEqual(loaded["grounding_rev"], 1)
        selectors = [a["selector"] for a in loaded["anchors"]]
        self.assertIn(["ConnectionPool", "acquire"], selectors)
        self.assertIn(["ConnectionPool", "release"], selectors)
        self.assertIn(["tool", "pool", "max_conns"], selectors)

    def test_python_ast_benign_edit_body_drift_revalidate_history_and_contract_broken(self) -> None:
        p = store.propose_entry(
            self.home,
            {
                "kind": "fact",
                "project": "m1",
                "origin": "tool_verified",
                "text": "ConnectionPool.acquire accepts timeout float and returns retry count",
                "anchors": [{"rel_path": "src/pool.py#ConnectionPool.acquire", "anchor_kind": "symbol_ast"}],
            },
            agent="codex",
            session="sess_stage1",
        )
        review.apply_review_actions(self.home, confirm=[p["id"]])
        rev1_body = store.get_entry(self.home, p["id"])["anchors"][0]["body_hash"]

        # Seed transcripts.db with Stage-1 raw session mentioning ConnectionPool.acquire
        tdb = transcripts.transcripts_db_path(self.home)
        con_t = sqlite3.connect(str(tdb))
        try:
            transcripts.ensure_transcripts_schema(con_t)
            con_t.execute(
                "INSERT INTO sessions(agent, session_id, project, title, captured_at, session_at, "
                "message_count, user_body, assistant_body, content_sha256) "
                "VALUES ('codex', 'sess_stage1', 'm1', 'Stage 1', '2026-12-09T00:00:00.000000Z', "
                "'2026-12-09T00:00:00.000000Z', 2, 'How does ConnectionPool.acquire work?', "
                "'ConnectionPool.acquire retries 3 times with timeout=5.0', 'abc123')"
            )
            con_t.commit()
        finally:
            con_t.close()

        # 1. Benign edits: comments, docstrings, and mutating unrelated helper_fn -> VALID (0% false drift)
        self.py_file.write_text(
            "# Added header comment\n"
            "class ConnectionPool:\n"
            '    """Updated class docstring."""\n'
            "    def acquire(self, timeout: float = 5.0) -> int:\n"
            '        """Updated method docstring that should not break AST body hash."""\n'
            "        # Extra inline comment\n"
            "        retries = 3\n"
            "        return retries\n\n"
            "    def release(self, slot: int) -> None:\n"
            "        _ = slot\n\n"
            "def helper_fn(x: int, scale: int = 10) -> int:\n"
            "    return (x + 99) * scale\n",
            encoding="utf-8",
        )
        self.assertEqual([h["id"] for h in store.search_entries(self.home, "ConnectionPool.acquire")], [p["id"]])
        self.assertEqual(invalidation.scan_and_mark_stale(self.home, run=False)["newly_stale"], [])

        # 2. Body drift: signature identical, internal body logic changes -> withheld from live read,
        # revalidate appends grounding_rev=2 while preserving grounding_rev=1!
        self.py_file.write_text(
            "class ConnectionPool:\n"
            "    def acquire(self, timeout: float = 5.0) -> int:\n"
            "        retries = 5\n"
            "        return retries\n\n"
            "    def release(self, slot: int) -> None:\n"
            "        _ = slot\n",
            encoding="utf-8",
        )
        self.assertEqual(store.search_entries(self.home, "ConnectionPool.acquire"), [])
        cues, suppressed_sess = store.collect_reconsolidation_cues_ro(self.home, "ConnectionPool.acquire", project="m1")
        self.assertEqual(len(cues), 1)
        self.assertEqual(cues[0]["anchor_diagnostics"][0]["verdict"], "BODY_DRIFT")
        self.assertIn("sess_stage1", suppressed_sess)

        invalidation.scan_and_mark_stale(self.home, run=True)
        self.assertEqual(store.get_entry(self.home, p["id"])["state"], "stale")
        review.apply_review_actions(self.home, revalidate=[p["id"]])

        after_rev2 = store.get_entry(self.home, p["id"])
        assert after_rev2 is not None
        self.assertEqual(after_rev2["state"], "confirmed")
        self.assertEqual(after_rev2["grounding_rev"], 2)
        self.assertEqual(len(after_rev2["anchor_history"]), 2)
        self.assertEqual(after_rev2["anchor_history"][0]["grounding_rev"], 1)
        self.assertEqual(after_rev2["anchor_history"][0]["body_hash"], rev1_body)
        self.assertEqual(after_rev2["anchor_history"][1]["grounding_rev"], 2)
        self.assertNotEqual(after_rev2["anchors"][0]["body_hash"], rev1_body)
        self.assertEqual([h["id"] for h in store.search_entries(self.home, "ConnectionPool.acquire")], [p["id"]])

        # 3. Contract broken: signature changes -> MCP search withholds stale entry, returns reconsolidation_cues,
        # AND blocks include_transcripts='auto' from echoing Stage-1 raw session!
        self.py_file.write_text(
            "class ConnectionPool:\n"
            "    async def acquire(self, timeout: float = 5.0, *, priority: int = 1) -> int:\n"
            "        return priority\n",
            encoding="utf-8",
        )
        srv = mcp_server.MCPServer(root=self.home, default_agent="codex")
        resp = srv.handle(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "search",
                    "arguments": {
                        "query": "What parameters does ConnectionPool.acquire accept?",
                        "project": "m1",
                        "include_transcripts": "auto",
                    },
                },
            }
        )
        assert resp is not None
        payload = resp["result"]["structuredContent"]
        self.assertEqual(payload["count"], 0)
        self.assertEqual(payload["transcript_count"], 0)
        self.assertEqual(len(payload["reconsolidation_cues"]), 1)
        diag = payload["reconsolidation_cues"][0]["anchor_diagnostics"][0]
        self.assertEqual(diag["verdict"], "CONTRACT_BROKEN")
        self.assertIn("params", diag["delta"]["changed_fields"])
        self.assertIn("kind", diag["delta"]["changed_fields"])

    def test_config_keys_dotted_disambiguation_privacy_and_yaml_abstention(self) -> None:
        # Distinguish ["tool", "pool", "a.b", "port"] (8080) from ["tool", "pool", "a", "b", "port"] (9090)
        e_dot = store.propose_entry(
            self.home,
            {
                "kind": "fact",
                "project": "m1",
                "origin": "tool_verified",
                "text": "Literal dotted table key a.b uses port 8080",
                "anchors": [
                    {
                        "rel_path": "pyproject.toml",
                        "anchor_kind": "config_key",
                        "selector": ["tool", "pool", "a.b", "port"],
                    }
                ],
            },
        )
        e_nest = store.propose_entry(
            self.home,
            {
                "kind": "fact",
                "project": "m1",
                "origin": "tool_verified",
                "text": "Nested table key a.b uses port 9090",
                "anchors": [
                    {
                        "rel_path": "pyproject.toml",
                        "anchor_kind": "config_key",
                        "selector": ["tool", "pool", "a", "b", "port"],
                    }
                ],
            },
        )
        e_sec = store.propose_entry(
            self.home,
            {
                "kind": "fact",
                "project": "m1",
                "origin": "tool_verified",
                "text": "Config secret rotation policy tracks db.api_secret key",
                "anchors": [
                    {"rel_path": "config.json", "anchor_kind": "config_key", "selector": ["db", "api_secret"]}
                ],
            },
        )
        e_yaml = store.propose_entry(
            self.home,
            {
                "kind": "fact",
                "project": "m1",
                "origin": "tool_verified",
                "text": "YAML server port is 7070",
                "anchors": [{"rel_path": "settings.yaml#server.port", "anchor_kind": "config_key"}],
            },
        )
        for item in (e_dot, e_nest, e_sec, e_yaml):
            review.apply_review_actions(self.home, confirm=[item["id"]])

        # Raw config secret value must NEVER be stored in signature_json
        sec_loaded = store.get_entry(self.home, e_sec["id"])
        assert sec_loaded is not None
        self.assertNotIn("super-sensitive-value", json.dumps(sec_loaded))

        # Mutate only nested [tool.pool.a] b.port -> e_dot stays VALID, e_nest breaks!
        self.toml_file.write_text(
            '[project]\nname = "demo"\nversion = "0.2.0"\n\n'
            '[tool.pool]\nmax_conns = 4\n"a.b" = { port = 8080 }\n'
            '[tool.pool.a]\nb = { port = 9999 }\n',
            encoding="utf-8",
        )
        hits = {h["id"] for h in store.search_entries(self.home, "uses port")}
        self.assertIn(e_dot["id"], hits)
        self.assertNotIn(e_nest["id"], hits)

        # Rewrite YAML using anchors/aliases (`&base` / `*base`) outside strict subset -> UNKNOWN:
        # Withheld from live current-belief search, NOT permanently marked stale by scan_and_mark_stale!
        self.yaml_file.write_text(
            "defaults: &base\n"
            "  port: 7070\n"
            "server:\n"
            "  <<: *base\n",
            encoding="utf-8",
        )
        self.assertEqual(store.search_entries(self.home, "YAML server port"), [])
        scan_res = invalidation.scan_and_mark_stale(self.home, run=True)
        stale_ids = {x["id"] for x in scan_res["newly_stale"]}
        self.assertNotIn(e_yaml["id"], stale_ids)
        self.assertEqual(store.get_entry(self.home, e_yaml["id"])["state"], "confirmed")

    def test_generic_symbol_sig_and_custom_plugin_registry(self) -> None:
        e_ts = store.propose_entry(
            self.home,
            {
                "kind": "fact",
                "project": "m1",
                "origin": "tool_verified",
                "text": "fetchBatch multiplies limit in client.ts",
                "anchors": [{"rel_path": "src/client.ts#fetchBatch", "anchor_kind": "symbol_sig"}],
            },
        )
        review.apply_review_actions(self.home, confirm=[e_ts["id"]])

        # Unrelated function & comment edit in client.ts -> stays VALID
        self.ts_file.write_text(
            "/* Updated header comment */\n"
            "export async function fetchBatch(limit: number): Promise<number> {\n"
            "  const step = 2;\n"
            "  return limit * step;\n"
            "}\n\n"
            "export function unrelatedHelper(): number {\n"
            "  return 999;\n"
            "}\n",
            encoding="utf-8",
        )
        self.assertEqual([h["id"] for h in store.search_entries(self.home, "fetchBatch")], [e_ts["id"]])

        # Add TS function overload (duplicate name) -> abstains as UNKNOWN
        self.ts_file.write_text(
            "export function fetchBatch(limit: number): Promise<number>;\n"
            "export async function fetchBatch(limit: number): Promise<number> {\n"
            "  return limit * 2;\n"
            "}\n",
            encoding="utf-8",
        )
        self.assertEqual(store.search_entries(self.home, "fetchBatch"), [])

        # Custom plugin registration & version-mismatch safety
        sql_file = self.repo / "schema.sql"
        sql_file.write_text("CREATE TABLE users (id INT PRIMARY KEY);\n", encoding="utf-8")

        class DummySqlTableAnalyzer:
            analyzer_id = "test_sql_table"
            analyzer_version = "1"

            def supports(self, rel_path: str, anchor_kind: str) -> bool:
                return anchor_kind == "symbol_sig" and rel_path.endswith(".sql")

            def parse(self, source: bytes, rel_path: str) -> ANC.ParsedFile:
                _ = rel_path
                fsha = ANC.compute_file_sha256(source)
                return ANC.ParsedFile(self.analyzer_id, self.analyzer_version, "ok", "", fsha, source.decode("utf-8"))

            def extract(self, parsed: ANC.ParsedFile, selector: tuple[str, ...]) -> ANC.SnapshotResult:
                name = selector[0]
                text = str(parsed.payload)
                marker = f"CREATE TABLE {name}"
                if marker not in text:
                    return ANC.SnapshotResult("missing", "table_missing", self.analyzer_id, self.analyzer_version, parsed.file_sha256)
                h = ANC._sha256_text(text.strip())
                return ANC.SnapshotResult("ok", "", self.analyzer_id, self.analyzer_version, parsed.file_sha256, h, h, '{"kind":"sql_table"}')

        ANC.register_structural_analyzer(DummySqlTableAnalyzer())
        self.addCleanup(lambda: ANC.unregister_structural_analyzer("test_sql_table"))

        e_sql = store.propose_entry(
            self.home,
            {
                "kind": "fact",
                "project": "m1",
                "origin": "tool_verified",
                "text": "SQL users table anchored via custom plugin",
                "anchors": [{"rel_path": "schema.sql#users", "anchor_kind": "symbol_sig"}],
            },
        )
        review.apply_review_actions(self.home, confirm=[e_sql["id"]])
        self.assertEqual([h["id"] for h in store.search_entries(self.home, "SQL users table")], [e_sql["id"]])

    def test_v010_legacy_migration_export_import_roundtrip_gc_and_parse_cache(self) -> None:
        # 1. Build an unmigrated v0.1.0 database manually and test ?mode=ro before migration
        v1_home = self.base / "v010_home"
        v1_home.mkdir(parents=True)
        v1_db = store.db_path(v1_home)
        con = sqlite3.connect(str(v1_db))
        try:
            con.execute("PRAGMA journal_mode = WAL")
            con.executescript(
                """
                CREATE TABLE meta (k TEXT PRIMARY KEY, v TEXT NOT NULL);
                INSERT INTO meta(k, v) VALUES ('schema_version', 'entry/1.0');
                CREATE TABLE projects (
                    project_id TEXT PRIMARY KEY,
                    title TEXT NOT NULL DEFAULT '',
                    repo_roots_json TEXT NOT NULL DEFAULT '[]',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE entries (
                    id TEXT PRIMARY KEY, kind TEXT NOT NULL, name TEXT NOT NULL DEFAULT '',
                    text TEXT NOT NULL, why TEXT NOT NULL DEFAULT '', project TEXT NOT NULL DEFAULT '',
                    state TEXT NOT NULL, origin TEXT NOT NULL, valid_from TEXT NOT NULL, valid_until TEXT,
                    recorded_at TEXT NOT NULL, event_time TEXT NOT NULL DEFAULT '', superseded_at TEXT,
                    reviewed_at TEXT NOT NULL DEFAULT '', reviewed_by TEXT NOT NULL DEFAULT '',
                    stale_reason TEXT NOT NULL DEFAULT '', payload_json TEXT,
                    used_count INTEGER NOT NULL DEFAULT 0, helped_count INTEGER NOT NULL DEFAULT 0,
                    failed_count INTEGER NOT NULL DEFAULT 0, last_used_at TEXT
                );
                CREATE TABLE entry_sources (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT, entry_id TEXT NOT NULL, agent TEXT NOT NULL,
                    session TEXT NOT NULL, ref TEXT NOT NULL DEFAULT '', origin TEXT NOT NULL,
                    proposed_at TEXT NOT NULL, content_sha256 TEXT NOT NULL, excerpt TEXT NOT NULL DEFAULT ''
                );
                CREATE TABLE entry_links (
                    from_id TEXT NOT NULL, to_id TEXT NOT NULL, rel_type TEXT NOT NULL, created_at TEXT NOT NULL,
                    PRIMARY KEY (from_id, to_id, rel_type)
                );
                CREATE TABLE entry_anchors (
                    entry_id TEXT NOT NULL, repo_root TEXT NOT NULL, rel_path TEXT NOT NULL,
                    anchor_kind TEXT NOT NULL, anchor_hash TEXT NOT NULL DEFAULT '',
                    commit_sha TEXT NOT NULL DEFAULT '', verified_at TEXT NOT NULL,
                    PRIMARY KEY (entry_id, repo_root, rel_path)
                );
                CREATE TABLE tombstones (
                    id TEXT PRIMARY KEY, kind TEXT NOT NULL, origin TEXT NOT NULL,
                    final_state TEXT NOT NULL, archived_at TEXT NOT NULL
                );
                CREATE TABLE outcome_events (
                    entry_id TEXT NOT NULL, session TEXT NOT NULL, outcome TEXT NOT NULL, recorded_at TEXT NOT NULL,
                    PRIMARY KEY (entry_id, session)
                );
                CREATE VIRTUAL TABLE entries_fts USING fts5(
                    entry_id UNINDEXED, name, text, why, payload_text, tokenize='trigram'
                );
                """
            )
            ts = "2026-12-01T00:00:00.000000Z"
            eid = ES.compute_entry_id("fact", "m1", "", "Legacy v0.1.0 anchored entry")
            bhash = store.compute_anchor_hash(self.py_file, "file_blob")
            con.execute(
                "INSERT INTO projects VALUES ('m1', 'M1', ?, ?, ?)",
                (json.dumps([self.repo.resolve().as_posix()]), ts, ts),
            )
            con.execute(
                "INSERT INTO entries(id, kind, name, text, project, state, origin, valid_from, recorded_at, reviewed_at, reviewed_by) "
                "VALUES (?, 'fact', '', 'Legacy v0.1.0 anchored entry', 'm1', 'confirmed', 'tool_verified', ?, ?, ?, 'owner')",
                (eid, ts, ts, ts),
            )
            con.execute(
                "INSERT INTO entries_fts(entry_id, name, text, why, payload_text) VALUES (?, '', 'Legacy v0.1.0 anchored entry', '', '')",
                (eid,),
            )
            con.execute(
                "INSERT INTO entry_anchors VALUES (?, ?, 'src/pool.py', 'file_blob', ?, '', ?)",
                (eid, self.repo.resolve().as_posix(), bhash, ts),
            )
            con.commit()
        finally:
            con.close()

        # Read-only operations work BEFORE migration
        b_ro = briefing.build_briefing(v1_home, project="m1")
        self.assertIn("Legacy v0.1.0 anchored entry", b_ro["text"])
        self.assertEqual([x["id"] for x in store.search_entries(v1_home, "Legacy v0.1.0")], [eid])

        # Migrate idempotently twice
        store.init_store(v1_home)
        store.init_store(v1_home)
        migrated = store.get_entry(v1_home, eid)
        assert migrated is not None
        self.assertEqual(migrated["grounding_rev"], 1)
        self.assertEqual(migrated["anchors"][0]["selector"], [])

        # 2. Multi-revision export/import byte-identical round-trip & GC archive history preservation
        e_hist = store.propose_entry(
            self.home,
            {
                "kind": "procedure",
                "project": "m1",
                "origin": "tool_verified",
                "text": "Run pool health verification routine",
                "payload": {
                    "trigger": "Before pool release",
                    "steps": ["Inspect ConnectionPool.acquire"],
                    "pitfalls": [],
                    "verification": "pytest tests/test_pool.py",
                },
                "anchors": [{"rel_path": "src/pool.py#ConnectionPool.acquire", "anchor_kind": "symbol_ast"}],
            },
        )
        review.apply_review_actions(self.home, confirm=[e_hist["id"]])
        # Export SKILL.md includes structural selector
        sk_dir = self.base / "exported_skill"
        sk_res = skills_export.export_skill(self.home, e_hist["id"], sk_dir)
        self.assertIn("src/pool.py#ConnectionPool.acquire", Path(sk_res["out_file"]).read_text(encoding="utf-8"))

        # Mutate body -> mark stale -> revalidate (creates grounding_rev=2)
        self.py_file.write_text(
            self.py_file.read_text(encoding="utf-8").replace("retries = 3", "retries = 7"),
            encoding="utf-8",
        )
        invalidation.scan_and_mark_stale(self.home, run=True)
        review.apply_review_actions(self.home, revalidate=[e_hist["id"]])

        exp1 = self.base / "v11_a.jsonl"
        exp2 = self.base / "v11_b.jsonl"
        dst_home = self.base / "dst_v11"
        store.export_store(self.home, out_path=exp1)
        store.import_store(dst_home, exp1, run=True)
        store.export_store(dst_home, out_path=exp2)
        self.assertEqual(exp1.read_bytes(), exp2.read_bytes())
        dst_ent = store.get_entry(dst_home, e_hist["id"])
        assert dst_ent is not None
        self.assertEqual(dst_ent["grounding_rev"], 2)
        self.assertEqual(len(dst_ent["anchor_history"]), 2)

        # Mark stale and GC archive at age_days=0 -> verify anchor_history is preserved in .jsonl.gz
        store.transition_state(dst_home, e_hist["id"], "superseded", timestamp="2020-01-01T00:00:00Z")
        gc_res = gc.run_gc(dst_home, age_days=1, now="2026-12-09T00:00:00Z", run=True)
        self.assertEqual(gc_res["archived"], 1)
        arch_files = list((dst_home / "archives").glob("*.jsonl.gz"))
        self.assertEqual(len(arch_files), 1)
        with gzip.open(arch_files[0], "rt", encoding="utf-8") as gz:
            arch_obj = json.loads(gz.readline())
        self.assertEqual(len(arch_obj["entry"]["anchor_history"]), 2)

        # 3. VerificationCache single-parse fast-path guarantee across 20 entries sharing src/pool.py
        for idx in range(20):
            ei = store.propose_entry(
                self.home,
                {
                    "kind": "fact",
                    "project": "m1",
                    "origin": "tool_verified",
                    "text": f"Shared file anchor entry #{idx}",
                    "anchors": [{"rel_path": "src/pool.py#ConnectionPool.release", "anchor_kind": "symbol_ast"}],
                },
            )
            review.apply_review_actions(self.home, confirm=[ei["id"]])

        # Unchanged file bytes -> file_sha256 fast-path hits 20/20 with ZERO ast.parse calls!
        with mock.patch("lydite.anchors.ast.parse", wraps=ast.parse) as m_parse:
            hits_fast = store.search_entries(self.home, "Shared file anchor", limit=25)
            self.assertEqual(len(hits_fast), 20)
            self.assertEqual(m_parse.call_count, 0)

        # Modify comment so file_sha256 changes -> ast.parse called AT MOST ONCE across all 20 anchors!
        self.py_file.write_text("# cache test comment\n" + self.py_file.read_text(encoding="utf-8"), encoding="utf-8")
        with mock.patch("lydite.anchors.ast.parse", wraps=ast.parse) as m_parse2:
            hits_parsed = store.search_entries(self.home, "Shared file anchor", limit=25)
            self.assertEqual(len(hits_parsed), 20)
            self.assertEqual(m_parse2.call_count, 1)

    def test_confirm_blocks_post_proposal_broken_anchor_and_future_valid_from_withheld(self) -> None:
        # Draft anchor breaks before owner runs `lyd review --confirm` -> confirm blocked cleanly
        d_break = store.propose_entry(
            self.home,
            {
                "kind": "fact",
                "project": "m1",
                "origin": "tool_verified",
                "text": "Draft anchored to helper_fn before deletion",
                "anchors": [{"rel_path": "src/pool.py#helper_fn", "anchor_kind": "symbol_ast"}],
            },
        )
        self.py_file.write_text(
            "class ConnectionPool:\n"
            "    def acquire(self, timeout: float = 5.0) -> int:\n"
            "        return 3\n",
            encoding="utf-8",
        )
        with self.assertRaises(review.ReviewError):
            review.apply_review_actions(self.home, confirm=[d_break["id"]])
        self.assertEqual(store.get_entry(self.home, d_break["id"])["state"], "draft")

        # Future `valid_from` entry is withheld on live read without being permanently marked stale
        fut = store.propose_entry(
            self.home,
            {
                "kind": "fact",
                "project": "m1",
                "origin": "user_stated",
                "text": "Future scheduled freeze rule",
                "valid_from": "2099-01-01T00:00:00Z",
            },
        )
        store.transition_state(self.home, fut["id"], "confirmed")
        self.assertEqual(store.search_entries(self.home, "Future scheduled freeze"), [])
        self.assertNotIn("Future scheduled freeze", briefing.build_briefing(self.home, project="m1")["text"])
        self.assertEqual(invalidation.scan_and_mark_stale(self.home, run=True)["newly_stale"], [])
        self.assertEqual(store.get_entry(self.home, fut["id"])["state"], "confirmed")

    def test_inline_return_types_line_breaks_and_symbol_rebinding(self) -> None:
        for ext, original, edited, verdict in (
            ("ts", 'export function paint(): {color: string} { return {color:"red"}; }',
             'export function paint(): {color: string} { return {color:"tan"}; }', "BODY_DRIFT"),
            ("tsx", 'function paint(): Promise<{color: string}> { return Promise.resolve({color:"red"}); }',
             'function paint(): Promise<{color: number}> { return Promise.resolve({color:1}); }', "CONTRACT_BROKEN"),
            ("js", 'function paint() { return "red"; }', 'function paint() { return\n "red"; }', "BODY_DRIFT"),
            ("py", 'def paint(): return "red"\n', 'def paint(): return "red"\npaint = lambda: "tan"\n', "UNKNOWN"),
        ):
            with self.subTest(ext=ext):
                target = self.repo / f"paint.{ext}"
                target.write_text(original, encoding="utf-8")
                claim = f"{target.name} returns red"
                entry = store.propose_entry(self.home, {
                    "kind": "fact", "project": "m1", "origin": "tool_verified", "text": claim,
                    "anchors": [{
                        "rel_path": target.name,
                        "anchor_kind": "symbol_ast" if ext == "py" else "symbol_sig",
                        "selector": "paint",
                    }],
                })
                store.transition_state(self.home, entry["id"], "confirmed")
                anchor = store.get_entry(self.home, entry["id"])["anchors"][0]
                if ext != "py":
                    self.assertEqual(anchor["analyzer_version"], "3")
                    old_anchor = {**anchor, "analyzer_version": "2"}
                    check = invalidation.verify_anchor_detailed(old_anchor, [str(self.repo)])
                    self.assertEqual((check["verdict"], check["reason"]), ("UNKNOWN", "analyzer_version_mismatch"))
                target.write_text(original + "\n", encoding="utf-8")
                self.assertEqual(invalidation.verify_anchor_detailed(anchor, [str(self.repo)])["verdict"], "VALID")
                self.assertIn(claim, briefing.build_briefing(self.home, project="m1")["text"])
                target.write_text(edited, encoding="utf-8")
                self.assertEqual(invalidation.verify_anchor_detailed(anchor, [str(self.repo)])["verdict"], verdict)
                self.assertNotIn(claim, briefing.build_briefing(self.home, project="m1")["text"])

    def test_keyof_object_tracks_function_body_and_ambiguous_type_continuations_abstain(self) -> None:
        source = 'export function paint(): keyof {red: 1, tan: 2} & string { return "red"; }'
        self.ts_file.write_text(source, encoding="utf-8")
        entry = store.propose_entry(self.home, {
            "kind": "fact", "project": "m1", "origin": "tool_verified", "text": "paint returns red",
            "anchors": [{"rel_path": "src/client.ts#paint", "anchor_kind": "symbol_sig"}],
        })
        store.transition_state(self.home, entry["id"], "confirmed")
        anchor = store.get_entry(self.home, entry["id"])["anchors"][0]
        self.ts_file.write_text(source.replace('"red"', '"tan"'), encoding="utf-8")
        self.assertEqual(invalidation.verify_anchor_detailed(anchor, [str(self.repo)])["verdict"], "BODY_DRIFT")
        self.assertNotIn("paint returns red", briefing.build_briefing(self.home, project="m1")["text"])
        for result_type in (
            "v is {a: 1} | string", "v is {a: 1} & object", "v is {a: 1}[]",
            "Promise<() => {a: 1}>", "Map<string, keyof typeof v extends string ? {a: 1} : never>",
        ):
            with self.subTest(result_type=result_type):
                code = f"export function paint(v: unknown): {result_type} {{ throw new Error(); }}"
                self.ts_file.write_text(code, encoding="utf-8")
                result = invalidation.verify_anchor_detailed(anchor, [str(self.repo)])
                self.assertEqual(result["verdict"], "UNKNOWN")

    def test_codex_m1_audit_regressions(self) -> None:
        # 1. GenericSymbolAnalyzer: exact string literal tracking ("red" -> "tan"), Go package/import, C extra '}'
        js_fp = self.repo / "src" / "theme.js"
        js_fp.write_text('function paint() { return "red"; }\n', encoding="utf-8")
        js_ent = store.propose_entry(
            self.home,
            {
                "kind": "fact",
                "project": "m1",
                "origin": "tool_verified",
                "text": "paint returns red theme color",
                "anchors": [{"rel_path": "src/theme.js", "anchor_kind": "symbol_sig", "selector": "paint"}],
            },
        )
        store.transition_state(self.home, js_ent["id"], "confirmed")
        js_fp.write_text('function paint() { return "tan"; }\n', encoding="utf-8")
        self.assertEqual(store.search_entries(self.home, "paint returns red"), [])

        ts_lit = self.repo / "src" / "palette.ts"
        ts_lit.write_text('export function setTone(mode: "red"): void {}\n', encoding="utf-8")
        s_red = ANC.extract_live_structural_snapshot(ts_lit, "src/palette.ts", "symbol_sig", ("setTone",))
        ts_lit.write_text('export function setTone(mode: "tan"): void {}\n', encoding="utf-8")
        s_tan = ANC.extract_live_structural_snapshot(ts_lit, "src/palette.ts", "symbol_sig", ("setTone",))
        self.assertNotEqual(s_red.sig_hash, s_tan.sig_hash)

        go_fp = self.repo / "src" / "main.go"
        go_fp.write_text(
            'package main\n\nimport "fmt"\n\nfunc Serve(port int) string {\n    return fmt.Sprintf(":%d", port)\n}\n',
            encoding="utf-8",
        )
        go_snap = ANC.extract_live_structural_snapshot(go_fp, "src/main.go", "symbol_sig", ("Serve",))
        self.assertEqual(go_snap.status, "ok")
        self.assertEqual(go_snap.analyzer_version, "2")

        c_fp = self.repo / "src" / "broken.c"
        c_fp.write_text("int ok_fn(void) { return 1; } }\n", encoding="utf-8")
        c_snap = ANC.extract_live_structural_snapshot(c_fp, "src/broken.c", "symbol_sig", ("ok_fn",))
        self.assertEqual(c_snap.status, "unknown")

        # 2. Python deep expression (1,500 terms) & invalid `break` outside loop & JSON unpaired surrogate
        deep_py = self.repo / "src" / "deep.py"
        deep_py.write_text("def valid_fn() -> int:\n    return 1\n", encoding="utf-8")
        deep_ent = store.propose_entry(
            self.home,
            {
                "kind": "fact",
                "project": "m1",
                "origin": "tool_verified",
                "text": "Deep expression resilience target",
                "anchors": [{"rel_path": "src/deep.py#valid_fn", "anchor_kind": "symbol_ast"}],
            },
        )
        store.transition_state(self.home, deep_ent["id"], "confirmed")
        unrelated = store.propose_entry(
            self.home,
            {"kind": "fact", "project": "m1", "origin": "user_stated", "text": "Unrelated resilient fact"},
        )
        store.transition_state(self.home, unrelated["id"], "confirmed")
        deep_py.write_text("def valid_fn() -> int:\n    return " + " + ".join(["1"] * 1500) + "\n", encoding="utf-8")
        # Querying unrelated entries must NOT raise RecursionError!
        self.assertEqual(len(store.search_entries(self.home, "Unrelated resilient fact")), 1)
        self.assertEqual(store.search_entries(self.home, "Deep expression resilience"), [])

        bad_break = self.repo / "src" / "bad_break.py"
        bad_break.write_text("def bogus():\n    break\n", encoding="utf-8")
        self.assertEqual(
            ANC.extract_live_structural_snapshot(bad_break, "src/bad_break.py", "symbol_ast", ("bogus",)).status,
            "unknown",
        )

        surr_json = self.repo / "surrogate.json"
        surr_json.write_text('{"k": "\\ud800"}\n', encoding="utf-8")
        self.assertEqual(
            ANC.extract_live_structural_snapshot(surr_json, "surrogate.json", "config_key", ("k",)).status,
            "unknown",
        )

        # 3. Strict YAML implicit scalar abstention (`0x10`, `'a' 'b'`)
        ambig_yaml = self.repo / "ambig.yaml"
        ambig_yaml.write_text("hex_val: 0x10\n", encoding="utf-8")
        self.assertEqual(
            ANC.extract_live_structural_snapshot(ambig_yaml, "ambig.yaml", "config_key", ("hex_val",)).status,
            "unknown",
        )
        ambig_yaml.write_text("bad_sq: 'foo' 'bar'\n", encoding="utf-8")
        self.assertEqual(
            ANC.extract_live_structural_snapshot(ambig_yaml, "ambig.yaml", "config_key", ("bad_sq",)).status,
            "unknown",
        )

        # 4. Superseded reopened WITHOUT anchors preserves append-only anchor_history & round-trips via export/import
        rev_ent = store.propose_entry(
            self.home,
            {
                "kind": "fact",
                "project": "m1",
                "origin": "tool_verified",
                "text": "History preservation across unanchored reopen",
                "anchors": [{"rel_path": "src/pool.py#ConnectionPool.acquire", "anchor_kind": "symbol_ast"}],
            },
        )
        store.transition_state(self.home, rev_ent["id"], "confirmed")
        store.transition_state(self.home, rev_ent["id"], "stale", stale_reason="anchor_changed")
        review.apply_review_actions(self.home, revalidate=[rev_ent["id"]])
        self.assertEqual(store.get_entry(self.home, rev_ent["id"])["grounding_rev"], 2)
        store.transition_state(self.home, rev_ent["id"], "superseded")

        reopened = store.propose_entry(
            self.home,
            {
                "kind": "fact",
                "project": "m1",
                "origin": "tool_verified",
                "text": "History preservation across unanchored reopen",
            },
        )
        self.assertEqual(reopened["status"], "reopened_draft")
        re_full = store.get_entry(self.home, rev_ent["id"])
        self.assertEqual(re_full["anchors"], [])
        self.assertEqual(re_full["grounding_rev"], 3)
        self.assertEqual([h["grounding_rev"] for h in re_full["anchor_history"]], [1, 2])

        exp_unanc = self.base / "export_unanc.jsonl"
        store.export_store(self.home, out_path=exp_unanc)
        home_unanc = self.base / "home_unanc"
        store.import_store(home_unanc, exp_unanc, run=True)
        imp_full = store.get_entry(home_unanc, rev_ent["id"])
        self.assertEqual(imp_full["anchors"], [])
        self.assertEqual(imp_full["grounding_rev"], 3)
        self.assertEqual([h["grounding_rev"] for h in imp_full["anchor_history"]], [1, 2])

        # Reopen again WITH anchors -> advances to rev 4 without reusing 1 or 2!
        review.apply_review_actions(self.home, confirm=[rev_ent["id"]])
        store.transition_state(self.home, rev_ent["id"], "superseded")
        store.propose_entry(
            self.home,
            {
                "kind": "fact",
                "project": "m1",
                "origin": "tool_verified",
                "text": "History preservation across unanchored reopen",
                "anchors": [{"rel_path": "src/pool.py#ConnectionPool.acquire", "anchor_kind": "symbol_ast"}],
            },
        )
        re_full4 = store.get_entry(self.home, rev_ent["id"])
        self.assertEqual(re_full4["grounding_rev"], 4)
        self.assertEqual([h["grounding_rev"] for h in re_full4["anchor_history"]], [1, 2, 4])

        # 5. MCP search: persisted `stale` session still excluded in auto fallback, and `kinds` filter blocks cue leak
        from lydite import queue as enqueue
        from lydite import transcripts

        tx_fp = self.base / "codex-stale-sess.jsonl"
        tx_fp.write_text(
            json.dumps(
                {
                    "type": "session_meta",
                    "timestamp": "2026-12-08T12:00:00Z",
                    "payload": {"session_id": "sess-persisted-stale", "cwd": str(self.repo)},
                }
            )
            + "\n"
            + json.dumps(
                {
                    "type": "event_msg",
                    "timestamp": "2026-12-08T12:00:01Z",
                    "payload": {
                        "type": "user_message",
                        "message": "What is the persisted stale token? Answer: ZXCV_OLD_999.",
                    },
                }
            )
            + "\n",
            encoding="utf-8",
        )
        ev = enqueue.read_event(
            json.dumps(
                {
                    "session_id": "sess-persisted-stale",
                    "transcript_path": str(tx_fp),
                    "cwd": str(self.repo),
                    "hook_event_name": "SessionEnd",
                }
            ),
            source_override="codex",
        )
        enqueue.enqueue(ev, root=self.home, respect_suppression=False)
        transcripts.capture_queue(self.home, run=True)

        def cli_auto_search() -> dict:
            output = io.StringIO()
            with redirect_stdout(output):
                rc = cli.main([
                    "--root", str(self.home), "search", "What is the persisted stale token?",
                    "--project", "m1", "--auto-transcripts", "--json",
                ])
            self.assertEqual(rc, 0)
            return json.loads(output.getvalue())

        self.assertIn("ZXCV_OLD_999", cli_auto_search()["transcripts"][0]["snippet"])

        p_fact = store.propose_entry(
            self.home,
            {
                "kind": "fact",
                "project": "m1",
                "name": "secret_fact_slot",
                "origin": "tool_verified",
                "text": "What is the persisted stale token? ZXCV_OLD_999",
                "anchors": [{"rel_path": "src/pool.py#ConnectionPool.acquire", "anchor_kind": "symbol_ast"}],
            },
            agent="codex",
            session="sess-persisted-stale",
        )
        store.transition_state(self.home, p_fact["id"], "confirmed")
        self.py_file.write_text(
            "class ConnectionPool:\n"
            "    def acquire(self, timeout: float, retries: int) -> int:\n"
            "        return retries\n",
            encoding="utf-8",
        )
        srv = mcp_server.MCPServer(root=self.home)
        # kinds=["decision"] must NOT leak suppressed `fact` cue!
        res_dec_only = srv._tool_search(
            {"query": "What is the persisted stale token?", "project": "m1", "kinds": ["decision"]},
            {},
        )
        self.assertNotIn("reconsolidation_cues", res_dec_only)
        live_cli = cli_auto_search()
        self.assertEqual(live_cli["transcripts"], [])
        self.assertEqual(live_cli["reconsolidation_cues"][0]["entry_id"], p_fact["id"])

        # Persist stale via scan_and_mark_stale(run=True) -> auto transcript fallback MUST STILL exclude sess-persisted-stale!
        invalidation.scan_and_mark_stale(self.home, project="m1", run=True)
        res_after_stale = srv._tool_search(
            {
                "query": "What is the persisted stale token?",
                "project": "m1",
                "include_transcripts": "auto",
            },
            {},
        )
        self.assertEqual(res_after_stale["count"], 0)
        self.assertEqual(res_after_stale["transcript_count"], 0)
        self.assertEqual(cli_auto_search()["transcripts"], [])

        # 6. Future `valid_from == recorded_at > now` suppresses parent, child, and grandchild
        t_future = "2099-05-01T00:00:00Z"
        f_parent = store.propose_entry(
            self.home,
            {
                "kind": "fact",
                "project": "m1",
                "origin": "user_stated",
                "text": "Future chain root fact",
                "recorded_at": t_future,
                "valid_from": t_future,
            },
        )
        store.transition_state(self.home, f_parent["id"], "confirmed")
        f_child = store.propose_entry(
            self.home,
            {
                "kind": "decision",
                "project": "m1",
                "origin": "user_stated",
                "text": "Future chain middle decision",
                "links": [{"rel_type": "depends_on", "to_id": f_parent["id"]}],
            },
        )
        store.transition_state(self.home, f_child["id"], "confirmed")
        f_grand = store.propose_entry(
            self.home,
            {
                "kind": "todo",
                "project": "m1",
                "origin": "user_stated",
                "text": "Future chain leaf todo",
                "links": [{"rel_type": "depends_on", "to_id": f_child["id"]}],
            },
        )
        store.transition_state(self.home, f_grand["id"], "confirmed")
        self.assertEqual(store.search_entries(self.home, "Future chain", project="m1"), [])

        # 7. Duplicate omitted vs explicit repo_root anchor rejected cleanly; 1 MiB bounded read retains 0 bytes
        with self.assertRaises(ES.EntryValidationError):
            store.propose_entry(
                self.home,
                {
                    "kind": "fact",
                    "project": "m1",
                    "origin": "tool_verified",
                    "text": "Duplicate anchor PK test",
                    "anchors": [
                        {"rel_path": "config.toml", "anchor_kind": "file_blob"},
                        {"repo_root": str(self.repo), "rel_path": "config.toml", "anchor_kind": "file_blob"},
                    ],
                },
            )
        huge_py = self.repo / "src" / "huge.py"
        huge_py.write_bytes(b"x = 1\n" * 200_000)  # > 1.1 MiB
        vcache = ANC.VerificationCache()
        snap_huge = ANC.extract_live_structural_snapshot(
            huge_py, "src/huge.py", "symbol_ast", ("x",), cache=vcache
        )
        self.assertEqual(snap_huge.status, "unknown")
        self.assertEqual(snap_huge.reason, "file_exceeds_size_cap")
        for _st, cached_bytes, _sha in vcache._structural_files.values():
            self.assertEqual(cached_bytes, b"")


if __name__ == "__main__":
    unittest.main(verbosity=2)
