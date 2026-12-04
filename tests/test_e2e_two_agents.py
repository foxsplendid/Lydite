# -*- coding: utf-8 -*-
"""Two-agent end-to-end subprocess workflow test (P3.4): Claude Code -> Review -> Codex -> Drift -> Skill & GC."""

from __future__ import annotations

import gzip
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from lydite import skills_export, store

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures" / "mcp"


def _fake_github_token() -> str:
    return "ghp_" + "AbCdEf0123456789GhIjKlMnOpQr"


class TestE2ETwoAgentsWorkflow(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.addCleanup(self.td.cleanup)
        self.base = Path(self.td.name)
        self.root = self.base / "store"
        self.repo = self.base / "repo"
        (self.repo / "src").mkdir(parents=True)
        self.service_py = self.repo / "src" / "service.py"
        self.service_py.write_text("def health():\n    return 'ok-v1'\n", encoding="utf-8")
        subprocess.run(["git", "init", "-q"], cwd=str(self.repo), check=True)

        self.env = os.environ.copy()
        self.env["LYDITE_HOME"] = str(self.root)
        self.env["PYTHONIOENCODING"] = "utf-8"
        self.env["PYTHONDONTWRITEBYTECODE"] = "1"
        self.env["PYTHONPATH"] = str(REPO_ROOT)

    def _run_prov(self, *args: str, cwd: Path | None = None, check: bool = True) -> subprocess.CompletedProcess:
        proc = subprocess.run(
            [sys.executable, "-m", "lydite.cli", "--root", str(self.root), *args],
            cwd=str(cwd or self.repo),
            env=self.env,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        if check and proc.returncode != 0:
            raise AssertionError(f"prov {args} failed ({proc.returncode}):\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}")
        return proc

    def _run_module(self, mod: str, *args: str, stdin: str = "", cwd: Path | None = None) -> subprocess.CompletedProcess:
        proc = subprocess.run(
            [sys.executable, "-m", mod, *args],
            cwd=str(cwd or self.repo),
            env=self.env,
            input=stdin,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        if proc.returncode != 0:
            raise AssertionError(f"{mod} {args} failed ({proc.returncode}): {proc.stderr}")
        return proc

    def _mcp_session(self, fixture_name: str, calls: list[tuple[str, dict]], *, agent_meta: str | None = None) -> list[dict]:
        doc = json.loads((FIXTURES_DIR / fixture_name).read_text(encoding="utf-8"))
        msgs = list(doc["requests"])
        next_id = 10
        for tool_name, arguments in calls:
            params: dict = {"name": tool_name, "arguments": arguments}
            if agent_meta:
                params["_meta"] = {"session": agent_meta}
            msgs.append({"jsonrpc": "2.0", "id": next_id, "method": "tools/call", "params": params})
            next_id += 1

        payload = "\n".join(json.dumps(m, ensure_ascii=False) for m in msgs) + "\n"
        proc = self._run_module("lydite.mcp_server", "--root", str(self.root), stdin=payload)
        resps = [json.loads(ln) for ln in proc.stdout.splitlines() if ln.strip()]
        # Requests with id >= 10 correspond 1:1 with calls
        return [r["result"] for r in resps if isinstance(r.get("id"), int) and r["id"] >= 10]

    def test_full_two_agent_handoff_lifecycle(self):
        # 1. Owner initializes store & registers repo
        init_proc = self._run_prov("init", "--id", "svc-demo", "--title", "Service Demo", "--path", str(self.repo), "--json")
        init_data = json.loads(init_proc.stdout)
        self.assertEqual(init_data["project_id"], "svc-demo")

        # 2. Claude Code session uses recorded P3.1 handshake, proposes 5 drafts, and ends two sessions
        secret_tok = _fake_github_token()
        cc_calls = [
            (
                "propose_entries",
                {
                    "entries": [
                        {"kind": "state", "name": "stage", "project": "svc-demo", "text": "integration-testing", "session": "cc-s1"},
                        {"kind": "decision", "project": "svc-demo", "text": "Use WAL mode for multi-agent sharing", "why": "Lock-free concurrent readers", "session": "cc-s1"},
                        {
                            "kind": "procedure",
                            "project": "svc-demo",
                            "text": "Run src/service.py health smoke check",
                            "why": "Catch broken health endpoint before merge",
                            "origin": "tool_verified",
                            "anchors": [{"repo_root": str(self.repo), "rel_path": "src/service.py", "anchor_kind": "file_blob"}],
                            "payload": {
                                "trigger": "Before merging changes to src/service.py",
                                "steps": ["Import service health helper", "Assert health() returns expected ok status"],
                                "pitfalls": ["Update anchor after changing health()"],
                                "verification": "python -m unittest passes health test",
                            },
                            "session": "cc-s1",
                        },
                        {
                            "kind": "fact",
                            "project": "svc-demo",
                            "text": "Pending external hint for later O3 review",
                            "origin": "external_doc",
                            "session": "cc-s1",
                        },
                        {
                            "kind": "fact",
                            "project": "svc-demo",
                            "text": "Unsafe shell shortcut candidate",
                            "origin": "external_doc",
                            "session": "cc-s1",
                        },
                    ]
                },
            )
        ]
        cc_results = self._mcp_session("claude_code_handshake.json", cc_calls)
        proposed = cc_results[0]["structuredContent"]["results"]
        self.assertEqual(len(proposed), 5)
        state_id, dec_id, proc_id, ext_draft_id, rej_id = [r["id"] for r in proposed]

        # Claude Code SessionEnd hooks enqueue cc-s1 (has proposals) and cc-s2 (zero proposals, contains secret)
        cc_log1 = self.base / "cc-s1.jsonl"
        cc_log1.write_text(
            json.dumps({"type": "user", "cwd": str(self.repo), "timestamp": "2026-11-22T04:00:00Z", "message": {"content": "Set up WAL service"}}) + "\n"
            + json.dumps({"type": "assistant", "cwd": str(self.repo), "timestamp": "2026-11-22T04:01:00Z", "message": {"content": "Proposed service state and procedure."}}) + "\n",
            encoding="utf-8",
        )
        cc_log2 = self.base / "cc-s2.jsonl"
        cc_log2.write_text(
            json.dumps({"type": "user", "cwd": str(self.repo), "timestamp": "2026-11-22T04:05:00Z", "message": {"content": f"Check fallback capture with UniqueFallbackNeedle token={secret_tok}"}}) + "\n"
            + json.dumps({"type": "assistant", "cwd": str(self.repo), "timestamp": "2026-11-22T04:06:00Z", "message": {"content": "Fallback transcript recorded cleanly."}}) + "\n",
            encoding="utf-8",
        )
        for sid, log_fp in (("cc-s1", cc_log1), ("cc-s2", cc_log2)):
            self._run_module(
                "lydite.queue",
                "--source",
                "claude-code",
                "--root",
                str(self.root),
                stdin=json.dumps({"session_id": sid, "transcript_path": str(log_fp), "cwd": str(self.repo), "hook_event_name": "SessionEnd"}),
            )

        # 3. `prov capture` & `prov sessions` drain queue, redact secret, list only unproposed cc-s2
        cap_out = json.loads(self._run_prov("capture", "--json").stdout)
        self.assertEqual(cap_out["captured"], 2)
        sess_out = json.loads(self._run_prov("sessions", "--json").stdout)
        self.assertEqual([s["session_id"] for s in sess_out["sessions"]], ["cc-s2"])
        st_out = json.loads(self._run_prov("status", "--json").stdout)
        self.assertEqual(st_out["captured_sessions"], 2)
        self.assertTrue(st_out["last_captured_at"])

        # 4. Codex Tier 1 SessionStart BEFORE owner review: drafts/rejected must be strictly isolated
        pre_brief = self._run_module(
            "lydite.briefing",
            "--root",
            str(self.root),
            stdin=json.dumps({"cwd": str(self.repo)}),
        ).stdout
        self.assertIn("confirmed=0 draft=5", pre_brief)
        self.assertNotIn("integration-testing", pre_brief)
        self.assertNotIn("Unsafe shell shortcut candidate", pre_brief)

        # 5. Owner runs `prov review`: sees [external] badge, confirms 3, rejects 1, leaves ext_draft pending
        rev_list = self._run_prov("review").stdout
        self.assertIn("[external]", rev_list)
        self._run_prov("review", "--confirm", state_id, "--confirm", dec_id, "--confirm", proc_id, "--reject", rej_id)

        # 6. Codex SessionStart & MCP session (using recorded 2025-06-18 codex-mcp-client handshake!)
        post_brief = self._run_module(
            "lydite.briefing",
            "--root",
            str(self.root),
            stdin=json.dumps({"cwd": str(self.repo)}),
        ).stdout
        self.assertIn("confirmed=3 draft=1 stale=0", post_brief)
        self.assertIn("integration-testing", post_brief)
        self.assertIn("Use WAL mode for multi-agent sharing", post_brief)
        self.assertNotIn("Assert health() returns expected ok status", post_brief)  # procedure steps stay out of Tier 1
        self.assertNotIn("Unsafe shell shortcut candidate", post_brief)

        cx_calls = [
            ("recall_procedures", {"query": "health smoke check", "project": "svc-demo"}),
            ("record_outcome", {"entry_id": proc_id, "outcome": "used", "session": "cx-s1"}),
            ("record_outcome", {"entry_id": proc_id, "outcome": "helped", "session": "cx-s1"}),
            ("search", {"query": "UniqueFallbackNeedle", "project": "svc-demo", "include_transcripts": True}),
            ("search", {"states": ["draft", "stale"], "project": "svc-demo"}),  # O3 review assistance
        ]
        cx_results = self._mcp_session("codex_handshake.json", cx_calls)
        recalled = cx_results[0]["structuredContent"]["procedures"]
        self.assertEqual([p["id"] for p in recalled], [proc_id])
        r_out = cx_results[2]["structuredContent"]
        self.assertTrue(r_out["upgraded"])
        self.assertEqual((r_out["used_count"], r_out["helped_count"]), (1, 1))
        tx_hits = cx_results[3]["structuredContent"]["transcripts"]
        self.assertEqual(len(tx_hits), 1)
        self.assertEqual(tx_hits[0]["session_id"], "cc-s2")
        self.assertNotIn(secret_tok, tx_hits[0]["snippet"])
        self.assertEqual([e["id"] for e in cx_results[4]["structuredContent"]["entries"]], [ext_draft_id])

        # 7. Anchored file mutates -> lock-free ?mode=ro Tier 1 & MCP recall immediately exclude drifted procedure
        self.service_py.write_text("def health():\n    return 'ok-v2'\n", encoding="utf-8")
        drift_brief = self._run_module(
            "lydite.briefing",
            "--root",
            str(self.root),
            stdin=json.dumps({"cwd": str(self.repo)}),
        ).stdout
        self.assertIn("confirmed=2 draft=1 stale=1", drift_brief)

        drift_recall = self._mcp_session(
            "codex_handshake.json",
            [("recall_procedures", {"query": "health smoke check", "project": "svc-demo"})],
        )[0]["structuredContent"]
        self.assertEqual(drift_recall["count"], 0)
        self.assertEqual(store.get_entry(self.root, proc_id)["state"], "confirmed")

        # 8. `prov maintain` persists stale -> owner revalidates -> `prov export-skill` succeeds
        maint_rep = json.loads(self._run_prov("maintain", "--json").stdout)
        self.assertEqual([x["id"] for x in maint_rep["invalidation"]["newly_stale"]], [proc_id])
        self._run_prov("review", "--revalidate", proc_id)

        skill_out = self.base / "exported" / "health-check"
        exp_res = json.loads(self._run_prov("export-skill", proc_id, "--out", str(skill_out), "--json").stdout)
        skill_md = Path(exp_res["out_file"]).read_text(encoding="utf-8")
        self.assertEqual(skills_export.validate_skill_markdown(skill_md, forbidden_paths=[str(self.repo)]), [])
        self.assertIn("src/service.py", skill_md)

        # 9. `prov gc --run --age-days 0` archives rejected entry -> Codex re-proposal returns already_rejected
        gc_res = json.loads(self._run_prov("gc", "--run", "--age-days", "0", "--json").stdout)
        self.assertEqual(gc_res["archived"], 1)
        with gzip.open(gc_res["archive_files"][0], "rt", encoding="utf-8") as gz:
            archived_ids = [json.loads(ln)["entry"]["id"] for ln in gz if ln.strip()]
        self.assertEqual(archived_ids, [rej_id])

        reprop = self._mcp_session(
            "codex_handshake.json",
            [
                (
                    "propose_entries",
                    {"entries": [{"kind": "fact", "project": "svc-demo", "text": "Unsafe shell shortcut candidate"}]},
                )
            ],
        )[0]["structuredContent"]
        self.assertEqual(reprop["results"][0]["status"], "already_rejected")


if __name__ == "__main__":
    unittest.main(verbosity=2)
