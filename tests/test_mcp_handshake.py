# -*- coding: utf-8 -*-
"""Verify sanitized MCP handshake fixtures recorded from Claude Code and Codex (P3.1 / O6)."""

from __future__ import annotations

import json
import re
import unittest
from pathlib import Path

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures" / "mcp"
_FORBIDDEN_PRIVATE = (
    re.compile(r"[A-Za-z]:\\\\?Users", re.IGNORECASE),
    re.compile(r"/home/[A-Za-z0-9._-]+"),
    re.compile(r"sk-ant-"),
    re.compile(r"ghp_"),
    re.compile(r"AKIA[0-9A-Z]{8,}"),
)


class TestRecordedMCPHandshakes(unittest.TestCase):
    EXPECTED = {
        "claude_code_handshake.json": ("claude-code", "claude-code", "2025-11-25"),
        "codex_handshake.json": ("codex", "codex-mcp-client", "2025-06-18"),
    }

    def test_fixtures_exist_parse_and_are_sanitized(self):
        for fname, (client, client_info_name, expected_pv) in self.EXPECTED.items():
            path = FIXTURES_DIR / fname
            self.assertTrue(path.is_file(), f"Missing fixture: {path}")
            raw = path.read_text(encoding="utf-8")
            for rx in _FORBIDDEN_PRIVATE:
                self.assertIsNone(rx.search(raw), f"Private/secret leak matched {rx.pattern} in {fname}")

            doc = json.loads(raw)
            self.assertTrue(doc["sanitized"])
            self.assertEqual(doc["client"], client)
            self.assertEqual(doc["transport"], "ndjson")
            reqs = doc["requests"]
            self.assertGreaterEqual(len(reqs), 3)

            init_req = reqs[0]
            self.assertEqual(init_req["jsonrpc"], "2.0")
            self.assertEqual(init_req["method"], "initialize")
            self.assertIn("id", init_req)
            self.assertEqual(init_req["params"]["protocolVersion"], expected_pv)
            self.assertEqual(init_req["params"]["clientInfo"]["name"], client_info_name)

            notif = reqs[1]
            self.assertEqual(notif["jsonrpc"], "2.0")
            self.assertEqual(notif["method"], "notifications/initialized")
            self.assertNotIn("id", notif)

            list_req = reqs[2]
            self.assertEqual(list_req["jsonrpc"], "2.0")
            self.assertEqual(list_req["method"], "tools/list")
            self.assertIn("id", list_req)


if __name__ == "__main__":
    unittest.main()
