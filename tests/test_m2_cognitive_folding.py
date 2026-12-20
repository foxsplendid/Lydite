#!/usr/bin/env python3
"""M2 cognitive context folding, immutable episodes, grounded dead-end unblocking, and ContinuationFrame tests."""

from __future__ import annotations

import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from lydite import briefing, cli, folding, invalidation, mcp_server, review, store, transcripts  # noqa: E402
from lydite import entry_schema as ES  # noqa: E402


class M2CognitiveFoldingTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.home = self.base / "lyd_home"
        self.repo = self.base / "repo"
        (self.repo / "src").mkdir(parents=True)
        self.py_file = self.repo / "src" / "pool.py"
        self.py_file.write_text(
            "class ConnectionPool:\n"
            "    \"\"\"Pool v1.\"\"\"\n"
            "    def acquire(self, timeout: float = 5.0) -> int:\n"
            "        \"\"\"Acquire slot.\"\"\"\n"
            "        if timeout <= 0:\n"
            "            raise ValueError('bad timeout')\n"
            "        return 1\n",
            encoding="utf-8",
        )
        self.toml_file = self.repo / "config.toml"
        self.toml_file.write_text(
            "[server]\n"
            "timeout = 30\n"
            "max_retries = 3\n",
            encoding="utf-8",
        )
        store.init_store(self.home)
        store.register_project(self.home, "m2", self.repo, title="M2 Folding Repo")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_idempotent_fold_redaction_crash_recovery_and_conflict(self) -> None:
        fake_secret = "sk-proj-" + ("A9b8C7d6" * 5)
        payload = {
            "fold_key": "fk-task1-step1",
            "project": "m2",
            "task_id": "task-1",
            "boundary_kind": "dead_end_abandoned",
            "summary": f"Tested zero-timeout fast path; hit ValueError with token {fake_secret}",
            "raw_episode": f"User: test acquire(0)\nTool output: ValueError('bad timeout') key={fake_secret}",
            "active_frontier": [
                "Inspect positive timeout retry branch in ConnectionPool.acquire",
                "Verify config.toml server.timeout propagation",
            ],
            "candidate_entries": [
                {
                    "kind": "fact",
                    "origin": "tool_verified",
                    "text": "ConnectionPool.acquire raises ValueError when timeout <= 0",
                    "anchors": [{"rel_path": "src/pool.py#ConnectionPool.acquire", "anchor_kind": "symbol_ast"}],
                }
            ],
            "dead_ends": [
                {
                    "hypothesis": "Pass timeout=0 to ConnectionPool.acquire for non-blocking poll",
                    "failure_evidence": "Raises ValueError('bad timeout') directly inside acquire()",
                    "anchors": [{"rel_path": "src/pool.py#ConnectionPool.acquire", "anchor_kind": "symbol_ast"}],
                }
            ],
        }

        res1 = folding.fold_context(
            self.home,
            payload,
            agent="codex",
            session="sess-fold-1",
            now="2026-12-08T10:00:00Z",
        )
        self.assertFalse(res1["idempotent_replay"])
        self.assertEqual(len(res1["proposed_entries"]), 1)
        self.assertEqual(res1["proposed_entries"][0]["state"], "draft")
        self.assertEqual(len(res1["dead_end_ids"]), 1)

        # Verify secret redaction in both `transcripts.db` (`episodes`) and `entries.db`
        ep = transcripts.get_episode_ro(self.home, res1["episode_id"])
        self.assertIsNotNone(ep)
        assert ep is not None
        self.assertNotIn(fake_secret, ep["raw_body"])
        self.assertNotIn(fake_secret, ep["summary"])
        self.assertNotIn(fake_secret, res1["continuation_frame"]["text"])

        # Tier 1 `lyd brief` stays strictly confirmed-only (unconfirmed folds/dead-ends never pollute global briefing!)
        br = briefing.build_briefing(self.home, project="m2")
        self.assertEqual(br["counts"]["confirmed"], 0)
        self.assertNotIn("Pass timeout=0", br["text"])

        # Retry exact same fold payload at a DIFFERENT wall-clock `now` -> strict idempotent replay!
        res_replay = folding.fold_context(
            self.home,
            payload,
            agent="codex",
            session="sess-fold-1",
            now="2026-12-08T10:05:00Z",
        )
        self.assertTrue(res_replay["idempotent_replay"])
        self.assertEqual(res_replay["payload_sha256"], res1["payload_sha256"])
        self.assertEqual(res_replay["episode_id"], res1["episode_id"])

        # Simulate partial crash recovery / missing transcripts.db healing on replay
        tdb = transcripts.transcripts_db_path(self.home)
        tdb.unlink()
        self.assertIsNone(transcripts.get_episode_ro(self.home, res1["episode_id"]))
        res_heal = folding.fold_context(self.home, payload, agent="codex", session="sess-fold-1")
        self.assertTrue(res_heal["idempotent_replay"])
        healed = transcripts.get_episode_ro(self.home, res1["episode_id"])
        self.assertEqual(json.loads(healed["anchor_snapshot_json"])["candidate_anchors"], [[]])
        replay_dump = self.base / "healed.jsonl"
        store.export_store(self.home, replay_dump)
        self.assertEqual(store.import_store(self.base / "recovered", replay_dump)["folds_to_insert"], 1)

        #Simulate crash AFTER episode persisted to transcripts.db BEFORE entries.db commit (new fold_key)
        ep2_id, ep2_sha = folding.compute_episode_id(
            "m2", "task-1", "subgoal_verified", "Pre-written episode", "Pre-written raw body"
        )
        transcripts.store_immutable_episode(
            self.home,
            episode_id=ep2_id,
            project="m2",
            task_id="task-1",
            agent="codex",
            session_id="sess-fold-1",
            boundary_kind="subgoal_verified",
            summary="Pre-written episode",
            raw_body="Pre-written raw body",
            content_sha256=ep2_sha,
            created_at="2026-12-08T10:06:00Z",
        )
        res_after_partial = folding.fold_context(
            self.home,
            {
                "fold_key": "fk-task1-step2",
                "project": "m2",
                "task_id": "task-1",
                "boundary_kind": "subgoal_verified",
                "summary": "Pre-written episode",
                "raw_episode": "Pre-written raw body",
                "active_frontier": ["Finalize timeout tests"],
            },
            agent="codex",
            session="sess-fold-1",
        )
        self.assertFalse(res_after_partial["idempotent_replay"])
        self.assertEqual(res_after_partial["episode_id"], ep2_id)

        # `prune_transcripts` must never delete immutable folded `episodes`
        transcripts.prune_transcripts(self.home, transcript_days=0, now="2099-01-01T00:00:00Z", run=True)
        self.assertIsNotNone(transcripts.get_episode_ro(self.home, res1["episode_id"]))
        self.assertIsNotNone(transcripts.get_episode_ro(self.home, ep2_id))

        # Re-using existing `fold_key` with mutated payload raises `FoldConflictError`
        mutated = dict(payload)
        mutated["summary"] = "Different summary under same fold_key"
        with self.assertRaises(folding.FoldConflictError):
            folding.fold_context(self.home, mutated)

    def test_import_cannot_pair_checkpoint_with_conflicting_interrupted_episode(self) -> None:
        payload = {
            "fold_key": "same-key", "project": "m2", "task_id": "initial", "summary": "First attempt",
            "dead_ends": [{"hypothesis": "Connect in 45s", "failure_evidence": "Timeout",
                           "anchors": [{"rel_path": "config.toml", "anchor_kind": "file_blob"}]}],
        }
        with mock.patch("lydite.folding.compute_dead_end_id", side_effect=RuntimeError("interrupted")):
            with self.assertRaisesRegex(RuntimeError, "interrupted"):
                folding.fold_context(self.home, payload)
        other = self.base / "other"
        store.init_store(other)
        store.register_project(other, "m2", self.repo)
        folding.fold_context(other, {**payload, "task_id": "other", "summary": "Different attempt"})
        dump = self.base / "other.jsonl"
        store.export_store(other, out_path=dump)
        for run in (False, True):
            with self.assertRaisesRegex(ES.EntryValidationError, "fold_episode"):
                store.import_store(self.home, dump, run=run)
        recovered = folding.fold_context(self.home, payload)
        self.assertEqual(transcripts.get_episode_ro(self.home, recovered["episode_id"])["task_id"], "initial")

    def test_interrupted_fold_preserves_original_candidates_and_new_key_resamples(self) -> None:
        anchors = [{"rel_path": "config.toml", "anchor_kind": "config_key", "selector": ["server", "timeout"]}]
        payload = {
            "fold_key": "first", "project": "m2", "task_id": "timeouts", "summary": "Connection failed",
            "candidate_entries": [{
                "kind": "fact", "origin": "tool_verified", "text": "Timeout is 30 seconds", "anchors": anchors,
            }],
            "dead_ends": [{"hypothesis": "Connect in 45s", "failure_evidence": "Timeout at 30s", "anchors": anchors}],
        }
        with mock.patch("lydite.folding.compute_dead_end_id", side_effect=RuntimeError("interrupted")):
            with self.assertRaisesRegex(RuntimeError, "interrupted"):
                folding.fold_context(self.home, payload, via_mcp=True)
        self.toml_file.write_text("[server]\ntimeout = 40\n", encoding="utf-8")
        with self.assertRaises(folding.FoldConflictError):
            folding.fold_context(self.home, {**payload, "candidate_entries": []}, via_mcp=True)

        first = folding.fold_context(self.home, payload, via_mcp=True)
        self.assertEqual(len(first["continuation_frame"]["retest_needed_dead_ends"]), 1)
        eid = first["proposed_entries"][0]["id"]
        anchor = store.get_entry(self.home, eid)["anchors"][0]
        self.assertEqual(invalidation.verify_anchor_detailed(anchor, [str(self.repo)])["verdict"], "CONTRACT_BROKEN")
        self.assertNotIn(eid, review.auto_verify_drafts(self.home, project="m2", run=True)["verified"])
        self.assertNotIn("Timeout is 30", briefing.build_briefing(self.home, project="m2")["text"])

        # Repeating the same experiment is a fresh observation, even with identical episode text.
        new_payload = {
            **payload, "fold_key": "second", "candidate_entries": [],
            "dead_ends": [{**payload["dead_ends"][0], "failure_evidence": "Timeout at 40s"}],
        }
        second = folding.fold_context(self.home, new_payload, via_mcp=True)
        self.assertNotEqual(first["episode_id"], second["episode_id"])
        self.assertEqual(second["continuation_frame"]["retest_needed_dead_ends"], [])
        self.assertEqual(second["continuation_frame"]["active_dead_ends"][0]["failure_evidence"], "Timeout at 40s")
        target = self.base / "recover.jsonl"
        store.export_store(self.home, out_path=target)
        restored = self.base / "restored"
        store.import_store(restored, target, run=True)
        for fold in (first, second):
            self.assertIsNotNone(transcripts.get_episode_ro(restored, fold["episode_id"]))
        self.assertTrue(folding.fold_context(restored, new_payload, via_mcp=True)["idempotent_replay"])
        self.assertEqual(store.get_entry(restored, eid)["anchors"], [anchor])

    def test_host_session_precedes_fold_body_and_preserves_quarantine(self) -> None:
        store.propose_entry(
            self.home, {"kind": "fact", "project": "m2", "origin": "external_doc", "text": "Imported claim"},
            agent="codex", session="quarantined",
        )
        srv = mcp_server.MCPServer(root=self.home, default_agent="codex")
        payload = {
            "fold_key": "metadata", "project": "m2", "task_id": "origin", "summary": "Check provenance",
            "session": "body-session",
            "candidate_entries": [{"kind": "fact", "text": "Session provenance", "session": "nested-session"}],
        }
        result = srv.handle({
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "fold_context", "_meta": {"session": "quarantined"}, "arguments": payload},
        })["result"]["structuredContent"]
        episode = transcripts.get_episode_ro(self.home, result["episode_id"])
        self.assertEqual(episode["session_id"], "quarantined")
        self.assertIn((episode["agent"], episode["session_id"]), transcripts.quarantined_sessions_ro(self.home))
        candidate = store.get_entry(self.home, result["proposed_entries"][0]["id"])
        self.assertEqual(candidate["sources"][0]["session"], "quarantined")
        direct = folding.fold_context(
            self.home, {**payload, "fold_key": "direct"}, via_mcp=True, agent="codex", session="quarantined"
        )
        self.assertEqual(transcripts.get_episode_ro(self.home, direct["episode_id"])["session_id"], "quarantined")
        fallback = srv._tool_fold_context({**payload, "fold_key": "fallback"}, {})
        self.assertEqual(transcripts.get_episode_ro(self.home, fallback["episode_id"])["session_id"], "body-session")

    def test_continuation_warns_on_contested_memory_and_bounds_mcp_text(self) -> None:
        fact = store.propose_entry(self.home, {
            "kind": "fact", "project": "m2", "text": "Timeout is 30 seconds", "origin": "user_stated",
        })
        store.transition_state(self.home, fact["id"], "confirmed")
        store.propose_entry(self.home, {
            "kind": "fact", "project": "m2", "text": "Timeout is 60 seconds", "origin": "agent_inferred",
            "links": [{"rel_type": "contradicts", "to_id": fact["id"]}],
        })
        text = folding.build_continuation_frame_ro(self.home, project="m2")["text"]
        self.assertIn("[contested] Timeout is 30 seconds", text)
        self.assertNotIn("Timeout is 60", text)

        srv = mcp_server.MCPServer(root=self.home)
        args = {
            "fold_key": "long", "task_id": "memory", "project": "m2", "summary": "Still investigating",
            "dead_ends": [
                {"hypothesis": f"Attempt {i}", "failure_evidence": "a" * 600, "anchors": [{"rel_path": "config.toml"}]}
                for i in range(10)
            ],
        }
        for name, params in (
            ("fold_context", args),
            ("get_continuation_frame", {"project": "m2", "task_id": "memory", "max_tokens": 64}),
        ):
            result = srv.handle({
                "jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": params},
            })["result"]
            data = result["structuredContent"]
            frame = data.get("continuation_frame", data)
            visible = result["content"][0]["text"]
            self.assertEqual(visible, frame["text"])
            self.assertEqual(folding.estimate_tokens(visible), frame["token_estimate"])
            self.assertLessEqual(folding.estimate_tokens(visible), params.get("max_tokens", 1200))

    def test_grounded_dead_end_auto_unblocking_and_task_lifecycle_isolation(self) -> None:
        res = folding.fold_context(
            self.home,
            {
                "fold_key": "fk-unblock-1",
                "project": "m2",
                "task_id": "task-pool",
                "boundary_kind": "dead_end_abandoned",
                "summary": "Non-blocking timeout=0 failed under v1 acquire()",
                "active_frontier": ["Try async acquire fallback"],
                "dead_ends": [
                    {
                        "hypothesis": "Use timeout=0 on ConnectionPool.acquire",
                        "failure_evidence": "ValueError('bad timeout') on <= 0 guard",
                        "anchors": [{"rel_path": "src/pool.py#ConnectionPool.acquire", "anchor_kind": "symbol_ast"}],
                    },
                    {
                        "hypothesis": "Assume server.timeout is 5s",
                        "failure_evidence": "config.toml sets server.timeout = 30",
                        "anchors": [
                            {
                                "rel_path": "config.toml",
                                "anchor_kind": "config_key",
                                "selector": ["server", "timeout"],
                            }
                        ],
                    },
                ],
            },
        )
        frame1 = res["continuation_frame"]
        self.assertEqual(len(frame1["active_dead_ends"]), 2)
        self.assertEqual(len(frame1["retest_needed_dead_ends"]), 0)
        self.assertIn("Avoid Active Dead-Ends", frame1["text"])

        # Benign comment & docstring edit on `src/pool.py` -> dead-end stays ACTIVE (not falsely unblocked!)
        self.py_file.write_text(
            "# top-level comment\n"
            "class ConnectionPool:\n"
            "    \"\"\"Updated pool docstring.\"\"\"\n"
            "    def acquire(self, timeout: float = 5.0) -> int:\n"
            "        \"\"\"Updated method docstring.\"\"\"\n"
            "        if timeout <= 0:\n"
            "            raise ValueError('bad timeout')\n"
            "        return 1\n",
            encoding="utf-8",
        )
        frame_benign = folding.build_continuation_frame_ro(self.home, project="m2", task_id="task-pool")
        self.assertEqual(len(frame_benign["active_dead_ends"]), 2)
        self.assertEqual(len(frame_benign["retest_needed_dead_ends"]), 0)

        # Unrelated config key edit (`max_retries = 5`) -> `server.timeout` dead-end ALSO stays ACTIVE!
        self.toml_file.write_text(
            "[server]\n"
            "timeout = 30\n"
            "max_retries = 5\n",
            encoding="utf-8",
        )
        frame_unrel_cfg = folding.build_continuation_frame_ro(self.home, project="m2", task_id="task-pool")
        self.assertEqual(len(frame_unrel_cfg["active_dead_ends"]), 2)

        # Now developer fixes `ConnectionPool.acquire` to allow `timeout == 0` -> auto-unblocks to `RETEST_NEEDED`!
        self.py_file.write_text(
            "class ConnectionPool:\n"
            "    def acquire(self, timeout: float = 5.0) -> int:\n"
            "        if timeout < 0:\n"
            "            raise ValueError('negative timeout')\n"
            "        return 0 if timeout == 0 else 1\n",
            encoding="utf-8",
        )
        frame_fixed = folding.build_continuation_frame_ro(self.home, project="m2", task_id="task-pool")
        self.assertEqual(len(frame_fixed["active_dead_ends"]), 1)
        self.assertEqual(frame_fixed["active_dead_ends"][0]["hypothesis"], "Assume server.timeout is 5s")
        self.assertEqual(len(frame_fixed["retest_needed_dead_ends"]), 1)
        self.assertEqual(
            frame_fixed["retest_needed_dead_ends"][0]["hypothesis"],
            "Use timeout=0 on ConnectionPool.acquire",
        )
        self.assertEqual(frame_fixed["retest_needed_dead_ends"][0]["unblocked_by"][0]["verdict"], "BODY_DRIFT")
        self.assertIn("Retest Eligible", frame_fixed["text"])

        # Persist dead-end status transition via `sync_dead_ends`
        preview = folding.sync_dead_ends(self.home, project="m2", run=False)
        self.assertEqual(len(preview["transitions"]), 1)
        applied = folding.sync_dead_ends(self.home, project="m2", run=True)
        self.assertEqual(len(applied["transitions"]), 1)
        self.assertEqual(applied["transitions"][0]["to_status"], "RETEST_NEEDED")

        # Separate task `task-other` has zero cross-task dead-end pollution
        frame_other = folding.build_continuation_frame_ro(self.home, project="m2", task_id="task-other")
        self.assertEqual(frame_other["active_dead_ends"], [])
        self.assertEqual(frame_other["retest_needed_dead_ends"], [])

        # Resolve `task-pool` -> closed task no longer surfaces in project-wide frames, and blocks new folds on closed task_id
        resolved = folding.resolve_task_folds(self.home, project="m2", task_id="task-pool", status="RESOLVED")
        self.assertEqual(resolved["checkpoints_updated"], 1)
        self.assertEqual(resolved["dead_ends_updated"], 2)
        frame_proj_after = folding.build_continuation_frame_ro(self.home, project="m2")
        self.assertIsNone(frame_proj_after["checkpoint"])
        self.assertEqual(frame_proj_after["active_dead_ends"], [])
        self.assertEqual(frame_proj_after["retest_needed_dead_ends"], [])

        with self.assertRaises(folding.FoldConflictError):
            folding.fold_context(
                self.home,
                {
                    "fold_key": "fk-closed-task",
                    "project": "m2",
                    "task_id": "task-pool",
                    "summary": "Attempt to append to closed task",
                },
            )

    def test_token_budget_mcp_security_cli_and_lossless_export_import(self) -> None:
        # Seed 25 confirmed entries + rich CJK/code fold to stress-test <=1,200 and <=96 token caps
        for i in range(25):
            e = store.propose_entry(
                self.home,
                {
                    "kind": "decision" if i % 2 == 0 else "fact",
                    "project": "m2",
                    "origin": "user_stated",
                    "text": f"Architectural constraint #{i:02d}: keep connection shards deterministic ({'高信噪比结构状态' * 4})",
                },
            )
            store.transition_state(self.home, e["id"], "confirmed")

        srv = mcp_server.MCPServer(root=self.home)
        # MCP security: reject `origin='user_stated'` inside `candidate_entries` and reject unanchored `dead_ends`
        bad_user = srv.handle(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "fold_context",
                    "arguments": {
                        "fold_key": "fk-bad-1",
                        "project": "m2",
                        "task_id": "t-sec",
                        "summary": "Attempt user_stated laundering",
                        "candidate_entries": [{"kind": "fact", "origin": "user_stated", "text": "Forged owner claim"}],
                    },
                },
            }
        )
        self.assertTrue(bad_user["result"]["isError"])

        bad_unanchored_de = srv.handle(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "fold_context",
                    "arguments": {
                        "fold_key": "fk-bad-2",
                        "project": "m2",
                        "task_id": "t-sec",
                        "summary": "Attempt ungrounded dead-end",
                        "dead_ends": [{"hypothesis": "Fake blocker", "failure_evidence": "None", "anchors": []}],
                    },
                },
            }
        )
        self.assertTrue(bad_unanchored_de["result"]["isError"])

        # Valid MCP fold with 12 frontier items & dead-ends
        ok_resp = srv.handle(
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "fold_context",
                    "arguments": {
                        "fold_key": "fk-mcp-ok",
                        "project": "m2",
                        "task_id": "t-budget",
                        "boundary_kind": "budget_watermark",
                        "summary": "折叠长程调试上下文摘要 " + ("symbol_ast(arg1, arg2) -> dict[str, int]; " * 15),
                        "active_frontier": [f"Frontier step {idx}: verify shard[{idx}](); 校验边界条件" for idx in range(12)],
                        "candidate_entries": [
                            {
                                "kind": "fact",
                                "origin": "tool_verified",
                                "text": "Server timeout defaults to 30s in config.toml",
                                "anchors": [
                                    {
                                        "rel_path": "config.toml",
                                        "anchor_kind": "config_key",
                                        "selector": ["server", "timeout"],
                                    }
                                ],
                            }
                        ],
                        "dead_ends": [
                            {
                                "hypothesis": f"Dead-end hypothesis #{idx}: bypass pool lock[{idx}]",
                                "failure_evidence": "AssertionError: race condition detected under load",
                                "anchors": [
                                    {"rel_path": "src/pool.py#ConnectionPool.acquire", "anchor_kind": "symbol_ast"}
                                ],
                            }
                            for idx in range(6)
                        ],
                    },
                },
            }
        )
        self.assertFalse(ok_resp["result"].get("isError", False))
        sc = ok_resp["result"]["structuredContent"]
        self.assertLessEqual(sc["continuation_frame"]["token_estimate"], 1200)

        # Tight token budget (`max_tokens=96`) via MCP `get_continuation_frame`
        tight_resp = srv.handle(
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {
                    "name": "get_continuation_frame",
                    "arguments": {"project": "m2", "task_id": "t-budget", "max_tokens": 96},
                },
            }
        )
        tight_sc = tight_resp["result"]["structuredContent"]
        self.assertLessEqual(tight_sc["token_estimate"], 96)
        self.assertLessEqual(folding.estimate_tokens(tight_sc["text"]), 96)

        # CLI `lyd fold frame --json` & lossless `export_store` -> `import_store` round-trip
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli.main(["--root", str(self.home), "fold", "frame", "--project", "m2", "--task-id", "t-budget", "--json"])
        self.assertEqual(rc, 0)
        cli_frame = json.loads(buf.getvalue())
        self.assertEqual(cli_frame["checkpoint"]["fold_key"], "fk-mcp-ok")

        exp1 = self.base / "m2_export1.jsonl"
        store.export_store(self.home, out_path=exp1)
        home2 = self.base / "lyd_home2"
        dry = store.import_store(home2, exp1, run=False)
        self.assertEqual(dry["folds_to_insert"], 1)
        self.assertEqual(dry["dead_ends_to_insert"], 6)
        imp = store.import_store(home2, exp1, run=True)
        self.assertEqual(imp["folds_inserted"], 1)
        self.assertEqual(imp["dead_ends_inserted"], 6)

        exp2 = self.base / "m2_export2.jsonl"
        store.export_store(home2, out_path=exp2)
        self.assertEqual(exp1.read_text(encoding="utf-8"), exp2.read_text(encoding="utf-8"))

        # Conflicting `fold_key` payload_sha256 in partial merge import must be rejected cleanly
        tampered_lines = []
        for ln in exp1.read_text(encoding="utf-8").splitlines():
            rec = json.loads(ln)
            if rec.get("type") == "fold_checkpoint":
                rec["payload_sha256"] = "f" * 64
            tampered_lines.append(json.dumps(rec, ensure_ascii=False, sort_keys=True, separators=(",", ":")))
        tampered_fp = self.base / "m2_tampered.jsonl"
        tampered_fp.write_text("\n".join(tampered_lines) + "\n", encoding="utf-8")
        # A fresh destination has no live checkpoint to compare against. The immutable
        # episode must independently reject this changed checkpoint digest.
        with self.assertRaises(ES.EntryValidationError):
            store.import_store(self.base / "fresh", tampered_fp, run=False)
        with self.assertRaises(ES.EntryValidationError):
            store.import_store(home2, tampered_fp, run=False)

    def test_codex_m2_audit_regressions(self) -> None:
        # 1. Real macOS `/Users/<owner>/...` workspace anchor export -> import round-trip (High 5)
        real_lydite_root = ROOT.resolve()
        home_mac = self.base / "home_mac"
        store.init_store(home_mac)
        # Exercise the path round-trip against this checkout. The primary worktree
        # can be on a release that does not contain the anchored symbol.
        with mock.patch.object(store, "canonical_repo_root", return_value=real_lydite_root):
            store.register_project(home_mac, "lyd-self", real_lydite_root, title="Real Workspace Path Test")
        folding.fold_context(
            home_mac,
            {
                "fold_key": "fk-mac-real",
                "project": "lyd-self",
                "task_id": "t-mac",
                "summary": "Verify macOS /Users/... repo_root export and import round-trip",
                "dead_ends": [
                    {
                        "hypothesis": "Assume normalize_selector accepts empty structural list",
                        "failure_evidence": "EntryValidationError raised on empty list",
                        "anchors": [{"rel_path": "lydite/anchors.py#normalize_selector", "anchor_kind": "symbol_ast"}],
                    }
                ],
            },
        )
        mac_exp = self.base / "mac_export.jsonl"
        store.export_store(home_mac, out_path=mac_exp)
        home_mac_dst = self.base / "home_mac_dst"
        mac_dry = store.import_store(home_mac_dst, mac_exp, run=False)
        self.assertEqual(mac_dry["dead_ends_to_insert"], 1)
        self.assertEqual(mac_dry["episodes_to_insert"], 1)
        mac_imp = store.import_store(home_mac_dst, mac_exp, run=True)
        self.assertEqual(mac_imp["dead_ends_inserted"], 1)
        # Episode body is ALSO restored losslessly into `transcripts.db`!
        restored_frame = folding.build_continuation_frame_ro(home_mac_dst, project="lyd-self", task_id="t-mac")
        episode = transcripts.get_episode_ro(home_mac_dst, restored_frame["checkpoint"]["episode_id"])
        self.assertIsNotNone(episode)
        snapshot = json.loads(episode["anchor_snapshot_json"])
        (anchors,) = snapshot["dead_ends"].values()
        self.assertEqual(anchors[0]["repo_root"], real_lydite_root.as_posix())

        # 2. Fold candidate isolation from confirmed Tier 1 memory (`[contested]`, `entry_sources`, `origin` cascade) (High 1)
        conf_fact = store.propose_entry(
            self.home,
            {"kind": "fact", "project": "m2", "name": "core_timeout", "origin": "user_stated", "text": "Timeout is 30s"},
        )
        store.transition_state(self.home, conf_fact["id"], "confirmed")
        br_before = briefing.build_briefing(self.home, project="m2")

        # Retract/contradict links & `external_doc` origin in `fold_context` must be rejected upfront
        for bad_cand in (
            {
                "kind": "fact",
                "origin": "agent_inferred",
                "text": "Contradict confirmed timeout",
                "links": [{"rel_type": "contradicts", "to_id": conf_fact["id"]}],
            },
            {
                "kind": "fact",
                "origin": "external_doc",
                "text": "Timeout is 30s",
                "name": "core_timeout",
            },
        ):
            with self.assertRaises(ES.EntryValidationError):
                folding.fold_context(
                    self.home,
                    {
                        "fold_key": "fk-contest-attempt",
                        "project": "m2",
                        "task_id": "t-iso",
                        "summary": "Attempt Tier 1 interference",
                        "candidate_entries": [bad_cand],
                    },
                    via_mcp=True,
                )

        # Re-proposing exact same confirmed ID in fold returns `already_active` without adding untrusted source
        src_count_before = len(store.get_entry(self.home, conf_fact["id"])["sources"])
        iso_res = folding.fold_context(
            self.home,
            {
                "fold_key": "fk-same-conf-id",
                "project": "m2",
                "task_id": "t-iso",
                "summary": "Fold mentioning existing confirmed fact",
                "candidate_entries": [
                    {
                        "kind": "fact",
                        "name": "core_timeout",
                        "origin": "agent_inferred",
                        "text": "Timeout is 30s",
                        "excerpt": "Untrusted fold excerpt",
                    }
                ],
            },
            via_mcp=True,
        )
        self.assertEqual(iso_res["proposed_entries"][0]["status"], "already_active")
        self.assertEqual(len(store.get_entry(self.home, conf_fact["id"])["sources"]), src_count_before)
        br_after = briefing.build_briefing(self.home, project="m2")
        self.assertEqual(br_before["stable_prefix_hash"], br_after["stable_prefix_hash"])
        self.assertNotIn("[contested]", br_after["text"])

        # 3. Recognizable credentials in `fold_key`, `task_id`, `session`, or `agent` rejected (High 2)
        synth_key = "sk-ant-" + ("0123456789abcdef" * 2)
        for bad_kw in (
            {"fold_key": synth_key, "task_id": "t-clean"},
            {"fold_key": "fk-clean", "task_id": synth_key},
            {"fold_key": "fk-clean2", "task_id": "t-clean", "session": synth_key},
        ):
            with self.assertRaises(ES.EntryValidationError):
                folding.fold_context(
                    self.home,
                    {
                        "fold_key": bad_kw["fold_key"],
                        "project": "m2",
                        "task_id": bad_kw["task_id"],
                        "session": bad_kw.get("session", ""),
                        "summary": "Clean summary",
                    },
                )

        # 4. Rejected `max_tokens=63` or bad anchor leaves ZERO persistent state in either DB (Medium 2)
        with self.assertRaises(ES.EntryValidationError):
            folding.fold_context(
                self.home,
                {
                    "fold_key": "fk-bad-budget",
                    "project": "m2",
                    "task_id": "t-clean-abort",
                    "summary": "Should not commit when max_tokens=63",
                },
                max_tokens=63,
            )
        # Retrying `fk-bad-budget` with valid `max_tokens=64` must be a fresh write (`idempotent_replay=False`)!
        ok_budget = folding.fold_context(
            self.home,
            {
                "fold_key": "fk-bad-budget",
                "project": "m2",
                "task_id": "t-clean-abort",
                "summary": "Should not commit when max_tokens=63",
            },
            max_tokens=64,
        )
        self.assertFalse(ok_budget["idempotent_replay"])

        # 5. Crash replay after workspace fix reuses pre-crash anchor snapshot -> `RETEST_NEEDED`, NOT `ACTIVE`! (High 3)
        crash_payload = {
            "fold_key": "fk-crash-pre-fix",
            "project": "m2",
            "task_id": "t-crash",
            "boundary_kind": "dead_end_abandoned",
            "summary": "Crash right after episode persisted before code fix",
            "raw_episode": "Observed failure on v1 acquire()",
            "dead_ends": [
                {
                    "hypothesis": "Call acquire(0) on v1 implementation",
                    "failure_evidence": "Raises ValueError('bad timeout')",
                    "anchors": [{"rel_path": "src/pool.py#ConnectionPool.acquire", "anchor_kind": "symbol_ast"}],
                }
            ],
        }
        # Simulate Step A having written `episodes` with v1 anchor snapshot before a crash rolled back `entries.db`
        with mock.patch("lydite.folding.compute_dead_end_id", side_effect=RuntimeError("simulated crash before commit")):
            with self.assertRaises(RuntimeError):
                folding.fold_context(self.home, crash_payload)

        # Now developer fixes `src/pool.py` BEFORE retrying `fold_context`!
        self.py_file.write_text(
            "class ConnectionPool:\n"
            "    def acquire(self, timeout: float = 5.0) -> int:\n"
            "        return 0 if timeout <= 0 else 1\n",
            encoding="utf-8",
        )
        recovered = folding.fold_context(self.home, crash_payload)
        self.assertFalse(recovered["idempotent_replay"])
        # Because pre-crash v1 anchor snapshot was preserved in `episodes`, live evaluation immediately sees drift -> `RETEST_NEEDED`!
        self.assertEqual(len(recovered["continuation_frame"]["active_dead_ends"]), 0)
        self.assertEqual(len(recovered["continuation_frame"]["retest_needed_dead_ends"]), 1)

        # 6. `event_time='yesterday'` without `recorded_at` replays idempotently across UTC midnight (Medium 1)
        rel_payload = {
            "fold_key": "fk-rel-yesterday",
            "project": "m2",
            "task_id": "t-rel",
            "summary": "Relative event_time fold",
            "candidate_entries": [
                {
                    "kind": "fact",
                    "origin": "agent_inferred",
                    "text": "Observed transient spike yesterday",
                    "event_time": "yesterday",
                }
            ],
        }
        r_day1 = folding.fold_context(self.home, rel_payload, now="2026-12-08T23:59:00Z")
        r_day2 = folding.fold_context(self.home, rel_payload, now="2026-12-09T00:05:00Z")
        self.assertTrue(r_day2["idempotent_replay"])
        self.assertEqual(r_day1["payload_sha256"], r_day2["payload_sha256"])

        # 7. Temporary syntax error (`UNKNOWN`) pauses dead-end without `sync --run` persisting `RETEST_NEEDED` (Medium 5)
        folding.fold_context(
            self.home,
            {
                "fold_key": "fk-syntax-pause",
                "project": "m2",
                "task_id": "t-syntax",
                "summary": "Record dead-end before temporary syntax error",
                "dead_ends": [
                    {
                        "hypothesis": "Avoid acquire(-1)",
                        "failure_evidence": "Fails validation",
                        "anchors": [{"rel_path": "src/pool.py#ConnectionPool.acquire", "anchor_kind": "symbol_ast"}],
                    }
                ],
            },
        )
        self.py_file.write_text("class ConnectionPool:\n    def acquire(:\n", encoding="utf-8")
        fr_unk = folding.build_continuation_frame_ro(self.home, project="m2", task_id="t-syntax")
        self.assertEqual(len(fr_unk["active_dead_ends"]), 0)
        self.assertEqual(len(fr_unk["retest_needed_dead_ends"]), 0)
        self.assertEqual(len(fr_unk["unknown_dead_ends"]), 1)
        self.assertIn("Verification Paused", fr_unk["text"])
        sync_unk = folding.sync_dead_ends(self.home, project="m2", task_id="t-syntax", run=True)
        self.assertEqual(sync_unk["transitions"], [])

        # 8. Whitespace filter `task_id=' '` rejected (Low 1), and partial merge import cannot reopen closed task (High 4)
        with self.assertRaises(ES.EntryValidationError):
            folding.sync_dead_ends(self.home, project="m2", task_id="   ", run=True)

        active_exp = self.base / "before_resolve.jsonl"
        store.export_store(self.home, out_path=active_exp)
        folding.resolve_task_folds(self.home, project="m2", task_id="t-syntax", status="ARCHIVED")
        # Attempting to import an export where `t-syntax` had an ACTIVE checkpoint/dead-end (or tampered new fold_key) into live store where `t-syntax` is ARCHIVED must fail!
        reopen_lines = []
        for ln in active_exp.read_text(encoding="utf-8").splitlines():
            rec = json.loads(ln)
            if rec.get("type") == "fold_checkpoint" and rec.get("task_id") == "t-syntax":
                rec["fold_key"] = "fk-reopen-archived"
            reopen_lines.append(json.dumps(rec, ensure_ascii=False, sort_keys=True, separators=(",", ":")))
        reopen_fp = self.base / "reopen_archived.jsonl"
        reopen_fp.write_text("\n".join(reopen_lines) + "\n", encoding="utf-8")
        with self.assertRaises(ES.EntryValidationError):
            store.import_store(self.home, reopen_fp, run=False)


if __name__ == "__main__":
    unittest.main(verbosity=2)
