#!/usr/bin/env python3
"""Tri-axis invalidation tests: bi-temporal expiry, pure-Python anchors, and dependency cascade (P2.1)."""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from lydite import entry_schema as ES  # noqa: E402
from lydite import invalidation, store  # noqa: E402


class InvalidationTest(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.base = Path(self._td.name)
        self.prov_home = self.base / "prov_home"
        self.repo = self.base / "repo_alpha"
        self.outside = self.base / "outside"
        self.repo.mkdir(parents=True)
        self.outside.mkdir(parents=True)
        (self.repo / "src").mkdir()
        self.app_file = self.repo / "src" / "app.py"
        self.app_file.write_text("line1\nline2\n", encoding="utf-8")
        (self.outside / "secret.txt").write_text("outside\n", encoding="utf-8")

        store.init_store(self.prov_home)
        store.register_project(self.prov_home, "alpha", self.repo, title="Alpha")

    def test_bitemporal_expiry_boundary_and_dry_run_scan(self):
        t0 = "2026-11-22T01:00:00.000000Z"
        t_end = "2026-11-22T02:00:00.000000Z"
        t_after = "2026-11-22T02:00:00.000001Z"

        e_exp = store.propose_entry(
            self.prov_home,
            {
                "kind": "fact",
                "project": "alpha",
                "text": "Temporary feature flag enabled",
                "valid_from": t0,
                "valid_until": t_end,
                "recorded_at": t0,
            },
        )
        store.transition_state(self.prov_home, e_exp["id"], "confirmed", timestamp=t0)

        dry_at_end = invalidation.scan_and_mark_stale(self.prov_home, now=t_end, run=False)
        self.assertEqual(dry_at_end["newly_stale"], [])

        dry_after = invalidation.scan_and_mark_stale(self.prov_home, now=t_after, run=False)
        self.assertTrue(dry_after["dry_run"])
        self.assertEqual([x["id"] for x in dry_after["newly_stale"]], [e_exp["id"]])
        self.assertEqual(dry_after["newly_stale"][0]["stale_reason"], "expired")
        self.assertEqual(store.get_entry(self.prov_home, e_exp["id"])["state"], "confirmed")

        applied = invalidation.scan_and_mark_stale(self.prov_home, now=t_after, run=True)
        self.assertFalse(applied["dry_run"])
        self.assertEqual([x["id"] for x in applied["newly_stale"]], [e_exp["id"]])
        loaded = store.get_entry(self.prov_home, e_exp["id"])
        self.assertEqual(loaded["state"], "stale")
        self.assertEqual(loaded["stale_reason"], "expired")

    def test_anchor_crlf_lf_normalization_missing_and_changed(self):
        anchored = store.propose_entry(
            self.prov_home,
            {
                "kind": "decision",
                "project": "alpha",
                "text": "Keep deterministic parser in app.py",
                "origin": "tool_verified",
                "anchors": [{"rel_path": "src/app.py", "anchor_kind": "file_blob"}],
            },
        )
        store.transition_state(self.prov_home, anchored["id"], "confirmed")

        # Rewriting with CRLF (\r\n) must NOT trigger false drift
        self.app_file.write_bytes(b"line1\r\nline2\r\n")
        dry_crlf = invalidation.scan_and_mark_stale(self.prov_home, run=False)
        self.assertEqual(dry_crlf["newly_stale"], [])

        # Modifying real file content triggers anchor_changed
        self.app_file.write_text("line1\nline2_changed\n", encoding="utf-8")
        dry_chg = invalidation.scan_and_mark_stale(self.prov_home, run=False)
        self.assertEqual(dry_chg["newly_stale"][0]["stale_reason"], "anchor_changed")

        # Deleting the file triggers anchor_missing
        self.app_file.unlink()
        res_miss = invalidation.scan_and_mark_stale(self.prov_home, run=True)
        self.assertEqual(res_miss["newly_stale"][0]["stale_reason"], "anchor_missing")
        self.assertEqual(store.get_entry(self.prov_home, anchored["id"])["stale_reason"], "anchor_missing")

    def test_verify_anchor_rejects_traversal_unc_unregistered_and_symlink(self):
        roots = [self.repo.resolve().as_posix()]
        blob_hash = store.compute_anchor_hash(self.app_file, "file_blob")

        for bad in (
            {"repo_root": self.repo.resolve().as_posix(), "rel_path": "../outside/secret.txt", "anchor_kind": "file_blob", "anchor_hash": blob_hash},
            {"repo_root": self.outside.resolve().as_posix(), "rel_path": "secret.txt", "anchor_kind": "path_exists", "anchor_hash": ""},
            {"repo_root": f"{self.repo.resolve().as_posix()}/../outside", "rel_path": "secret.txt", "anchor_kind": "path_exists", "anchor_hash": ""},
            {"repo_root": "//attacker.invalid/share", "rel_path": "secret.txt", "anchor_kind": "path_exists", "anchor_hash": ""},
        ):
            with self.subTest(bad=bad):
                status, _ = invalidation.verify_anchor(bad, roots)
                self.assertEqual(status, "anchor_changed")

        good = {
            "repo_root": self.repo.resolve().as_posix(),
            "rel_path": "src/app.py",
            "anchor_kind": "file_blob",
            "anchor_hash": blob_hash,
        }
        with mock.patch("lydite.store._is_reparse_or_symlink", side_effect=lambda p: Path(p).name == "app.py"):
            status, detail = invalidation.verify_anchor(good, roots)
            self.assertEqual((status, detail), ("anchor_changed", "symlink_or_escape"))

        link_path = self.repo / "src" / "link_out.txt"
        try:
            os.symlink(self.outside / "secret.txt", link_path)
        except OSError:
            return
        sym_anchor = {
            "repo_root": self.repo.resolve().as_posix(),
            "rel_path": "src/link_out.txt",
            "anchor_kind": "path_exists",
            "anchor_hash": "",
        }
        self.assertEqual(invalidation.verify_anchor(sym_anchor, roots)[0], "anchor_changed")

    def test_cyclic_depends_on_cascade_and_rejecting_draft_no_cascade(self):
        # Create two confirmed entries in a cyclic depends_on graph via propose + confirm
        a = store.propose_entry(
            self.prov_home,
            {
                "kind": "fact",
                "project": "alpha",
                "text": "Node A anchored to app.py",
                "origin": "tool_verified",
                "anchors": [{"rel_path": "src/app.py", "anchor_kind": "file_blob"}],
            },
        )
        b = store.propose_entry(
            self.prov_home,
            {
                "kind": "decision",
                "project": "alpha",
                "text": "Node B depends on A",
                "links": [{"to_id": a["id"], "rel_type": "depends_on"}],
            },
        )
        c = store.propose_entry(
            self.prov_home,
            {
                "kind": "todo",
                "project": "alpha",
                "text": "Node C depends on B",
                "links": [{"to_id": b["id"], "rel_type": "depends_on"}],
            },
        )
        # Complete cycle A depends_on C before confirming all three
        con = store._connect_rw(store.db_path(self.prov_home))
        try:
            con.execute(
                "INSERT INTO entry_links(from_id, to_id, rel_type, created_at) VALUES (?, ?, 'depends_on', ?)",
                (a["id"], c["id"], "2026-11-22T00:00:00.000000Z"),
            )
            con.commit()
        finally:
            con.close()

        # Draft rejection guard: create an unrelated draft and wire a depends_on from confirmed C -> draft
        draft_unconfirmed = store.propose_entry(
            self.prov_home,
            {"kind": "fact", "project": "alpha", "text": "Speculative unconfirmed draft"},
        )
        indep = store.propose_entry(
            self.prov_home,
            {
                "kind": "decision",
                "project": "alpha",
                "text": "Confirmed item linked to unconfirmed draft",
                "links": [{"to_id": draft_unconfirmed["id"], "rel_type": "depends_on"}],
            },
        )
        for item in (a, b, c, indep):
            store.transition_state(self.prov_home, item["id"], "confirmed")

        # Rejecting never-confirmed draft must NEVER cascade to confirmed `indep`
        rej_res = store.transition_state(self.prov_home, draft_unconfirmed["id"], "rejected")
        self.assertEqual(rej_res["cascaded_ids"], [])
        self.assertEqual(store.get_entry(self.prov_home, indep["id"])["state"], "confirmed")
        self.assertEqual(invalidation.scan_and_mark_stale(self.prov_home, run=False)["newly_stale"], [])

        # Mutate app.py -> A fails Axis 2 -> dry-run & real run mark C and B dependency_stale without infinite loop
        self.app_file.write_text("mutated\n", encoding="utf-8")
        scan_res = invalidation.scan_and_mark_stale(self.prov_home, run=True)
        self.assertEqual(scan_res["counts_by_reason"], {"anchor_changed": 1, "dependency_stale": 2})
        self.assertEqual(store.get_entry(self.prov_home, a["id"])["stale_reason"], "anchor_changed")
        self.assertEqual(store.get_entry(self.prov_home, c["id"])["stale_reason"], "dependency_stale")
        self.assertEqual(store.get_entry(self.prov_home, b["id"])["stale_reason"], "dependency_stale")
        self.assertEqual(store.get_entry(self.prov_home, indep["id"])["state"], "confirmed")

    def test_superseding_confirmed_state_cascades_in_same_transaction(self):
        s_old = store.propose_entry(
            self.prov_home,
            {"kind": "state", "project": "alpha", "name": "stage", "text": "Phase 1", "origin": "user_stated"},
        )
        store.transition_state(self.prov_home, s_old["id"], "confirmed")

        dep = store.propose_entry(
            self.prov_home,
            {
                "kind": "todo",
                "project": "alpha",
                "text": "Task specific to Phase 1",
                "links": [{"to_id": s_old["id"], "rel_type": "depends_on"}],
            },
        )
        store.transition_state(self.prov_home, dep["id"], "confirmed")

        s_new = store.propose_entry(
            self.prov_home,
            {"kind": "state", "project": "alpha", "name": "stage", "text": "Phase 2", "origin": "user_stated"},
        )
        res = store.transition_state(self.prov_home, s_new["id"], "confirmed")
        self.assertEqual(res["superseded_ids"], [s_old["id"]])
        self.assertEqual(res["cascaded_ids"], [dep["id"]])
        self.assertEqual(store.get_entry(self.prov_home, dep["id"])["state"], "stale")
        self.assertEqual(store.get_entry(self.prov_home, dep["id"])["stale_reason"], "dependency_stale")

    def test_uninitialized_scan_never_creates_store(self):
        missing = self.base / "uninitialized_home"
        res = invalidation.scan_and_mark_stale(missing, run=True)
        self.assertFalse(res["db_exists"])
        self.assertEqual(res["checked"], 0)
        self.assertFalse(missing.exists())

    def test_file_blob_directory_binary_crlf_mixed_case_and_drive_relative_guards(self):
        with self.assertRaises(ES.EntryValidationError):
            store.propose_entry(
                self.prov_home,
                {
                    "kind": "fact",
                    "project": "alpha",
                    "text": "Directory cannot be file_blob",
                    "anchors": [{"rel_path": "src", "anchor_kind": "file_blob"}],
                },
            )
        dir_anc = {
            "repo_root": self.repo.resolve().as_posix(),
            "rel_path": "src",
            "anchor_kind": "file_blob",
            "anchor_hash": "0" * 40,
        }
        self.assertEqual(
            invalidation.verify_anchor(dir_anc, [self.repo.resolve().as_posix()]),
            ("anchor_changed", "not_regular_file"),
        )

        # Drive-relative, relative, and Cc/Cf repo_roots fail closed
        for bad_repo in ("C:relative", "src/sub", f"{self.repo.resolve().as_posix()}\u200b"):
            self.assertEqual(
                invalidation.verify_anchor(
                    {"repo_root": bad_repo, "rel_path": "src/app.py", "anchor_kind": "path_exists", "anchor_hash": ""},
                    [self.repo.resolve().as_posix()],
                ),
                ("anchor_changed", "invalid_repo_root"),
            )

        # Mixed-case repo root stores real OS casing and passes scan cleanly
        mixed_repo = self.base / "RepoMixedCase"
        mixed_repo.mkdir()
        mixed_file = mixed_repo / "data.bin"
        mixed_file.write_bytes(b"\x00header\r\nbody")
        store.register_project(self.prov_home, "mixed", mixed_repo, title="Mixed")
        bin_ent = store.propose_entry(
            self.prov_home,
            {
                "kind": "fact",
                "project": "mixed",
                "text": "Binary NUL file preserves CRLF bytes",
                "origin": "tool_verified",
                "anchors": [{"rel_path": "data.bin", "anchor_kind": "file_blob"}],
            },
        )
        store.transition_state(self.prov_home, bin_ent["id"], "confirmed")
        loaded = store.get_entry(self.prov_home, bin_ent["id"])
        self.assertEqual(loaded["anchors"][0]["repo_root"], mixed_repo.resolve().as_posix())
        self.assertEqual(invalidation.scan_and_mark_stale(self.prov_home, project="mixed", run=False)["newly_stale"], [])

        # Binary CRLF -> LF change must invalidate (unlike text files)
        mixed_file.write_bytes(b"\x00header\nbody")
        bin_scan = invalidation.scan_and_mark_stale(self.prov_home, project="mixed", run=False)
        self.assertEqual(bin_scan["newly_stale"][0]["stale_reason"], "anchor_changed")

    def test_intermediate_symlink_alias_and_windows_junction_guards(self):
        sub_real = self.repo / "src" / "real_sub"
        sub_real.mkdir(parents=True)
        (sub_real / "target.txt").write_text("hi\n", encoding="utf-8")

        alias_long = self.base / "very_long_alias_prefix_name" / "sub_repo"
        sub_repo_sub = self.repo / "src" / "sym_dir" / "sub"
        sub_repo_sub.parent.mkdir(parents=True)
        sub_repo_sub.mkdir()
        (sub_repo_sub / "mod.py").write_text("x = 1\n", encoding="utf-8")

        # String-length mismatch between long registered alias and candidate repo must still inspect sym_dir!
        anc = {
            "repo_root": sub_repo_sub.resolve().as_posix(),
            "rel_path": "mod.py",
            "anchor_kind": "path_exists",
            "anchor_hash": "",
        }
        with mock.patch(
            "lydite.store._is_reparse_or_symlink",
            side_effect=lambda p: Path(p).name == "sym_dir",
        ):
            status, detail = invalidation.verify_anchor(
                anc,
                [alias_long.as_posix(), self.repo.resolve().as_posix()],
            )
            self.assertEqual((status, detail), ("anchor_changed", "symlink_or_escape"))

        if os.name == "nt":
            import stat as _stat
            import _winapi

            junc = self.repo / "src" / "junc_outside"
            j_anc = {
                "repo_root": self.repo.resolve().as_posix(),
                "rel_path": "src/junc_outside/secret.txt",
                "anchor_kind": "path_exists",
                "anchor_hash": "",
            }
            dangling_junc = self.repo / "src" / "dangling_junc"
            dj_anc = {
                "repo_root": self.repo.resolve().as_posix(),
                "rel_path": "src/dangling_junc/file.txt",
                "anchor_kind": "path_exists",
                "anchor_hash": "",
            }
            try:
                _winapi.CreateJunction(str(self.outside), str(junc))
                self.addCleanup(lambda: junc.rmdir() if junc.exists() else None)
                self.assertEqual(
                    invalidation.verify_anchor(j_anc, [self.repo.resolve().as_posix()]),
                    ("anchor_changed", "symlink_or_escape"),
                )
                dangling_target = self.base / "temp_junc_target"
                dangling_target.mkdir()
                _winapi.CreateJunction(str(dangling_target), str(dangling_junc))
                self.addCleanup(lambda: dangling_junc.rmdir() if dangling_junc.exists() else None)
                dangling_target.rmdir()
                self.assertEqual(
                    invalidation.verify_anchor(dj_anc, [self.repo.resolve().as_posix()]),
                    ("anchor_changed", "symlink_or_escape"),
                )
            except OSError:
                # Sandbox tokens often deny CreateJunction; exercise real _is_reparse_or_symlink(lstat)
                # directly, including dangling reparse points where path.exists() is False.
                class _FakeReparseStat:
                    st_mode = _stat.S_IFDIR | 0o755
                    st_file_attributes = store._FILE_ATTRIBUTE_REPARSE_POINT

                real_lstat = os.lstat

                def _fake_lstat(p, *args, **kwargs):
                    if Path(p).name in ("junc_outside", "dangling_junc"):
                        return _FakeReparseStat()
                    return real_lstat(p, *args, **kwargs)

                with mock.patch("lydite.store.os.lstat", side_effect=_fake_lstat):
                    self.assertTrue(store._is_reparse_or_symlink(dangling_junc))
                    self.assertEqual(
                        invalidation.verify_anchor(j_anc, [self.repo.resolve().as_posix()]),
                        ("anchor_changed", "symlink_or_escape"),
                    )
                    self.assertEqual(
                        invalidation.verify_anchor(dj_anc, [self.repo.resolve().as_posix()]),
                        ("anchor_changed", "symlink_or_escape"),
                    )

    def test_cross_project_cascade_tombstones_lock_free_and_chunked_scale(self):
        beta_repo = self.base / "repo_beta"
        beta_repo.mkdir()
        store.register_project(self.prov_home, "beta", beta_repo, title="Beta")

        root_x = store.propose_entry(
            self.prov_home,
            {
                "kind": "fact",
                "project": "alpha",
                "text": "Anchored X in alpha",
                "origin": "tool_verified",
                "anchors": [{"rel_path": "src/app.py", "anchor_kind": "file_blob"}],
            },
        )
        mid_y = store.propose_entry(
            self.prov_home,
            {
                "kind": "decision",
                "project": "beta",
                "text": "Intermediate Y in beta depending on X",
                "links": [{"to_id": root_x["id"], "rel_type": "depends_on"}],
            },
        )
        leaf_z = store.propose_entry(
            self.prov_home,
            {
                "kind": "todo",
                "project": "alpha",
                "text": "Leaf Z in alpha depending on Y",
                "links": [{"to_id": mid_y["id"], "rel_type": "depends_on"}],
            },
        )
        for item in (root_x, mid_y, leaf_z):
            store.transition_state(self.prov_home, item["id"], "confirmed")

        # Scoped scan(project='alpha', run=True) cascades across projects into beta (mid_y)!
        self.app_file.write_text("changed\n", encoding="utf-8")
        with store.write_lock(self.prov_home):
            dry_locked = invalidation.scan_and_mark_stale(self.prov_home, run=False)
        self.assertEqual(
            {x["id"]: x["stale_reason"] for x in dry_locked["newly_stale"]},
            {root_x["id"]: "anchor_changed", mid_y["id"]: "dependency_stale", leaf_z["id"]: "dependency_stale"},
        )

        # Before persisting, verify scoped dry-run on alpha also detects Z through unscoped intermediate Y
        dry_alpha = invalidation.scan_and_mark_stale(self.prov_home, project="alpha", run=False)
        self.assertEqual(
            {x["id"]: x["stale_reason"] for x in dry_alpha["newly_stale"]},
            {root_x["id"]: "anchor_changed", leaf_z["id"]: "dependency_stale"},
        )

        run_alpha = invalidation.scan_and_mark_stale(self.prov_home, project="alpha", run=True)
        self.assertEqual(
            {x["id"]: x["stale_reason"] for x in run_alpha["newly_stale"]},
            {root_x["id"]: "anchor_changed", mid_y["id"]: "dependency_stale", leaf_z["id"]: "dependency_stale"},
        )
        self.assertEqual(store.get_entry(self.prov_home, mid_y["id"])["stale_reason"], "dependency_stale")
        self.assertEqual(store.get_entry(self.prov_home, leaf_z["id"])["stale_reason"], "dependency_stale")

        # Rejecting a CONFIRMED entry cascades dependency_stale immediately
        c_parent = store.propose_entry(
            self.prov_home,
            {"kind": "fact", "project": "alpha", "text": "Confirmed parent later rejected"},
        )
        c_child = store.propose_entry(
            self.prov_home,
            {
                "kind": "decision",
                "project": "alpha",
                "text": "Child depending on confirmed->rejected",
                "links": [{"to_id": c_parent["id"], "rel_type": "depends_on"}],
            },
        )
        store.transition_state(self.prov_home, c_parent["id"], "confirmed")
        store.transition_state(self.prov_home, c_child["id"], "confirmed")
        rej = store.transition_state(self.prov_home, c_parent["id"], "rejected")
        self.assertEqual(rej["cascaded_ids"], [c_child["id"]])

        # Tombstone (superseded / stale) parent invalidates dependent in evaluate_active_entries_ro,
        # while tombstone(final_state='rejected') from draft does NOT.
        con = store._connect_rw(store.db_path(self.prov_home))
        try:
            con.execute(
                "INSERT INTO tombstones(id, kind, origin, final_state, archived_at) VALUES "
                "('e_aaaaaaaa1111', 'fact', 'user_stated', 'superseded', '2026-11-22T00:00:00.000000Z'),"
                "('e_bbbbbbbb2222', 'fact', 'agent_inferred', 'rejected', '2026-11-22T00:00:00.000000Z')"
            )
            con.commit()
        finally:
            con.close()

        dep_t_sup = store.propose_entry(
            self.prov_home,
            {
                "kind": "todo",
                "project": "alpha",
                "text": "Depends on archived superseded tombstone",
                "links": [{"to_id": "e_aaaaaaaa1111", "rel_type": "depends_on"}],
            },
        )
        dep_t_rej = store.propose_entry(
            self.prov_home,
            {
                "kind": "todo",
                "project": "alpha",
                "text": "Depends on rejected tombstone",
                "links": [{"to_id": "e_bbbbbbbb2222", "rel_type": "depends_on"}],
            },
        )
        store.transition_state(self.prov_home, dep_t_sup["id"], "confirmed")
        store.transition_state(self.prov_home, dep_t_rej["id"], "confirmed")

        # Verify > 1000 confirmed entries + depends_on targets do not hit SQLite variable limits
        bulk_con = store._connect_rw(store.db_path(self.prov_home))
        try:
            bulk_con.execute("BEGIN IMMEDIATE")
            for idx in range(1050):
                eid = f"e_{idx:012x}"
                bulk_con.execute(
                    "INSERT INTO entries(id, kind, name, text, why, project, state, origin, "
                    "valid_from, recorded_at, reviewed_at, reviewed_by) VALUES "
                    "(?, 'fact', '', ?, '', 'alpha', 'confirmed', 'user_stated', "
                    "'2026-11-22T00:00:00.000000Z', '2026-11-22T00:00:00.000000Z', "
                    "'2026-11-22T00:00:00.000000Z', 'owner')",
                    (eid, f"Bulk confirmed entry {idx}"),
                )
            bulk_con.execute("COMMIT")
        finally:
            bulk_con.close()

        scale_res = invalidation.scan_and_mark_stale(self.prov_home, project="alpha", run=False)
        self.assertGreaterEqual(scale_res["checked"], 1052)
        self.assertEqual([x["id"] for x in scale_res["newly_stale"]], [dep_t_sup["id"]])
        self.assertEqual(scale_res["newly_stale"][0]["stale_reason"], "dependency_stale")



if __name__ == "__main__":
    unittest.main(verbosity=2)
