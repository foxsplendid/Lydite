#!/usr/bin/env python3
"""Subprocess CLI tests for core `prov` commands (P1.4)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from lydite import store  # noqa: E402


def _run_cli(
    args: list[str],
    *,
    env: dict[str, str],
    cwd: Path,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "lydite.cli", *args],
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )


class ProvCliTest(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.base = Path(self._td.name)
        self.prov_home = self.base / "prov_home"
        self.cwd = self.base / "workspace"
        self.cwd.mkdir(parents=True)
        self.fake_local = self.base / "localappdata"

    def _env(self, *, set_prov_home: bool = True) -> dict[str, str]:
        env = dict(os.environ)
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONPATH"] = str(ROOT)
        env["LOCALAPPDATA"] = str(self.fake_local)
        env["XDG_DATA_HOME"] = str(self.fake_local)
        if set_prov_home:
            env["LYDITE_HOME"] = str(self.prov_home)
        else:
            env.pop("LYDITE_HOME", None)
        return env

    def test_readonly_commands_never_create_store_when_uninitialized(self):
        missing_root = self.base / "uninitialized_home"
        env = self._env(set_prov_home=False)
        env["LYDITE_HOME"] = str(missing_root)

        st = _run_cli(["status", "--json"], env=env, cwd=self.cwd)
        self.assertEqual(st.returncode, 0, st.stderr)
        payload = json.loads(st.stdout)
        self.assertFalse(payload["db_exists"])
        self.assertFalse(missing_root.exists())

        sh = _run_cli(["show", "e_000000000000"], env=env, cwd=self.cwd)
        self.assertNotEqual(sh.returncode, 0)
        self.assertIn("not found", sh.stderr.lower())
        self.assertFalse(missing_root.exists())

        sr = _run_cli(["search", "anything", "--json"], env=env, cwd=self.cwd)
        self.assertEqual(sr.returncode, 0, sr.stderr)
        self.assertEqual(json.loads(sr.stdout)["count"], 0)
        self.assertFalse(missing_root.exists())

    def test_git_worktree_init_resolves_canonical_common_repo_root(self):
        main_repo = self.base / "alpha-repo"
        wt_dir = self.base / "wt-alpha-feature"
        main_repo.mkdir(parents=True)
        git_env = self._env(set_prov_home=True)

        for cmd in (
            ["git", "init"],
            ["git", "config", "user.email", "test@example.com"],
            ["git", "config", "user.name", "Tester"],
        ):
            r = subprocess.run(cmd, cwd=str(main_repo), env=git_env, capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)

        (main_repo / "README.md").write_text("# Alpha\n", encoding="utf-8")
        r = subprocess.run(["git", "add", "README.md"], cwd=str(main_repo), env=git_env, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        r = subprocess.run(["git", "commit", "-m", "init"], cwd=str(main_repo), env=git_env, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        r = subprocess.run(
            ["git", "worktree", "add", str(wt_dir), "-b", "feat/wt"],
            cwd=str(main_repo),
            env=git_env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(r.returncode, 0, r.stderr)

        res_wt = _run_cli(["init", "--json"], env=git_env, cwd=wt_dir)
        self.assertEqual(res_wt.returncode, 0, res_wt.stderr)
        wt_data = json.loads(res_wt.stdout)

        res_main = _run_cli(["init", "--json"], env=git_env, cwd=main_repo)
        self.assertEqual(res_main.returncode, 0, res_main.stderr)
        main_data = json.loads(res_main.stdout)

        self.assertEqual(wt_data["project_id"], "alpha-repo")
        self.assertEqual(wt_data["repo_roots"], main_data["repo_roots"])
        self.assertEqual(len(wt_data["repo_roots"]), 1)
        self.assertEqual(
            store.normalize_path(wt_data["repo_roots"][0]),
            store.normalize_path(main_repo.resolve()),
        )
        self.assertEqual(store.resolve_project(self.prov_home, wt_dir), "alpha-repo")
        (wt_dir / "nested").mkdir()
        self.assertEqual(store.resolve_project(self.prov_home, wt_dir / "nested"), "alpha-repo")


    def test_cjk_search_show_status_and_bitemporal_as_of_ordering(self):
        env = self._env(set_prov_home=True)
        r_init = _run_cli(["init", "--id", "alpha", "--path", str(self.cwd)], env=env, cwd=self.cwd)
        self.assertEqual(r_init.returncode, 0, r_init.stderr)

        t1 = "2026-11-22T01:00:00.100000Z"
        t2 = "2026-11-22T01:00:00.200000Z"

        s1 = store.propose_entry(
            self.prov_home,
            {
                "kind": "state",
                "project": "alpha",
                "name": "milestone",
                "text": "完成数据库迁移设计",
                "origin": "user_stated",
                "valid_from": t1,
                "recorded_at": t1,
            },
        )
        store.transition_state(self.prov_home, s1["id"], "confirmed", timestamp=t1)

        s2 = store.propose_entry(
            self.prov_home,
            {
                "kind": "state",
                "project": "alpha",
                "name": "milestone",
                "text": "上线数据库迁移",
                "origin": "user_stated",
                "valid_from": t2,
                "recorded_at": t2,
            },
        )
        store.transition_state(self.prov_home, s2["id"], "confirmed", timestamp=t2)

        draft_e = store.propose_entry(
            self.prov_home,
            {"kind": "fact", "project": "alpha", "text": "未确认数据库迁移草案", "valid_from": t1},
        )
        rejected_e = store.propose_entry(
            self.prov_home,
            {"kind": "fact", "project": "alpha", "text": "已拒绝数据库迁移方案", "valid_from": t1},
        )
        store.transition_state(self.prov_home, rejected_e["id"], "rejected", timestamp=t1)

        # >= 3 chars CJK triggers FTS5 trigram
        r_fts = _run_cli(["search", "数据库迁移", "--json"], env=env, cwd=self.cwd)
        self.assertEqual(r_fts.returncode, 0, r_fts.stderr)
        fts_ids = [item["id"] for item in json.loads(r_fts.stdout)["results"]]
        self.assertEqual(fts_ids, [s2["id"]])

        # < 3 chars CJK triggers escaped LIKE fallback
        r_short = _run_cli(["search", "迁移", "--json"], env=env, cwd=self.cwd)
        self.assertEqual(r_short.returncode, 0, r_short.stderr)
        short_ids = [item["id"] for item in json.loads(r_short.stdout)["results"]]
        self.assertEqual(short_ids, [s2["id"]])

        # Sub-second --as-of cuts cleanly between .100000Z and .200000Z and excludes draft/rejected
        r_mid = _run_cli(
            ["search", "迁移", "--as-of", "2026-11-22T01:00:00.150000Z", "--json"],
            env=env,
            cwd=self.cwd,
        )
        self.assertEqual(r_mid.returncode, 0, r_mid.stderr)
        self.assertEqual([x["id"] for x in json.loads(r_mid.stdout)["results"]], [s1["id"]])

        r_after = _run_cli(
            ["search", "迁移", "--as-of", "2026-11-22T01:00:00.250000Z", "--json"],
            env=env,
            cwd=self.cwd,
        )
        self.assertEqual(r_after.returncode, 0, r_after.stderr)
        after_ids = [x["id"] for x in json.loads(r_after.stdout)["results"]]
        self.assertEqual(after_ids, [s2["id"]])
        self.assertNotIn(draft_e["id"], after_ids)
        self.assertNotIn(rejected_e["id"], after_ids)

        r_show = _run_cli(["show", s2["id"]], env=env, cwd=self.cwd)
        self.assertEqual(r_show.returncode, 0, r_show.stderr)
        self.assertIn("上线数据库迁移", r_show.stdout)

        r_status = _run_cli(["status", "--json"], env=env, cwd=self.cwd)
        self.assertEqual(r_status.returncode, 0, r_status.stderr)
        counts = json.loads(r_status.stdout)["counts"]
        self.assertEqual(counts["confirmed"], 1)
        self.assertEqual(counts["superseded"], 1)
        self.assertEqual(counts["draft"], 1)
        self.assertEqual(counts["rejected"], 1)

        r_bad_ts = _run_cli(["search", "迁移", "--as-of", "not-a-timestamp"], env=env, cwd=self.cwd)
        self.assertNotEqual(r_bad_ts.returncode, 0)
        self.assertIn("error:", r_bad_ts.stderr)

    def test_root_override_preserves_custom_title_and_handles_corrupt_db(self):
        legacy_cwd = self.base / "legacy_cwd"
        legacy_cwd.mkdir()
        (legacy_cwd / "memory").mkdir()
        alt_root = self.base / "explicit_root"
        repo = self.base / "repo_custom"
        repo.mkdir()
        env = self._env(set_prov_home=False)

        r1 = _run_cli(
            ["--root", str(alt_root), "init", "--id", "cust", "--title", "Custom Name", "--path", str(repo), "--json"],
            env=env,
            cwd=legacy_cwd,
        )
        self.assertEqual(r1.returncode, 0, r1.stderr)
        self.assertEqual(r1.stderr, "")
        self.assertEqual(json.loads(r1.stdout)["title"], "Custom Name")

        r2 = _run_cli(
            ["init", "--root", str(alt_root), "--id", "cust", "--path", str(repo), "--json"],
            env=env,
            cwd=legacy_cwd,
        )
        self.assertEqual(r2.returncode, 0, r2.stderr)
        self.assertEqual(json.loads(r2.stdout)["title"], "Custom Name")

        r_st = _run_cli(["status", "--root", str(alt_root), "--json"], env=env, cwd=legacy_cwd)
        self.assertEqual(r_st.returncode, 0, r_st.stderr)
        self.assertTrue(json.loads(r_st.stdout)["db_exists"])

        r_bad_title = _run_cli(
            ["--root", str(alt_root), "init", "--id", "badtitle", "--title", "Bad\u200bTitle", "--path", str(repo)],
            env=env,
            cwd=self.cwd,
        )
        self.assertNotEqual(r_bad_title.returncode, 0)
        self.assertIn("error:", r_bad_title.stderr)

        corrupt_root = self.base / "corrupt_root"
        corrupt_root.mkdir()
        store.db_path(corrupt_root).write_bytes(b"")
        r_corrupt = _run_cli(["--root", str(corrupt_root), "export"], env=env, cwd=self.cwd)
        self.assertEqual(r_corrupt.returncode, 1)
        self.assertIn("error:", r_corrupt.stderr)
        self.assertNotIn("Traceback", r_corrupt.stderr)

    def test_as_of_valid_until_stale_and_reviewed_at_boundaries(self):
        env = self._env(set_prov_home=True)
        store.init_store(self.prov_home)
        store.register_project(self.prov_home, "alpha", self.cwd)

        t0 = "2026-11-22T01:00:00.000000Z"
        t1 = "2026-11-22T02:00:00.000000Z"
        t2 = "2026-11-22T03:00:00.000000Z"

        e_window = store.propose_entry(
            self.prov_home,
            {
                "kind": "fact",
                "project": "alpha",
                "text": "Windowed boundary claim",
                "valid_from": t0,
                "valid_until": t1,
                "recorded_at": t0,
            },
        )
        store.transition_state(self.prov_home, e_window["id"], "confirmed", timestamp=t0)

        e_stale = store.propose_entry(
            self.prov_home,
            {"kind": "fact", "project": "alpha", "text": "Stale boundary claim", "valid_from": t0, "recorded_at": t0},
        )
        store.transition_state(self.prov_home, e_stale["id"], "confirmed", timestamp=t0)
        store.transition_state(self.prov_home, e_stale["id"], "stale", stale_reason="anchor_changed", timestamp=t1)

        e_future = store.propose_entry(
            self.prov_home,
            {"kind": "fact", "project": "alpha", "text": "Future reviewed claim", "valid_from": t0, "recorded_at": t0},
        )
        store.transition_state(self.prov_home, e_future["id"], "confirmed", timestamp=t2)

        at_t1 = json.loads(
            _run_cli(["search", "claim", "--as-of", t1, "--json"], env=env, cwd=self.cwd).stdout
        )["results"]
        self.assertEqual({x["id"] for x in at_t1}, {e_window["id"], e_stale["id"]})

        at_t2 = json.loads(
            _run_cli(["search", "claim", "--as-of", t2, "--json"], env=env, cwd=self.cwd).stdout
        )["results"]
        self.assertEqual({x["id"] for x in at_t2}, {e_stale["id"], e_future["id"]})


if __name__ == "__main__":
    unittest.main(verbosity=2)
