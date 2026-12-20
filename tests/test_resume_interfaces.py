"""CLI and MCP expose the same read-only, budgeted task resume."""

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from lydite import folding, mcp_server, store


class ResumeInterfacesTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "memory"
        self.repo = Path(tmp.name) / "repo"
        self.repo.mkdir()
        store.init_store(self.root)
        store.register_project(self.root, "demo", self.repo)

    def checkpoint(self):
        text = "The counter returned 17."
        (self.repo / "result.txt").write_text(text, encoding="utf-8")
        saved = folding.fold_context(self.root, {
            "project": "demo", "task_id": "probe", "fold_key": "first", "summary": "Read the counter.",
            "candidate_entries": [{
                "kind": "fact", "name": "readout", "origin": "tool_verified", "text": text,
                "anchors": [{"anchor_kind": "file_blob", "rel_path": "result.txt"}],
            }],
        })
        return saved["proposed_entries"][0]["id"], text

    def cli(self, *args):
        return subprocess.run(
            [sys.executable, "-BS", "-m", "lydite", "fold", "resume", "--root", str(self.root), *args],
            cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True,
        )

    def mcp(self, **args):
        server = mcp_server.MCPServer(root=self.root)
        return server.handle({
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "resume_task", "arguments": args},
        })["result"]

    def test_unique_task_same_text_and_structured_result(self):
        entry_id, text = self.checkpoint()
        with patch.object(store, "_connect_rw", side_effect=AssertionError("write")):
            response = self.mcp(project="demo")
        result = response["structuredContent"]
        self.assertEqual((result["status"], result["task_id"]), ("ready", "probe"))
        self.assertEqual((result["capacity"], result["max_tokens"]), (4, 600))
        self.assertEqual(result["retained_ids"], [entry_id])
        self.assertIn(text, result["text"])
        self.assertIn("draft", result["text"].lower())
        self.assertEqual(response["content"], [{"type": "text", "text": result["text"]}])
        for options in ([], ["--json"]):
            proc = self.cli("--project", "demo", *options)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            if options:
                self.assertEqual(json.loads(proc.stdout), result)
            else:
                self.assertEqual(proc.stdout, result["text"])

    def test_ambiguous_tasks_require_selection_and_respect_zero_capacity(self):
        entry_id, text = self.checkpoint()
        folding.fold_context(self.root, {
            "project": "demo", "task_id": "other", "fold_key": "second", "summary": "Another check.",
        })
        auto = self.mcp(project="demo")["structuredContent"]
        self.assertIsNone(auto["task_id"])
        self.assertEqual(auto["retained_ids"], [])
        self.assertNotIn(text, auto["text"])
        explicit = self.mcp(project="demo", task_id="probe")["structuredContent"]
        self.assertEqual(explicit["retained_ids"], [entry_id])
        limited = self.mcp(project="demo", task_id="probe", capacity=0, max_tokens=64)["structuredContent"]
        self.assertEqual(limited["retained_ids"], [])
        self.assertNotIn(text, limited["text"])
        self.assertLessEqual(limited["token_estimate"], 64)
        proc = self.cli("--project", "demo", "--task-id", "probe", "--capacity", "0", "--max-tokens", "64", "--json")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(json.loads(proc.stdout), limited)

    def test_invalid_arguments_and_missing_store_fail_without_initialization(self):
        self.assertTrue(self.mcp()["isError"])
        for args in (
            {"project": "unknown"}, {"capacity": False}, {"capacity": -1}, {"capacity": 21},
            {"max_tokens": True}, {"max_tokens": 63}, {"max_tokens": 4001}, {"task_id": None},
            {"query": "counter"}, {"now": "2000-01-01T00:00:00Z"}, {"retained_ids": []},
        ):
            with self.subTest(args=args):
                self.assertTrue(self.mcp(**{"project": "demo", **args})["isError"])
        self.root = self.repo / "not-created"
        self.assertTrue(self.mcp(project="demo")["isError"])
        self.assertEqual(self.cli("--project", "demo").returncode, 1)
        self.assertFalse(self.root.exists())
