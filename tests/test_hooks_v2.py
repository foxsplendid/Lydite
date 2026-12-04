#!/usr/bin/env python3
"""Tests for `prov install-hooks`, `enqueue --source`, and SessionStart/SessionEnd hook pipelines (P2.4)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import tomllib
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from lydite import store  # noqa: E402
from lydite import queue as paths  # noqa: E402


def _cli_env(root: Path) -> dict[str, str]:
    env = dict(os.environ)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONPATH"] = str(ROOT)
    env["LYDITE_HOME"] = str(root)
    env.pop("LYDITE_NO_ENQUEUE", None)
    return env


class HooksV2Test(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.base = Path(self._td.name)
        self.prov_home = self.base / "prov_home"
        self.repo = self.base / "repo_alpha"
        self.repo.mkdir(parents=True)

    def test_install_hooks_templates_windows_escaping_and_side_effect_free(self):
        missing_root = self.base / "never_created_hooks_home"
        win_py = r"C:\Program Files (x86)\Python 312\python.exe"
        win_root = r"D:\My Data\Prov Home"
        env = _cli_env(missing_root)

        r_cc = subprocess.run(
            [
                sys.executable,
                "-m",
                "lydite.cli",
                "--root",
                win_root,
                "install-hooks",
                "claude-code",
                "--python",
                win_py,
            ],
            cwd=str(self.repo),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        self.assertEqual(r_cc.returncode, 0, r_cc.stderr)
        cc_cfg = json.loads(r_cc.stdout)
        start_cmd = cc_cfg["hooks"]["SessionStart"][0]["hooks"][0]["command"]
        end_cmd = cc_cfg["hooks"]["SessionEnd"][0]["hooks"][0]["command"]
        self.assertIn(f'"{win_py}" -m lydite.briefing --root "{win_root}"', start_cmd)
        self.assertIn(f'"{win_py}" -m lydite.queue --source claude-code --root "{win_root}"', end_cmd)

        r_cx_toml = subprocess.run(
            [
                sys.executable,
                "-m",
                "lydite.cli",
                "install-hooks",
                "codex",
                "--python",
                win_py,
                "--root",
                win_root,
            ],
            cwd=str(self.repo),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        self.assertEqual(r_cx_toml.returncode, 0, r_cx_toml.stderr)
        cx_toml = tomllib.loads(r_cx_toml.stdout)
        self.assertEqual(
            cx_toml["hooks"]["SessionStart"][0]["command"],
            f'"{win_py}" -m lydite.briefing --root "{win_root}"',
        )
        self.assertEqual(
            cx_toml["hooks"]["SessionEnd"][0]["command"],
            f'"{win_py}" -m lydite.queue --source codex --root "{win_root}"',
        )

        r_cx_json = subprocess.run(
            [sys.executable, "-m", "lydite.cli", "install-hooks", "codex", "--format", "json", "--python", win_py],
            cwd=str(self.repo),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        self.assertEqual(r_cx_json.returncode, 0, r_cx_json.stderr)
        cx_json = json.loads(r_cx_json.stdout)
        self.assertIn("--source codex", cx_json["hooks"]["SessionEnd"][0]["hooks"][0]["command"])
        self.assertNotIn("--root", cx_json["hooks"]["SessionEnd"][0]["hooks"][0]["command"])

        # Reject TOML on claude-code and unsafe shell/control characters
        bad_cc = subprocess.run(
            [sys.executable, "-m", "lydite.cli", "install-hooks", "claude-code", "--format", "toml"],
            cwd=str(self.repo),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        self.assertNotEqual(bad_cc.returncode, 0)

        for bad_path in (
            'C:\\Python\\python.exe & calc',
            'C:\\Python\\python.exe;id',
            'C:\\Python\\"evil"\\python.exe',
            "C:\\Python\\python\u200b.exe",
            "C:\\Python\\python\n.exe",
        ):
            r_bad = subprocess.run(
                [sys.executable, "-m", "lydite.cli", "install-hooks", "codex", "--python", bad_path],
                cwd=str(self.repo),
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
            )
            self.assertNotEqual(r_bad.returncode, 0, f"expected failure for {bad_path!r}")
            self.assertIn("error:", r_bad.stderr)

        self.assertFalse(missing_root.exists())

    def test_enqueue_source_codex_and_v2_project_resolution_plus_session_start_latency(self):
        store.init_store(self.prov_home)
        store.register_project(self.prov_home, "alpha", self.repo, title="Alpha")

        st = store.propose_entry(
            self.prov_home,
            {"kind": "state", "project": "alpha", "name": "stage", "text": "阶段二联调测试", "origin": "user_stated"},
        )
        store.transition_state(self.prov_home, st["id"], "confirmed")
        dec = store.propose_entry(
            self.prov_home,
            {
                "kind": "decision",
                "project": "alpha",
                "text": "中文上下文统一使用 UTF-8 传输",
                "why": "避免 Windows GBK 乱码",
                "origin": "user_stated",
            },
        )
        store.transition_state(self.prov_home, dec["id"], "confirmed")
        # Draft should never leak in SessionStart hook output
        store.propose_entry(
            self.prov_home,
            {"kind": "fact", "project": "alpha", "text": "UNCONFIRMED_HOOK_DRAFT", "origin": "external_doc"},
        )

        env = _cli_env(self.prov_home)
        start_payload = json.dumps(
            {
                "session_id": "cx_start_1",
                "cwd": str(self.repo),
                "hook_event_name": "SessionStart",
                "source": "startup",
            }
        )
        t0 = time.perf_counter()
        r_start = subprocess.run(
            [sys.executable, "-m", "lydite.briefing"],
            input=start_payload,
            cwd=str(self.repo),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        self.assertEqual(r_start.returncode, 0, r_start.stderr)
        self.assertIn("project=alpha", r_start.stdout)
        self.assertIn("阶段二联调测试", r_start.stdout)
        self.assertIn("中文上下文统一使用 UTF-8 传输", r_start.stdout)
        self.assertNotIn("UNCONFIRMED_HOOK_DRAFT", r_start.stdout)
        self.assertLessEqual(len(r_start.stdout), 6000)
        self.assertGreater(elapsed_ms, 0.0)

        # Codex SessionEnd payload uses reason="other" and omits "source" in stdin JSON
        end_payload = json.dumps(
            {
                "session_id": "cx_end_1",
                "transcript_path": str(self.base / "codex_rollout.jsonl"),
                "cwd": str(self.repo),
                "hook_event_name": "SessionEnd",
                "reason": "other",
            }
        )
        r_end = subprocess.run(
            [sys.executable, "-m", "lydite.queue", "--source", "codex"],
            input=end_payload,
            cwd=str(self.repo),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        self.assertEqual(r_end.returncode, 0, r_end.stderr)

        qfile = paths.queue_file(self.prov_home)
        self.assertTrue(qfile.is_file())
        lines = [json.loads(ln) for ln in qfile.read_text(encoding="utf-8").splitlines() if ln.strip()]
        self.assertEqual(len(lines), 1)
        self.assertEqual(lines[0]["source"], "codex")
        self.assertEqual(lines[0]["project_id"], "alpha")
        self.assertEqual(lines[0]["reason"], "other")
        self.assertEqual(lines[0]["session_id"], "cx_end_1")

    def test_enqueue_source_precedence_v2_default_root_and_fault_resilience(self):
        # Explicit --source codex overrides stdin "source": "startup" (and non-agent tags fall back to default)
        from lydite import queue as enq

        self.assertEqual(enq.read_event(json.dumps({"source": "resume"}))["source"], "claude-code")
        self.assertEqual(
            enq.read_event(json.dumps({"source": "startup"}), source_override="codex")["source"],
            "codex",
        )

        # Unset LYDITE_HOME with initialized V2 default data root writes to default_data_root, NOT cwd
        fake_local = self.base / "localappdata"
        v2_home = fake_local / ("Lydite" if os.name == "nt" else "lydite")
        store.init_store(v2_home)
        store.register_project(v2_home, "alpha", self.repo, title="Alpha")

        clean_cwd = self.base / "clean_repo_cwd"
        clean_cwd.mkdir()
        env = dict(os.environ)
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONPATH"] = str(ROOT)
        env["LOCALAPPDATA"] = str(fake_local)
        env["XDG_DATA_HOME"] = str(fake_local)
        env.pop("LYDITE_HOME", None)
        env.pop("LYDITE_NO_ENQUEUE", None)

        r_codex = subprocess.run(
            [sys.executable, "-m", "lydite.queue", "--source", "codex"],
            input=json.dumps({"session_id": "cx_startup_ovr", "cwd": str(self.repo), "source": "startup"}),
            cwd=str(clean_cwd),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        self.assertEqual(r_codex.returncode, 0, r_codex.stderr)
        self.assertFalse((clean_cwd / "queue").exists())
        qfile = paths.queue_file(v2_home)
        self.assertTrue(qfile.is_file())
        recs = [json.loads(ln) for ln in qfile.read_text(encoding="utf-8").splitlines() if ln.strip()]
        self.assertEqual(recs[0]["source"], "codex")
        self.assertEqual(recs[0]["project_id"], "alpha")

        # Malformed JSON, empty stdin, invalid UTF-8 bytes, and NO_ENQUEUE env must all exit 0
        for raw_in in (b"", b"{broken json", b"\xff\xfe\x80{bad"):
            res = subprocess.run(
                [sys.executable, "-m", "lydite.queue", "--source", "codex"],
                input=raw_in,
                cwd=str(clean_cwd),
                env=env,
                capture_output=True,
                text=False,
            )
            self.assertEqual(res.returncode, 0)

        env_no = dict(env)
        env_no[enq.NO_ENQUEUE_ENV] = "1"
        before_cnt = len(qfile.read_text(encoding="utf-8").splitlines())
        r_sup = subprocess.run(
            [sys.executable, "-m", "lydite.queue", "--source", "codex"],
            input=json.dumps({"session_id": "ignored", "cwd": str(self.repo)}),
            cwd=str(clean_cwd),
            env=env_no,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        self.assertEqual(r_sup.returncode, 0)
        after_cnt = len(qfile.read_text(encoding="utf-8").splitlines())
        self.assertEqual(after_cnt, before_cnt)

    def test_hooks_trailing_backslash_env_var_guards_and_real_shell_execution(self):
        from lydite import hooks

        for bad in (r"C:\Temp\%APPDATA%", r"C:\Temp\a^b", r"C:\Temp\a!b"):
            with self.assertRaises(ValueError):
                hooks.render_hook_config("codex", root=bad)

        trailing_root = str(self.prov_home) + "\\"
        rendered = hooks.render_hook_config(
            "codex",
            fmt="toml",
            python_executable=sys.executable,
            root=trailing_root,
        )
        parsed = tomllib.loads(rendered["content"])
        start_cmd = parsed["hooks"]["SessionStart"][0]["command"]
        self.assertNotIn('\\"', start_cmd)

        store.init_store(self.prov_home)
        store.register_project(self.prov_home, "alpha", self.repo)
        env = _cli_env(self.prov_home)
        shell_run = subprocess.run(
            start_cmd,
            shell=True,
            input=json.dumps({"cwd": str(self.repo)}),
            cwd=str(self.repo),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        self.assertEqual(shell_run.returncode, 0, shell_run.stderr)
        self.assertIn("project=alpha", shell_run.stdout)



if __name__ == "__main__":
    unittest.main(verbosity=2)
