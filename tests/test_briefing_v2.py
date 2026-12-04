#!/usr/bin/env python3
"""Tests for confirmed-only, lock-free Tier 1 briefing (`briefing.py` / `prov brief`, P2.3)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from lydite import briefing, store  # noqa: E402


class BriefingV2Test(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.base = Path(self._td.name)
        self.prov_home = self.base / "prov_home"
        self.repo = self.base / "repo_alpha"
        self.repo.mkdir(parents=True)
        (self.repo / "src").mkdir()
        self.app_file = self.repo / "src" / "app.py"
        self.app_file.write_text("v1\n", encoding="utf-8")

        store.init_store(self.prov_home)
        store.register_project(self.prov_home, "alpha", self.repo, title="Alpha")

    def test_confirmed_only_excludes_draft_stale_rejected_superseded_procedure_and_live_drift(self):
        st_old = store.propose_entry(
            self.prov_home,
            {"kind": "state", "project": "alpha", "name": "stage", "text": "OLD_STAGE_SECRET", "origin": "user_stated"},
        )
        store.transition_state(self.prov_home, st_old["id"], "confirmed")
        st_cur = store.propose_entry(
            self.prov_home,
            {"kind": "state", "project": "alpha", "name": "stage", "text": "阶段二实现中", "origin": "user_stated"},
        )
        store.transition_state(self.prov_home, st_cur["id"], "confirmed")

        dec = store.propose_entry(
            self.prov_home,
            {
                "kind": "decision",
                "project": "alpha",
                "text": "采用纯确认态简报",
                "why": "减少首屏噪声",
                "origin": "user_stated",
            },
        )
        store.transition_state(self.prov_home, dec["id"], "confirmed")

        todo = store.propose_entry(
            self.prov_home,
            {"kind": "todo", "project": "alpha", "text": "完成 Hook 延迟测试", "origin": "user_stated"},
        )
        store.transition_state(self.prov_home, todo["id"], "confirmed")

        pref_global = store.propose_entry(
            self.prov_home,
            {"kind": "preference", "project": "", "text": "交流使用中文，代码注释用英文", "origin": "user_stated"},
        )
        store.transition_state(self.prov_home, pref_global["id"], "confirmed")

        # Procedure must NEVER dump into Tier 1
        proc = store.propose_entry(
            self.prov_home,
            {
                "kind": "procedure",
                "project": "alpha",
                "text": "PROCEDURE_TITLE_SHOULD_HIDE",
                "payload": {
                    "trigger": "PROC_TRIGGER_SECRET",
                    "steps": ["PROC_STEP_SECRET"],
                    "verification": "Verify suite passes cleanly",
                },
            },
        )
        store.transition_state(self.prov_home, proc["id"], "confirmed")

        # Anchored confirmed entry that drifts in memory on disk edit
        anchored = store.propose_entry(
            self.prov_home,
            {
                "kind": "fact",
                "project": "alpha",
                "text": "DRIFTED_ANCHOR_SHOULD_HIDE",
                "origin": "tool_verified",
                "anchors": [{"rel_path": "src/app.py", "anchor_kind": "file_blob"}],
            },
        )
        store.transition_state(self.prov_home, anchored["id"], "confirmed")

        # Draft, rejected, DB stale entries must NEVER appear
        store.propose_entry(
            self.prov_home,
            {"kind": "fact", "project": "alpha", "text": "DRAFT_LEAK_TOKEN", "origin": "external_doc"},
        )
        rej = store.propose_entry(
            self.prov_home,
            {"kind": "fact", "project": "alpha", "text": "REJECTED_LEAK_TOKEN", "origin": "external_doc"},
        )
        store.transition_state(self.prov_home, rej["id"], "rejected")
        db_stale = store.propose_entry(
            self.prov_home,
            {"kind": "fact", "project": "alpha", "text": "DB_STALE_LEAK_TOKEN", "origin": "agent_inferred"},
        )
        store.transition_state(self.prov_home, db_stale["id"], "confirmed")
        store.transition_state(self.prov_home, db_stale["id"], "stale", stale_reason="expired")

        # Mutate anchored file without running `scan_and_mark_stale` -> Tier 1 detects drift in memory!
        self.app_file.write_text("modified_v2\n", encoding="utf-8")

        # Must run WITHOUT acquiring writer lock even while write_lock is held
        t_start = time.perf_counter()
        with store.write_lock(self.prov_home):
            res = briefing.build_briefing(self.prov_home, cwd=self.repo)
        elapsed_ms = (time.perf_counter() - t_start) * 1000.0
        self.assertLess(elapsed_ms, 100.0)

        text = res["text"]
        self.assertIn("project=alpha", text)
        self.assertIn("阶段二实现中", text)
        self.assertIn("采用纯确认态简报", text)
        self.assertIn("减少首屏噪声", text)
        self.assertIn("完成 Hook 延迟测试", text)
        self.assertIn("交流使用中文，代码注释用英文", text)
        self.assertIn("Tier 2 MCP:", text)

        for secret in (
            "OLD_STAGE_SECRET",
            "PROCEDURE_TITLE_SHOULD_HIDE",
            "PROC_TRIGGER_SECRET",
            "PROC_STEP_SECRET",
            "DRIFTED_ANCHOR_SHOULD_HIDE",
            "DRAFT_LEAK_TOKEN",
            "REJECTED_LEAK_TOKEN",
            "DB_STALE_LEAK_TOKEN",
        ):
            self.assertNotIn(secret, text)

        # DB row remains 'confirmed' on disk, while header reports stale=2 (1 DB stale + 1 live drifted)
        self.assertEqual(store.get_entry(self.prov_home, anchored["id"])["state"], "confirmed")
        self.assertEqual(res["counts"]["stale"], 2)
        self.assertEqual(res["counts"]["draft"], 1)

    def test_deterministic_trim_order_and_6000_char_cap(self):
        st = store.propose_entry(
            self.prov_home,
            {"kind": "state", "project": "alpha", "name": "milestone", "text": "STATE_MUST_STAY", "origin": "user_stated"},
        )
        store.transition_state(self.prov_home, st["id"], "confirmed")

        for idx in range(10):
            t_ts = f"2026-11-22T00:0{idx}:00.000000Z"
            td = store.propose_entry(
                self.prov_home,
                {
                    "kind": "todo",
                    "project": "alpha",
                    "text": f"TODO_{idx}_" + ("T" * 180),
                    "origin": "user_stated",
                    "recorded_at": t_ts,
                },
            )
            store.transition_state(self.prov_home, td["id"], "confirmed", timestamp=t_ts)

        for idx in range(15):
            t_ts = f"2026-11-22T01:{idx:02d}:00.000000Z"
            dc = store.propose_entry(
                self.prov_home,
                {
                    "kind": "decision",
                    "project": "alpha",
                    "text": f"DECISION_{idx}_" + ("D" * 240),
                    "why": "W" * 120,
                    "origin": "user_stated",
                    "recorded_at": t_ts,
                },
            )
            store.transition_state(self.prov_home, dc["id"], "confirmed", timestamp=t_ts)

        for idx in range(15):
            t_ts = f"2026-11-22T02:{idx:02d}:00.000000Z"
            fc = store.propose_entry(
                self.prov_home,
                {
                    "kind": "fact",
                    "project": "alpha",
                    "text": f"FACT_{idx}_" + ("F" * 260),
                    "origin": "user_stated",
                    "recorded_at": t_ts,
                },
            )
            store.transition_state(self.prov_home, fc["id"], "confirmed", timestamp=t_ts)

        res = briefing.build_briefing(self.prov_home, cwd=self.repo)
        text = res["text"]
        self.assertLessEqual(len(text), briefing.HARD_CHAR_CAP)
        self.assertTrue(text.splitlines()[0].startswith("[Lydite] project=alpha"))
        self.assertIn("STATE_MUST_STAY", text)
        self.assertIn("Tier 2 MCP:", text)
        # All facts dropped first before dropping decisions/todos
        self.assertNotIn("FACT_0_", text)
        self.assertIn("TODO_9_", text)

    def test_unknown_cwd_fallback_uninitialized_store_and_hook_exit_zero(self):
        pref_global = store.propose_entry(
            self.prov_home,
            {"kind": "preference", "project": "", "text": "Global Chinese pref", "origin": "user_stated"},
        )
        store.transition_state(self.prov_home, pref_global["id"], "confirmed")
        local_fact = store.propose_entry(
            self.prov_home,
            {"kind": "fact", "project": "alpha", "text": "LOCAL_ALPHA_FACT", "origin": "user_stated"},
        )
        store.transition_state(self.prov_home, local_fact["id"], "confirmed")

        unknown_dir = self.base / "unregistered_cwd"
        unknown_dir.mkdir()
        env = dict(os.environ)
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONPATH"] = str(ROOT)
        env["LYDITE_HOME"] = str(self.prov_home)

        proc = subprocess.run(
            [sys.executable, "-m", "lydite.briefing"],
            input=json.dumps({"cwd": str(unknown_dir), "hook_event_name": "SessionStart"}),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("unregistered", proc.stdout.lower())
        self.assertIn("Global Chinese pref", proc.stdout)
        self.assertNotIn("LOCAL_ALPHA_FACT", proc.stdout)

        # Uninitialized LYDITE_HOME creates NO files and exits 0
        missing = self.base / "never_created_home"
        env["LYDITE_HOME"] = str(missing)
        proc_uninit = subprocess.run(
            [sys.executable, "-m", "lydite.briefing"],
            input="",
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        self.assertEqual(proc_uninit.returncode, 0)
        self.assertIn("Tier 2 MCP:", proc_uninit.stdout)
        self.assertFalse(missing.exists())

    def test_expired_state_pref_transitive_deps_corrupt_db_and_full_trim_tiers(self):
        # Expired confirmed state and global preference excluded & counted as stale
        exp_state = store.propose_entry(
            self.prov_home,
            {
                "kind": "state",
                "project": "alpha",
                "name": "expired_flag",
                "text": "EXPIRED_STATE_SHOULD_HIDE",
                "valid_from": "2020-01-01T00:00:00Z",
                "valid_until": "2021-01-01T00:00:00Z",
            },
        )
        store.transition_state(self.prov_home, exp_state["id"], "confirmed", timestamp="2020-06-01T00:00:00Z")
        exp_pref = store.propose_entry(
            self.prov_home,
            {
                "kind": "preference",
                "project": "",
                "text": "EXPIRED_GLOBAL_PREF_SHOULD_HIDE",
                "valid_from": "2020-01-01T00:00:00Z",
                "valid_until": "2021-01-01T00:00:00Z",
            },
        )
        store.transition_state(self.prov_home, exp_pref["id"], "confirmed", timestamp="2020-06-01T00:00:00Z")

        # Transitive P -> M -> C dependency drift excluded in memory over ?mode=ro
        p_root = store.propose_entry(
            self.prov_home,
            {
                "kind": "fact",
                "project": "alpha",
                "text": "TRANS_ROOT_SHOULD_HIDE",
                "origin": "tool_verified",
                "anchors": [{"rel_path": "src/app.py", "anchor_kind": "file_blob"}],
            },
        )
        m_mid = store.propose_entry(
            self.prov_home,
            {
                "kind": "decision",
                "project": "alpha",
                "text": "TRANS_MID_SHOULD_HIDE",
                "links": [{"to_id": p_root["id"], "rel_type": "depends_on"}],
            },
        )
        c_leaf = store.propose_entry(
            self.prov_home,
            {
                "kind": "todo",
                "project": "alpha",
                "text": "TRANS_LEAF_SHOULD_HIDE",
                "links": [{"to_id": m_mid["id"], "rel_type": "depends_on"}],
            },
        )
        for it in (p_root, m_mid, c_leaf):
            store.transition_state(self.prov_home, it["id"], "confirmed")
        self.app_file.write_text("mutated_transitive\n", encoding="utf-8")

        res_trans = briefing.build_briefing(self.prov_home, cwd=self.repo)
        for hidden in (
            "EXPIRED_STATE_SHOULD_HIDE",
            "EXPIRED_GLOBAL_PREF_SHOULD_HIDE",
            "TRANS_ROOT_SHOULD_HIDE",
            "TRANS_MID_SHOULD_HIDE",
            "TRANS_LEAF_SHOULD_HIDE",
        ):
            self.assertNotIn(hidden, res_trans["text"])
        self.assertGreaterEqual(res_trans["counts"]["stale"], 4)

        # Full trim order: drop decisions completely, then trim todo tail, keeping header/state/footer
        trim_home = self.base / "trim_home"
        trim_repo = self.base / "trim_repo"
        trim_repo.mkdir()
        store.init_store(trim_home)
        store.register_project(trim_home, "trimproj", trim_repo)
        st = store.propose_entry(
            trim_home,
            {"kind": "state", "project": "trimproj", "name": "phase", "text": "CORE_STATE_PINNED"},
        )
        store.transition_state(trim_home, st["id"], "confirmed")
        for idx in range(15):
            ts = f"2026-11-22T00:{idx:02d}:00.000000Z"
            td = store.propose_entry(
                trim_home,
                {"kind": "todo", "project": "trimproj", "text": f"TRIM_TODO_{idx:02d}_" + ("T" * 450), "recorded_at": ts},
            )
            store.transition_state(trim_home, td["id"], "confirmed", timestamp=ts)
        for idx in range(5):
            ts = f"2026-11-22T01:{idx:02d}:00.000000Z"
            dc = store.propose_entry(
                trim_home,
                {"kind": "decision", "project": "trimproj", "text": f"TRIM_DEC_{idx:02d}_" + ("D" * 300), "recorded_at": ts},
            )
            store.transition_state(trim_home, dc["id"], "confirmed", timestamp=ts)

        trim_res = briefing.build_briefing(trim_home, cwd=trim_repo)
        self.assertLessEqual(len(trim_res["text"]), briefing.HARD_CHAR_CAP)
        self.assertIn("CORE_STATE_PINNED", trim_res["text"])
        self.assertIn("Tier 2 MCP:", trim_res["text"])
        self.assertNotIn("TRIM_DEC_", trim_res["text"])
        self.assertIn("TRIM_TODO_14_", trim_res["text"])
        self.assertNotIn("TRIM_TODO_00_", trim_res["text"])

        # Extreme > 350 active states still preserves head states & footer under 6000 cap
        many_home = self.base / "many_states_home"
        store.init_store(many_home)
        store.register_project(many_home, "manyproj", trim_repo)
        con = store._connect_rw(store.db_path(many_home))
        try:
            con.execute("BEGIN IMMEDIATE")
            for idx in range(360):
                con.execute(
                    "INSERT INTO entries(id, kind, name, text, why, project, state, origin, "
                    "valid_from, recorded_at, reviewed_at, reviewed_by) VALUES "
                    "(?, 'state', ?, ?, '', 'manyproj', 'confirmed', 'user_stated', "
                    "'2026-11-22T00:00:00.000000Z', '2026-11-22T00:00:00.000000Z', "
                    "'2026-11-22T00:00:00.000000Z', 'owner')",
                    (f"e_{idx:012x}", f"k_{idx:03d}", f"State value {idx:03d}"),
                )
            con.execute("COMMIT")
        finally:
            con.close()
        many_res = briefing.build_briefing(many_home, cwd=trim_repo)
        self.assertLessEqual(len(many_res["text"]), briefing.HARD_CHAR_CAP)
        self.assertIn("k_000", many_res["text"])
        self.assertIn("more active states", many_res["text"])
        self.assertIn("Tier 2 MCP:", many_res["text"])

        # Corrupt DB degrades safely inside build_briefing() and CLI hook
        corrupt_home = self.base / "corrupt_brief_home"
        corrupt_home.mkdir()
        store.db_path(corrupt_home).write_bytes(b"")
        corrupt_res = briefing.build_briefing(corrupt_home, cwd=self.repo)
        self.assertTrue(corrupt_res["db_error"])
        self.assertLessEqual(corrupt_res["chars"], briefing.HARD_CHAR_CAP)
        self.assertIn("Tier 2 MCP:", corrupt_res["text"])

    def test_non_ascii_cwd_stdin_without_pythonioencoding_and_worktree(self):
        utf8_repo = self.base / "项目目录_Jörg"
        utf8_wt = self.base / "工作树_wt"
        utf8_repo.mkdir()
        git_env = dict(os.environ)
        git_env["PYTHONDONTWRITEBYTECODE"] = "1"
        git_env["PYTHONPATH"] = str(ROOT)
        git_env["LYDITE_HOME"] = str(self.prov_home)
        git_env.pop("PYTHONIOENCODING", None)

        for cmd in (
            ["git", "init"],
            ["git", "config", "user.email", "test@example.com"],
            ["git", "config", "user.name", "Tester"],
        ):
            self.assertEqual(subprocess.run(cmd, cwd=str(utf8_repo), env=git_env).returncode, 0)
        (utf8_repo / "f.txt").write_text("hi\n", encoding="utf-8")
        subprocess.run(["git", "add", "f.txt"], cwd=str(utf8_repo), env=git_env, check=True)
        subprocess.run(["git", "commit", "-m", "init"], cwd=str(utf8_repo), env=git_env, check=True)
        subprocess.run(
            ["git", "worktree", "add", str(utf8_wt), "-b", "feat/cjk-wt"],
            cwd=str(utf8_repo),
            env=git_env,
            check=True,
        )
        store.register_project(self.prov_home, "cjkproj", utf8_repo, title="CJK")
        c_fact = store.propose_entry(
            self.prov_home,
            {"kind": "fact", "project": "cjkproj", "text": "工作树中文路由正常"},
        )
        store.transition_state(self.prov_home, c_fact["id"], "confirmed")

        raw_stdin = json.dumps({"cwd": str(utf8_wt), "hook_event_name": "SessionStart"}, ensure_ascii=False).encode("utf-8")
        proc = subprocess.run(
            [sys.executable, "-m", "lydite.briefing"],
            input=raw_stdin,
            env=git_env,
            capture_output=True,
            text=False,
        )
        self.assertEqual(proc.returncode, 0)
        out = proc.stdout.decode("utf-8")
        self.assertIn("project=cjkproj", out)
        self.assertIn("工作树中文路由正常", out)



if __name__ == "__main__":
    unittest.main(verbosity=2)
