#!/usr/bin/env python3
"""Tests for low-burden `prov review` listing, snapshot guard, batch actions, revalidate, and --edit (P2.2)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from lydite import invalidation, review, store  # noqa: E402


def _run_cli(
    args: list[str],
    *,
    root: Path,
    cwd: Path,
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONPATH"] = str(ROOT)
    env["LYDITE_HOME"] = str(root)
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        [sys.executable, "-m", "lydite.cli", *args],
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )


class ProvReviewTest(unittest.TestCase):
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

    def test_readonly_uninitialized_list_and_default_vs_verbose_view(self):
        missing = self.base / "uninit_review_home"
        r_empty = _run_cli(["review"], root=missing, cwd=self.repo)
        self.assertEqual(r_empty.returncode, 0, r_empty.stderr)
        self.assertIn("empty", r_empty.stdout.lower())
        self.assertFalse(missing.exists())

        d_ext = store.propose_entry(
            self.prov_home,
            {
                "kind": "fact",
                "project": "alpha",
                "text": "External draft fact",
                "why": "Quoted from README",
                "origin": "external_doc",
                "anchors": [{"rel_path": "src/app.py", "anchor_kind": "file_blob"}],
            },
            agent="codex",
            session="s1",
        )
        d_int = store.propose_entry(
            self.prov_home,
            {
                "kind": "decision",
                "project": "alpha",
                "text": "Internal inferred decision",
                "origin": "agent_inferred",
            },
            agent="claude-code",
            session="s2",
        )

        r_def = _run_cli(["review"], root=self.prov_home, cwd=self.repo)
        self.assertEqual(r_def.returncode, 0, r_def.stderr)
        self.assertIn("[external]", r_def.stdout)
        self.assertIn(d_ext["id"], r_def.stdout)
        self.assertIn(d_int["id"], r_def.stdout)
        self.assertNotIn("agent_inferred", r_def.stdout)
        self.assertNotIn("src/app.py", r_def.stdout)
        self.assertNotIn("anchors=", r_def.stdout)

        r_verb = _run_cli(["review", "--verbose"], root=self.prov_home, cwd=self.repo)
        self.assertEqual(r_verb.returncode, 0, r_verb.stderr)
        self.assertIn("origin=agent_inferred", r_verb.stdout)
        self.assertIn("origin=external_doc", r_verb.stdout)
        self.assertIn("anchors=file_blob:src/app.py", r_verb.stdout)
        self.assertIn("sources=codex[s1]", r_verb.stdout)

    def test_snapshot_drift_bare_confirm_all_refusal_and_scoped_batch_actions(self):
        d1 = store.propose_entry(
            self.prov_home,
            {"kind": "fact", "project": "alpha", "text": "Fact one", "origin": "agent_inferred"},
            agent="a1",
            session="s1",
        )
        d2 = store.propose_entry(
            self.prov_home,
            {"kind": "todo", "project": "alpha", "text": "Todo one", "origin": "agent_inferred"},
            agent="a1",
            session="s1",
        )

        q1 = review.list_review_queue(self.prov_home)
        old_snap = q1["snapshot"]

        # Concurrent background proposal arrives before user confirms #1
        d3 = store.propose_entry(
            self.prov_home,
            {"kind": "fact", "project": "alpha", "text": "Fact concurrent two", "origin": "external_doc"},
            agent="a2",
            session="s2",
        )

        r_drift = _run_cli(
            ["review", "--snapshot", old_snap, "--confirm", "#1"],
            root=self.prov_home,
            cwd=self.repo,
        )
        self.assertEqual(r_drift.returncode, 2)
        self.assertIn("snapshot drifted", r_drift.stderr.lower())
        self.assertEqual(store.get_entry(self.prov_home, d1["id"])["state"], "draft")

        # Bare --confirm-all or missing --kind / --project must fail with exit 2 and zero writes
        for bad_flags in (
            ["review", "--confirm-all"],
            ["review", "--confirm-all", "--project", "alpha"],
            ["review", "--confirm-all", "--kind", "fact"],
        ):
            res = _run_cli(bad_flags, root=self.prov_home, cwd=self.repo)
            self.assertEqual(res.returncode, 2)
            self.assertIn("requires", res.stderr.lower())
        self.assertEqual(store.get_entry(self.prov_home, d1["id"])["state"], "draft")
        self.assertEqual(store.get_entry(self.prov_home, d3["id"])["state"], "draft")

        # Using handle #1 without --snapshot is rejected
        r_no_snap = _run_cli(["review", "--confirm", "#1"], root=self.prov_home, cwd=self.repo)
        self.assertNotEqual(r_no_snap.returncode, 0)

        # Direct e_... IDs succeed without --snapshot; batch confirm + reject atomic
        r_direct = _run_cli(
            ["review", "--confirm", d1["id"], "--reject", d2["id"]],
            root=self.prov_home,
            cwd=self.repo,
        )
        self.assertEqual(r_direct.returncode, 0, r_direct.stderr)
        self.assertEqual(store.get_entry(self.prov_home, d1["id"])["state"], "confirmed")
        self.assertEqual(store.get_entry(self.prov_home, d2["id"])["state"], "rejected")

        # Scoped --confirm-all --project alpha --kind fact confirms remaining fact draft d3 only
        d_other_todo = store.propose_entry(
            self.prov_home,
            {"kind": "todo", "project": "alpha", "text": "Stay draft todo", "origin": "agent_inferred"},
        )
        r_all = _run_cli(
            ["review", "--confirm-all", "--project", "alpha", "--kind", "fact"],
            root=self.prov_home,
            cwd=self.repo,
        )
        self.assertEqual(r_all.returncode, 0, r_all.stderr)
        self.assertEqual(store.get_entry(self.prov_home, d3["id"])["state"], "confirmed")
        self.assertEqual(store.get_entry(self.prov_home, d_other_todo["id"])["state"], "draft")

    def test_revalidate_recomputes_anchor_hash_and_blocks_missing_expired_or_stale_deps(self):
        parent = store.propose_entry(
            self.prov_home,
            {
                "kind": "fact",
                "project": "alpha",
                "text": "Parent anchored file",
                "origin": "tool_verified",
                "anchors": [{"rel_path": "src/app.py", "anchor_kind": "file_blob"}],
            },
        )
        store.transition_state(self.prov_home, parent["id"], "confirmed")
        old_hash = store.get_entry(self.prov_home, parent["id"])["anchors"][0]["anchor_hash"]

        dep = store.propose_entry(
            self.prov_home,
            {
                "kind": "decision",
                "project": "alpha",
                "text": "Depends on parent file",
                "links": [{"to_id": parent["id"], "rel_type": "depends_on"}],
            },
        )
        store.transition_state(self.prov_home, dep["id"], "confirmed")

        expired = store.propose_entry(
            self.prov_home,
            {
                "kind": "fact",
                "project": "alpha",
                "text": "Expired claim",
                "valid_from": "2020-01-01T00:00:00Z",
                "valid_until": "2021-01-01T00:00:00Z",
            },
        )
        store.transition_state(self.prov_home, expired["id"], "confirmed", timestamp="2020-06-01T00:00:00Z")

        # Edit anchored file -> mark parent + dep stale, and expired stale
        self.app_file.write_text("v2_updated\n", encoding="utf-8")
        invalidation.scan_and_mark_stale(self.prov_home, run=True)
        self.assertEqual(store.get_entry(self.prov_home, parent["id"])["state"], "stale")
        self.assertEqual(store.get_entry(self.prov_home, dep["id"])["state"], "stale")
        self.assertEqual(store.get_entry(self.prov_home, expired["id"])["state"], "stale")

        # Revalidating child before parent is still confirmed fails cleanly
        with self.assertRaises(review.ReviewError):
            review.apply_review_actions(self.prov_home, revalidate=[dep["id"]])
        # Revalidating expired entry fails cleanly
        with self.assertRaises(review.ReviewError):
            review.apply_review_actions(self.prov_home, revalidate=[expired["id"]])

        # Revalidate parent -> recomputes anchor_hash cleanly
        r_p = _run_cli(["review", "--revalidate", parent["id"]], root=self.prov_home, cwd=self.repo)
        self.assertEqual(r_p.returncode, 0, r_p.stderr)
        p_after = store.get_entry(self.prov_home, parent["id"])
        self.assertEqual(p_after["state"], "confirmed")
        self.assertNotEqual(p_after["anchors"][0]["anchor_hash"], old_hash)
        self.assertEqual(
            p_after["anchors"][0]["anchor_hash"],
            store.compute_anchor_hash(self.app_file, "file_blob"),
        )

        # Now child can be revalidated cleanly
        r_d = _run_cli(["review", "--revalidate", dep["id"]], root=self.prov_home, cwd=self.repo)
        self.assertEqual(r_d.returncode, 0, r_d.stderr)
        self.assertEqual(store.get_entry(self.prov_home, dep["id"])["state"], "confirmed")

        # Removing anchor file makes subsequent stale entry impossible to revalidate
        self.app_file.unlink()
        invalidation.scan_and_mark_stale(self.prov_home, run=True)
        r_miss = _run_cli(["review", "--revalidate", parent["id"]], root=self.prov_home, cwd=self.repo)
        self.assertNotEqual(r_miss.returncode, 0)
        self.assertEqual(store.get_entry(self.prov_home, parent["id"])["state"], "stale")

    def test_edit_supersedes_old_prevents_laundering_and_notepad_fallback(self):
        with mock.patch("lydite.review.os.name", "nt"):
            self.assertEqual(review.resolve_editor({}), ["notepad"])
            self.assertEqual(
                review.resolve_editor({"EDITOR": '"C:\\Program Files\\MyEd\\ed.exe" --wait'}),
                ["C:\\Program Files\\MyEd\\ed.exe", "--wait"],
            )

        ext_parent = store.propose_entry(
            self.prov_home,
            {"kind": "fact", "project": "alpha", "text": "Untrusted external source", "origin": "external_doc"},
        )
        draft_child = store.propose_entry(
            self.prov_home,
            {
                "kind": "decision",
                "project": "alpha",
                "text": "Initial rough decision",
                "why": "Draft rationale",
                "origin": "agent_inferred",
                "links": [{"to_id": ext_parent["id"], "rel_type": "derived_from"}],
                "anchors": [{"rel_path": "src/app.py", "anchor_kind": "file_blob"}],
            },
        )
        self.assertEqual(draft_child["origin"], "external_doc")

        fake_ed = self.base / "fake_editor.py"
        fake_ed.write_text(
            "import json, sys\n"
            "p = sys.argv[1]\n"
            "d = json.loads(open(p, encoding='utf-8').read())\n"
            "d['text'] = 'Refined verified decision'\n"
            "d['why'] = 'Owner clarified rationale'\n"
            "open(p, 'w', encoding='utf-8').write(json.dumps(d))\n",
            encoding="utf-8",
        )
        editor_cmd = f'"{sys.executable}" "{fake_ed}"'
        res = _run_cli(
            ["review", "--edit", draft_child["id"], "--json"],
            root=self.prov_home,
            cwd=self.repo,
            extra_env={"VISUAL": "", "EDITOR": editor_cmd},
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        info = json.loads(res.stdout)
        self.assertEqual(info["status"], "edited_confirmed")
        self.assertEqual(info["superseded_id"], draft_child["id"])

        old_reloaded = store.get_entry(self.prov_home, draft_child["id"])
        new_reloaded = store.get_entry(self.prov_home, info["id"])
        self.assertEqual(old_reloaded["state"], "superseded")
        self.assertEqual(new_reloaded["state"], "confirmed")
        # Editing MUST NOT launder derived external_doc entry up to user_stated or agent_inferred
        self.assertEqual(new_reloaded["origin"], "external_doc")
        link_tuples = {(lk["from_id"], lk["to_id"], lk["rel_type"]) for lk in new_reloaded["links"]}
        self.assertIn((info["id"], draft_child["id"], "supersedes"), link_tuples)
        self.assertIn((info["id"], ext_parent["id"], "derived_from"), link_tuples)
        self.assertEqual([a["rel_path"] for a in new_reloaded["anchors"]], ["src/app.py"])

    def test_batch_atomicity_short_prefixes_and_cascade_semantics(self):
        d_ok = store.propose_entry(
            self.prov_home,
            {"kind": "fact", "project": "alpha", "text": "Atomic rollback candidate"},
        )
        r_fail = _run_cli(
            ["review", "--confirm", d_ok["id"], "--confirm", "e_000000000000"],
            root=self.prov_home,
            cwd=self.repo,
        )
        self.assertEqual(r_fail.returncode, 1)
        self.assertEqual(store.get_entry(self.prov_home, d_ok["id"])["state"], "draft")

        prefix = d_ok["id"][:8]
        r_mix = _run_cli(
            ["review", "--edit", prefix, "--confirm", prefix],
            root=self.prov_home,
            cwd=self.repo,
        )
        self.assertEqual(r_mix.returncode, 1)
        r_pref = _run_cli(["review", "--confirm", prefix], root=self.prov_home, cwd=self.repo)
        self.assertEqual(r_pref.returncode, 0, r_pref.stderr)
        self.assertEqual(store.get_entry(self.prov_home, d_ok["id"])["state"], "confirmed")

        old_target = store.propose_entry(
            self.prov_home,
            {"kind": "decision", "project": "alpha", "text": "Target decision v1"},
        )
        store.transition_state(self.prov_home, old_target["id"], "confirmed")
        dep_on_target = store.propose_entry(
            self.prov_home,
            {
                "kind": "todo",
                "project": "alpha",
                "text": "Follow up on target v1",
                "links": [{"to_id": old_target["id"], "rel_type": "depends_on"}],
            },
        )
        store.transition_state(self.prov_home, dep_on_target["id"], "confirmed")
        repl_draft = store.propose_entry(
            self.prov_home,
            {
                "kind": "decision",
                "project": "alpha",
                "text": "Target decision v2",
                "supersedes": old_target["id"],
            },
        )
        review.apply_review_actions(self.prov_home, confirm=[repl_draft["id"]])
        self.assertEqual(store.get_entry(self.prov_home, old_target["id"])["state"], "superseded")
        self.assertEqual(store.get_entry(self.prov_home, dep_on_target["id"])["stale_reason"], "dependency_stale")

        d_never_conf = store.propose_entry(
            self.prov_home,
            {"kind": "fact", "project": "alpha", "text": "Unconfirmed parent draft"},
        )
        c_linked = store.propose_entry(
            self.prov_home,
            {
                "kind": "fact",
                "project": "alpha",
                "text": "Confirmed child linked to draft",
                "links": [{"to_id": d_never_conf["id"], "rel_type": "depends_on"}],
            },
        )
        store.transition_state(self.prov_home, c_linked["id"], "confirmed")
        review.apply_review_actions(self.prov_home, reject=[d_never_conf["id"]])
        self.assertEqual(store.get_entry(self.prov_home, c_linked["id"])["state"], "confirmed")

        c_parent = store.propose_entry(
            self.prov_home,
            {"kind": "fact", "project": "alpha", "text": "Confirmed parent rejected later"},
        )
        c_dep = store.propose_entry(
            self.prov_home,
            {
                "kind": "todo",
                "project": "alpha",
                "text": "Depends on confirmed parent",
                "links": [{"to_id": c_parent["id"], "rel_type": "depends_on"}],
            },
        )
        store.transition_state(self.prov_home, c_parent["id"], "confirmed")
        store.transition_state(self.prov_home, c_dep["id"], "confirmed")
        review.apply_review_actions(self.prov_home, reject=[c_parent["id"]])
        self.assertEqual(store.get_entry(self.prov_home, c_dep["id"])["stale_reason"], "dependency_stale")

        s1 = store.propose_entry(
            self.prov_home,
            {"kind": "state", "project": "alpha", "name": "phase", "text": "Stage one", "recorded_at": "2026-11-22T01:00:00Z"},
        )
        s2 = store.propose_entry(
            self.prov_home,
            {"kind": "state", "project": "alpha", "name": "phase", "text": "Stage two", "recorded_at": "2026-11-22T02:00:00Z"},
        )
        review.apply_review_actions(self.prov_home, confirm_all=True, project="alpha", kind="state")
        self.assertEqual(store.get_entry(self.prov_home, s1["id"])["state"], "superseded")
        self.assertEqual(store.get_entry(self.prov_home, s2["id"])["state"], "confirmed")

    def test_edit_same_id_casing_expiry_snapshot_and_transitive_revalidate(self):
        f_low = store.propose_entry(
            self.prov_home,
            {"kind": "fact", "project": "alpha", "text": "use sqlite wal", "origin": "user_stated"},
        )
        ed_case = self.base / "case_editor.py"
        ed_case.write_text(
            "import json, sys\n"
            "p = sys.argv[1]\n"
            "d = json.loads(open(p, encoding='utf-8').read())\n"
            "d['text'] = 'Use SQLite WAL'\n"
            "open(p, 'w', encoding='utf-8').write(json.dumps(d))\n",
            encoding="utf-8",
        )
        res_case = _run_cli(
            ["review", "--edit", f_low["id"], "--json"],
            root=self.prov_home,
            cwd=self.repo,
            extra_env={"VISUAL": "", "EDITOR": f'"{sys.executable}" "{ed_case}"'},
        )
        self.assertEqual(res_case.returncode, 0, res_case.stderr)
        info_case = json.loads(res_case.stdout)
        self.assertEqual(info_case["status"], "updated_confirmed")
        self.assertEqual(info_case["id"], f_low["id"])
        self.assertEqual(store.get_entry(self.prov_home, f_low["id"])["text"], "Use SQLite WAL")

        proc_low = store.propose_entry(
            self.prov_home,
            {
                "kind": "procedure",
                "project": "alpha",
                "text": "run unit suite",
                "payload": {
                    "trigger": "before commit",
                    "steps": ["run unittest discover"],
                    "verification": "check zero failures",
                },
            },
        )
        ed_proc = self.base / "proc_editor.py"
        ed_proc.write_text(
            "import json, sys\n"
            "p = sys.argv[1]\n"
            "d = json.loads(open(p, encoding='utf-8').read())\n"
            "d['text'] = 'Run Unit Suite'\n"
            "d['payload']['steps'] = ['Run unittest discover']\n"
            "open(p, 'w', encoding='utf-8').write(json.dumps(d))\n",
            encoding="utf-8",
        )
        r_proc = _run_cli(
            ["review", "--edit", proc_low["id"], "--json"],
            root=self.prov_home,
            cwd=self.repo,
            extra_env={"VISUAL": "", "EDITOR": f'"{sys.executable}" "{ed_proc}"'},
        )
        self.assertEqual(r_proc.returncode, 0, r_proc.stderr)
        reloaded_proc = store.get_entry(self.prov_home, proc_low["id"])
        self.assertEqual(reloaded_proc["payload"]["steps"], ["Run unittest discover"])

        ext_src = store.propose_entry(
            self.prov_home,
            {"kind": "fact", "project": "alpha", "text": "Untrusted ref", "origin": "external_doc"},
        )
        d_clamp = store.propose_entry(
            self.prov_home,
            {"kind": "decision", "project": "alpha", "text": "Clamp snapshot check", "origin": "agent_inferred"},
            agent="a1",
            session="s1",
        )
        snap_before_clamp = review.list_review_queue(self.prov_home)["snapshot"]
        store.propose_entry(
            self.prov_home,
            {
                "kind": "decision",
                "project": "alpha",
                "text": "Clamp snapshot check",
                "origin": "agent_inferred",
                "links": [{"to_id": ext_src["id"], "rel_type": "derived_from"}],
            },
            agent="a2",
            session="s2",
        )
        with self.assertRaises(review.SnapshotDriftError):
            review.apply_review_actions(
                self.prov_home,
                confirm=[d_clamp["id"]],
                snapshot=snap_before_clamp,
            )

        exp_draft = store.propose_entry(
            self.prov_home,
            {
                "kind": "fact",
                "project": "alpha",
                "text": "Expired draft cannot confirm via edit",
                "valid_from": "2020-01-01T00:00:00Z",
                "valid_until": "2021-01-01T00:00:00Z",
            },
        )
        ed_exp = self.base / "exp_editor.py"
        ed_exp.write_text(
            "import json, sys\n"
            "p = sys.argv[1]\n"
            "d = json.loads(open(p, encoding='utf-8').read())\n"
            "d['why'] = 'Added rationale on expired'\n"
            "open(p, 'w', encoding='utf-8').write(json.dumps(d))\n",
            encoding="utf-8",
        )
        with self.assertRaises(review.ReviewError):
            review.edit_entry_interactive(
                self.prov_home,
                exp_draft["id"],
                editor_override=[sys.executable, str(ed_exp)],
            )

        toctou_draft = store.propose_entry(
            self.prov_home,
            {"kind": "fact", "project": "alpha", "text": "TOCTOU target"},
        )
        ed_toctou = self.base / "toctou_editor.py"
        ed_toctou.write_text(
            "import json, sys\n"
            "from pathlib import Path\n"
            f"sys.path.insert(0, {repr(str(ROOT))})\n"
            "from lydite import store\n"
            "p = sys.argv[1]\n"
            "d = json.loads(open(p, encoding='utf-8').read())\n"
            "d['text'] = 'Modified concurrently'\n"
            "open(p, 'w', encoding='utf-8').write(json.dumps(d))\n"
            f"store.transition_state(Path({repr(str(self.prov_home))}), {repr(toctou_draft['id'])}, 'confirmed')\n",
            encoding="utf-8",
        )
        with self.assertRaises(review.ReviewError):
            review.edit_entry_interactive(
                self.prov_home,
                toctou_draft["id"],
                editor_override=[sys.executable, str(ed_toctou)],
            )

        self.app_file.write_text("base_v1\n", encoding="utf-8")
        p2 = store.propose_entry(
            self.prov_home,
            {
                "kind": "fact",
                "project": "alpha",
                "text": "Transitive root P2",
                "origin": "tool_verified",
                "anchors": [{"rel_path": "src/app.py", "anchor_kind": "file_blob"}],
            },
        )
        p1 = store.propose_entry(
            self.prov_home,
            {"kind": "decision", "project": "alpha", "text": "Mid P1", "links": [{"to_id": p2["id"], "rel_type": "depends_on"}]},
        )
        child_c = store.propose_entry(
            self.prov_home,
            {"kind": "todo", "project": "alpha", "text": "Leaf C", "links": [{"to_id": p1["id"], "rel_type": "depends_on"}]},
        )
        for item in (p2, p1, child_c):
            store.transition_state(self.prov_home, item["id"], "confirmed")
        store.transition_state(self.prov_home, child_c["id"], "stale", stale_reason="dependency_stale")
        self.app_file.write_text("base_v2_drifted\n", encoding="utf-8")
        with self.assertRaises(review.ReviewError):
            review.apply_review_actions(self.prov_home, revalidate=[child_c["id"]])

        with mock.patch("lydite.review.os.name", "nt"):
            with mock.patch("lydite.review.shutil.which", return_value=r"C:\VSCode\code.cmd"):
                self.assertEqual(
                    review.resolve_editor({"EDITOR": 'code --flag="a b" --wait'}),
                    [r"C:\VSCode\code.cmd", "--flag=a b", "--wait"],
                )



if __name__ == "__main__":
    unittest.main(verbosity=2)
