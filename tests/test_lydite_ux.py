# -*- coding: utf-8 -*-
"""Tests for Lydite UX commands: `setup`, `doctor`, `import-chat`, and `review -i`."""

from __future__ import annotations

import io
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

from lydite import cli, hooks, review, store, transcripts


class TestLyditeUX(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.base = Path(self._td.name)
        self.home = self.base / "lydite_home"
        self.repo = self.base / "repo_alpha"
        self.repo.mkdir(parents=True)
        (self.repo / "main.py").write_text("VALUE = 1\n", encoding="utf-8")
        store.init_store(self.home)
        store.register_project(self.home, "alpha", self.repo, title="Alpha")

    def test_setup_dry_run_install_backup_idempotency_and_uninstall(self) -> None:
        c_settings = self.base / "claude" / "settings.json"
        c_mcp = self.base / "claude" / ".claude.json"
        x_cfg = self.base / "codex" / "config.toml"
        c_settings.parent.mkdir(parents=True)
        x_cfg.parent.mkdir(parents=True)

        # Pre-populate existing user configs that must be preserved
        c_settings.write_text(
            json.dumps(
                {
                    "theme": "dark",
                    "hooks": {
                        "SessionStart": [{"hooks": [{"type": "command", "command": "echo custom-start"}]}]
                    },
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        c_mcp.write_text(
            json.dumps({"mcpServers": {"github": {"type": "stdio", "command": "gh-mcp"}}}, indent=2) + "\n",
            encoding="utf-8",
        )
        x_cfg.write_text('model = "gpt-5"\n', encoding="utf-8")

        # 1. Dry-run preview does not mutate files
        dry = hooks.setup_host(
            "all",
            run=False,
            root=self.home,
            claude_settings_path=c_settings,
            claude_mcp_path=c_mcp,
            codex_config_path=x_cfg,
        )
        self.assertTrue(dry["dry_run"])
        self.assertTrue(all(f["changed"] and not f["applied"] for f in dry["files"]))
        self.assertNotIn("lydite", c_mcp.read_text(encoding="utf-8"))
        self.assertFalse((self.base / "claude" / "settings.json.bak").exists())

        # 2. Apply (--run) creates *.bak backups, merges cleanly, and preserves custom entries
        applied = hooks.setup_host(
            "all",
            run=True,
            root=self.home,
            claude_settings_path=c_settings,
            claude_mcp_path=c_mcp,
            codex_config_path=x_cfg,
        )
        self.assertFalse(applied["dry_run"])
        self.assertTrue(all(f["applied"] for f in applied["files"]))
        self.assertTrue((self.base / "claude" / "settings.json.bak").is_file())
        self.assertTrue((self.base / "claude" / ".claude.json.bak").is_file())
        self.assertTrue((self.base / "codex" / "config.toml.bak").is_file())

        wiring = hooks.inspect_host_wiring(
            claude_settings_path=c_settings,
            claude_mcp_path=c_mcp,
            codex_config_path=x_cfg,
        )
        self.assertTrue(wiring["claude_code"]["hooks_configured"])
        self.assertTrue(wiring["claude_code"]["mcp_configured"])
        self.assertTrue(wiring["codex"]["hooks_configured"])
        self.assertTrue(wiring["codex"]["mcp_configured"])

        # Custom settings preserved
        s_doc = json.loads(c_settings.read_text(encoding="utf-8"))
        self.assertEqual(s_doc["theme"], "dark")
        self.assertEqual(len(s_doc["hooks"]["SessionStart"]), 2)
        m_doc = json.loads(c_mcp.read_text(encoding="utf-8"))
        self.assertIn("github", m_doc["mcpServers"])
        self.assertIn("lydite", m_doc["mcpServers"])
        self.assertIn('model = "gpt-5"', x_cfg.read_text(encoding="utf-8"))

        # 3. Second run is idempotent (changed=False)
        idem = hooks.setup_host(
            "all",
            run=True,
            root=self.home,
            claude_settings_path=c_settings,
            claude_mcp_path=c_mcp,
            codex_config_path=x_cfg,
        )
        self.assertTrue(all(not f["changed"] for f in idem["files"]))

        # 4. Uninstall strips only Lydite entries while keeping user settings
        rem = hooks.setup_host(
            "all",
            run=True,
            uninstall=True,
            root=self.home,
            claude_settings_path=c_settings,
            claude_mcp_path=c_mcp,
            codex_config_path=x_cfg,
        )
        self.assertEqual(rem["action"], "uninstall")
        wiring_after = hooks.inspect_host_wiring(
            claude_settings_path=c_settings,
            claude_mcp_path=c_mcp,
            codex_config_path=x_cfg,
        )
        self.assertFalse(wiring_after["claude_code"]["hooks_configured"])
        self.assertFalse(wiring_after["claude_code"]["mcp_configured"])
        self.assertFalse(wiring_after["codex"]["hooks_configured"])
        self.assertFalse(wiring_after["codex"]["mcp_configured"])
        self.assertIn("github", json.loads(c_mcp.read_text(encoding="utf-8"))["mcpServers"])
        self.assertEqual(x_cfg.read_text(encoding="utf-8"), 'model = "gpt-5"\n')

    def test_doctor_cli_json_and_text(self) -> None:
        env = dict(os.environ)
        env["PYTHONPATH"] = str(ROOT)
        proc = subprocess.run(
            [sys.executable, "-m", "lydite", "--root", str(self.home), "doctor", "--json"],
            cwd=str(self.repo),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=True,
        )
        doc = json.loads(proc.stdout)
        self.assertTrue(doc["fts5_trigram"])
        self.assertTrue(doc["db_exists"])
        self.assertEqual(doc["cwd_project"], "alpha")
        self.assertEqual(doc["projects"], 1)

    def test_import_chat_zip_redacts_and_populates_transcripts_db(self) -> None:
        zip_path = self.base / "lydite-chatgpt-20261205T000000Z.zip"
        fake_key = "sk-" + "proj-1234567890abcdefghij"
        chatgpt_conv = {
            "id": "conv-gpt-01",
            "title": "SQLite WAL Architecture",
            "update_time": 1764800000.0,
            "mapping": {
                "n1": {
                    "message": {
                        "author": {"role": "user"},
                        "create_time": 1764799900.0,
                        "content": {
                            "parts": [
                                f"My test key is {fake_key} and we chose WAL mode for needle_zip_chat."
                            ]
                        },
                    }
                },
                "n2": {
                    "message": {
                        "author": {"role": "assistant"},
                        "create_time": 1764799950.0,
                        "content": {"parts": ["Confirmed: SQLite WAL enables lock-free ?mode=ro readers."]},
                    }
                },
            },
        }
        claude_conv = {
            "uuid": "conv-claude-02",
            "name": "Anchor Invalidation Design",
            "updated_at": "2026-12-04T12:00:00Z",
            "chat_messages": [
                {"sender": "human", "text": "Contact alice@example.org about file_blob anchor hashing."},
                {"sender": "assistant", "text": "Use git-compatible LF-normalized SHA-1 blob digests."},
            ],
        }
        with zipfile.ZipFile(zip_path, "w") as zf:
            zf.writestr("01-sqlite-wal-conv-gpt-01.json", json.dumps(chatgpt_conv))
            zf.writestr("02-claude-design-conv-claude-02.json", json.dumps(claude_conv))

        out_buf = io.StringIO()
        old_stdout = sys.stdout
        try:
            sys.stdout = out_buf
            rc = cli.main(["--root", str(self.home), "import-chat", str(zip_path), "--project", "alpha", "--json"])
        finally:
            sys.stdout = old_stdout
        self.assertEqual(rc, 0)
        res = json.loads(out_buf.getvalue())
        self.assertEqual(res["imported"], 2)

        hits = transcripts.search_transcripts_ro(self.home, "needle_zip_chat", project="alpha")
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["session_id"], "conv-gpt-01")
        self.assertNotIn("sk-proj-", hits[0]["snippet"])

        tcon = sqlite3.connect(transcripts.transcripts_db_path(self.home))
        try:
            rows = dict(
                tcon.execute("SELECT session_id, user_body FROM sessions").fetchall()
            )
        finally:
            tcon.close()
        self.assertIn("[REDACTED:api-key]", rows["conv-gpt-01"])
        self.assertNotIn("sk-proj-", rows["conv-gpt-01"])
        self.assertIn("[REDACTED:email]", rows["conv-claude-02"])
        self.assertNotIn("alice@example.org", rows["conv-claude-02"])

    def test_interactive_review_confirm_reject_revalidate_and_quit(self) -> None:
        d1 = store.propose_entry(
            self.home,
            {"kind": "decision", "project": "alpha", "origin": "user_stated", "text": "Adopt Lydite CLI"},
        )
        d2 = store.propose_entry(
            self.home,
            {"kind": "fact", "project": "alpha", "origin": "agent_inferred", "text": "Speculative draft to reject"},
        )
        d3 = store.propose_entry(
            self.home,
            {
                "kind": "fact",
                "project": "alpha",
                "origin": "tool_verified",
                "text": "Anchored value in main.py",
                "anchors": [{"repo_root": str(self.repo), "rel_path": "main.py", "anchor_kind": "file_blob"}],
            },
        )
        store.transition_state(self.home, d3["id"], "confirmed")
        # Drift main.py and mark stale
        (self.repo / "main.py").write_text("VALUE = 2\n", encoding="utf-8")
        store.transition_state(self.home, d3["id"], "stale", stale_reason="anchor_changed")

        d4 = store.propose_entry(
            self.home,
            {"kind": "todo", "project": "alpha", "origin": "user_stated", "text": "Trailing item left untouched on quit"},
        )

        # Queue order: drafts sorted by recorded_at (d1, d2, d4), then stale (d3)
        # Let's confirm d1 ('y'), reject d2 ('n'), skip d4 ('s'), revalidate d3 ('v')!
        answers = iter(["y", "n", "s", "v"])
        buf = io.StringIO()
        summary = review.interactive_review(
            self.home,
            project="alpha",
            input_fn=lambda: next(answers),
            output=buf,
        )
        self.assertEqual(summary["confirmed"], [d1["id"]])
        self.assertEqual(summary["rejected"], [d2["id"]])
        self.assertEqual(summary["skipped"], [d4["id"]])
        self.assertEqual(summary["revalidated"], [d3["id"]])
        self.assertEqual(store.get_entry(self.home, d1["id"])["state"], "confirmed")
        self.assertEqual(store.get_entry(self.home, d2["id"])["state"], "rejected")
        self.assertEqual(store.get_entry(self.home, d3["id"])["state"], "confirmed")
        self.assertEqual(store.get_entry(self.home, d4["id"])["state"], "draft")


if __name__ == "__main__":
    unittest.main()
