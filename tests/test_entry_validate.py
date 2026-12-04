#!/usr/bin/env python3
"""Security, redaction, and admission-gate tests for V2 entry writes (P1.3)."""

import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from lydite import entry_schema as ES  # noqa: E402
from lydite import store  # noqa: E402


def _fake_secrets():
    return {
        "anthropic": "sk-ant-" + "synth0123456789abcdef",
        "github": "ghp_" + "0123456789abcdefghij0123",
        "aws": "AKIA" + "0123456789ABCDEF",
        "email": "alice" + "@private-corp.internal",
    }


class EntryValidateTest(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.base = Path(self._td.name)
        self.root = self.base / "prov_home"
        self.repo = self.base / "repo_alpha"
        self.outside = self.base / "outside_repo"
        self.repo.mkdir(parents=True)
        self.outside.mkdir(parents=True)
        (self.repo / "src").mkdir()
        (self.repo / "src" / "app.py").write_text("print('ok')\n", encoding="utf-8")
        (self.repo / "src" / "other.py").write_text("print('other')\n", encoding="utf-8")
        (self.outside / "secret.txt").write_text("secret\n", encoding="utf-8")
        store.init_store(self.root)
        store.register_project(self.root, "alpha", self.repo, title="Alpha")

    def test_redacts_secrets_before_id_hash_and_db_storage(self):
        sec = _fake_secrets()
        raw_res = store.propose_entry(
            self.root,
            {
                "kind": "procedure",
                "project": "alpha",
                "text": f"Rotate {sec['anthropic']} cleanly",
                "why": f"Notify {sec['email']}",
                "excerpt": f"Saw {sec['github']}",
                "payload": {
                    "trigger": f"401 from {sec['aws']}",
                    "steps": [f"Revoke {sec['github']}", "Issue replacement"],
                    "pitfalls": [f"Never commit {sec['anthropic']}"],
                    "verification": f"Verify curl without {sec['aws']} returns 200",
                },
            },
            agent="claude-code",
            session="s1",
        )
        redacted_res = store.propose_entry(
            self.root,
            {
                "kind": "procedure",
                "project": "alpha",
                "text": "Rotate [REDACTED:api-key] cleanly",
                "why": "Notify [REDACTED:email]",
                "excerpt": "Saw [REDACTED:token]",
                "payload": {
                    "trigger": "401 from [REDACTED:aws-key]",
                    "steps": ["Revoke [REDACTED:token]", "Issue replacement"],
                    "pitfalls": ["Never commit [REDACTED:api-key]"],
                    "verification": "Verify curl without [REDACTED:aws-key] returns 200",
                },
            },
            agent="codex",
            session="s2",
        )
        self.assertEqual(raw_res["id"], redacted_res["id"])
        db_bytes = store.db_path(self.root).read_bytes()
        for val in sec.values():
            self.assertNotIn(val.encode("utf-8"), db_bytes)
        entry = store.get_entry(self.root, raw_res["id"])
        self.assertEqual(len(entry["sources"]), 2)
        self.assertIn("[REDACTED:api-key]", entry["text"])

    def test_confirmed_entry_is_immutable_against_reproposal_mutations(self):
        r1 = store.propose_entry(
            self.root,
            {
                "kind": "decision",
                "project": "alpha",
                "text": "Pin app anchor",
                "origin": "agent_inferred",
                "anchors": [{"rel_path": "src/app.py", "anchor_kind": "file_blob"}],
            },
            agent="claude-code",
            session="s1",
        )
        store.transition_state(self.root, r1["id"], "confirmed")
        before = store.get_entry(self.root, r1["id"])

        r2 = store.propose_entry(
            self.root,
            {
                "kind": "decision",
                "project": "alpha",
                "text": "Pin app anchor",
                "origin": "external_doc",
                "valid_until": "2026-12-31T00:00:00Z",
                "anchors": [{"rel_path": "src/other.py", "anchor_kind": "file_blob"}],
                "links": [{"to_id": "e_1234567890ab", "rel_type": "depends_on"}],
            },
            agent="codex",
            session="s2",
            via_mcp=True,
        )
        self.assertEqual(r2["status"], "source_added")
        after = store.get_entry(self.root, r1["id"])
        self.assertEqual(after["origin"], before["origin"])
        self.assertEqual(after["valid_until"], before["valid_until"])
        self.assertEqual(after["anchors"], before["anchors"])
        self.assertEqual(after["links"], before["links"])
        self.assertEqual(len(after["sources"]), 2)

    def test_anchor_membership_traversal_and_symlink_guards(self):
        for bad_anchor in (
            {"repo_root": str(self.outside), "rel_path": "secret.txt", "anchor_kind": "file_blob"},
            {"rel_path": "../outside_repo/secret.txt", "anchor_kind": "file_blob"},
            {"rel_path": "src/missing.py", "anchor_kind": "file_blob"},
            {"rel_path": str((self.repo / "src" / "app.py").resolve()), "anchor_kind": "file_blob"},
        ):
            with self.subTest(bad_anchor=bad_anchor):
                with self.assertRaises(ES.EntryValidationError):
                    store.propose_entry(
                        self.root,
                        {"kind": "fact", "project": "alpha", "text": "Bad anchor", "anchors": [bad_anchor]},
                    )

        link_path = self.repo / "src" / "link_outside.txt"
        try:
            os.symlink(self.outside / "secret.txt", link_path)
        except OSError:
            self.skipTest("symlink creation requires elevated privilege on this host")
            with self.assertRaises(ES.EntryValidationError):
                store.propose_entry(
                    self.root,
                    {
                        "kind": "fact",
                        "project": "alpha",
                        "text": "Symlink anchor",
                        "anchors": [{"rel_path": "src/link_outside.txt", "anchor_kind": "file_blob"}],
                    },
                )

    def test_cf_cc_stripped_before_redaction_and_field_sanitization(self):
        sec = _fake_secrets()
        stealth_key = "sk-ant-\u200b" + sec["anthropic"][len("sk-ant-"):]
        r_stealth = store.propose_entry(
            self.root,
            {"kind": "fact", "project": "alpha", "text": f"Never leak {stealth_key}"},
            agent="claude",
            session="s1",
        )
        r_clean = store.propose_entry(
            self.root,
            {"kind": "fact", "project": "alpha", "text": "Never leak [REDACTED:api-key]"},
            agent="codex",
            session="s2",
        )
        self.assertEqual(r_stealth["id"], r_clean["id"])
        db_bytes = store.db_path(self.root).read_bytes()
        self.assertNotIn(sec["anthropic"].encode("utf-8"), db_bytes)

        with self.assertRaises(ES.EntryValidationError):
            store.propose_entry(
                self.root,
                {"kind": "fact", "project": "alpha", "text": "Bad agent"},
                agent="clau\u200bde",
            )
        with self.assertRaises(ES.EntryValidationError):
            store.propose_entry(
                self.root,
                {"kind": "fact", "project": "alpha", "text": "Bad session"},
                session="s\u200b1",
            )

        with self.assertRaises(ES.EntryValidationError):
            store.propose_entry(
                self.root,
                {"kind": "fact", "project": "al\u200bpha", "text": "Bad project"},
            )

        with self.assertRaises(ES.EntryValidationError):
            store.propose_entry(
                self.root,
                {
                    "kind": "fact",
                    "project": "alpha",
                    "text": "Invisible ref",
                    "origin": "tool_verified",
                    "ref": "\u200b\u2060",
                },
                via_mcp=True,
            )

        r_ref = store.propose_entry(
            self.root,
            {
                "kind": "fact",
                "project": "alpha",
                "text": "Redacted ref",
                "origin": "tool_verified",
                "ref": f"See\u200b {sec['github']}",
            },
            via_mcp=True,
        )
        entry = store.get_entry(self.root, r_ref["id"])
        self.assertEqual(entry["sources"][0]["ref"], "See [REDACTED:token]")
        self.assertNotIn(sec["github"].encode("utf-8"), store.db_path(self.root).read_bytes())

    def test_rel_path_ads_reserved_names_and_repo_root_traversal(self):
        for bad_rel in (
            "app.py:hidden",
            "src/app.py.",
            "src/app.py ",
            " src/app.py",
            "CON.txt",
            "src/con .txt",
            "src/nul",
        ):
            with self.subTest(bad_rel=bad_rel):
                with self.assertRaises(ES.EntryValidationError):
                    ES.validate_rel_path(bad_rel)

        with self.assertRaises(ES.EntryValidationError):
            store.propose_entry(
                self.root,
                {
                    "kind": "fact",
                    "project": "alpha",
                    "text": "Parent traversal repo_root",
                    "anchors": [
                        {
                            "repo_root": str(self.repo / ".." / "outside_repo"),
                            "rel_path": "secret.txt",
                            "anchor_kind": "file_blob",
                        }
                    ],
                },
            )

        self.assertEqual(store.resolve_project(self.root, self.repo / "src" / ".."), "alpha")
        old_cwd = os.getcwd()
        try:
            os.chdir(self.repo / "src")
            self.assertEqual(store.resolve_project(self.root, Path(".")), "alpha")
        finally:
            os.chdir(old_cwd)

    def test_superseded_reopen_anti_laundering_and_archived_block(self):
        parent = store.propose_entry(
            self.root,
            {"kind": "fact", "project": "alpha", "text": "Untrusted doc claim", "origin": "external_doc"},
        )
        child = store.propose_entry(
            self.root,
            {
                "kind": "decision",
                "project": "alpha",
                "text": "Child decision from doc",
                "origin": "user_stated",
                "anchors": [{"rel_path": "src/app.py", "anchor_kind": "file_blob"}],
                "links": [{"to_id": parent["id"], "rel_type": "derived_from"}],
            },
        )
        self.assertEqual(child["origin"], "external_doc")
        self.assertTrue(child["origin_clamped"])
        store.transition_state(self.root, child["id"], "confirmed")
        store.transition_state(self.root, child["id"], "superseded")

        reopened = store.propose_entry(
            self.root,
            {
                "kind": "decision",
                "project": "alpha",
                "text": "Child decision from doc",
                "origin": "user_stated",
                "why": "Reopened with new rationale",
                "anchors": [{"rel_path": "src/other.py", "anchor_kind": "file_blob"}],
            },
        )
        self.assertEqual(reopened["status"], "reopened_draft")
        self.assertEqual(reopened["origin"], "external_doc")
        self.assertTrue(reopened["origin_clamped"])
        reloaded = store.get_entry(self.root, child["id"])
        self.assertEqual(reloaded["why"], "Reopened with new rationale")
        self.assertEqual([a["rel_path"] for a in reloaded["anchors"]], ["src/other.py"])
        self.assertEqual([(lk["to_id"], lk["rel_type"]) for lk in reloaded["links"]], [(parent["id"], "derived_from")])

        con = store._connect_rw(store.db_path(self.root))
        try:
            con.execute("UPDATE entries SET state = 'archived' WHERE id = ?", (child["id"],))
            con.commit()
        finally:
            con.close()
        with self.assertRaises(store.StoreError):
            store.propose_entry(
                self.root,
                {"kind": "decision", "project": "alpha", "text": "Child decision from doc", "origin": "user_stated"},
            )

    def test_parent_draft_origin_downgrade_cascades_to_derived_children(self):
        p = store.propose_entry(
            self.root,
            {"kind": "fact", "project": "alpha", "text": "Parent fact v1", "origin": "user_stated"},
            agent="a1",
            session="s1",
        )
        c1 = store.propose_entry(
            self.root,
            {
                "kind": "decision",
                "project": "alpha",
                "text": "Child derived from p",
                "origin": "user_stated",
                "links": [{"to_id": p["id"], "rel_type": "derived_from"}],
            },
            agent="a1",
            session="s1",
        )
        c2 = store.propose_entry(
            self.root,
            {
                "kind": "todo",
                "project": "alpha",
                "text": "Grandchild derived from c1",
                "origin": "user_stated",
                "links": [{"to_id": c1["id"], "rel_type": "derived_from"}],
            },
            agent="a1",
            session="s1",
        )
        self.assertEqual(c1["origin"], "user_stated")
        self.assertEqual(c2["origin"], "user_stated")

        p2 = store.propose_entry(
            self.root,
            {"kind": "fact", "project": "alpha", "text": "Parent fact v1", "origin": "external_doc"},
            agent="a2",
            session="s2",
            via_mcp=True,
        )
        self.assertEqual(p2["origin"], "external_doc")
        self.assertEqual(store.get_entry(self.root, c1["id"])["origin"], "external_doc")
        self.assertEqual(store.get_entry(self.root, c2["id"])["origin"], "external_doc")

    def test_secondary_proposal_on_draft_freezes_anchors_and_non_derived_links(self):
        target = store.propose_entry(
            self.root,
            {"kind": "fact", "project": "alpha", "text": "Existing target", "origin": "agent_inferred"},
        )
        d1 = store.propose_entry(
            self.root,
            {
                "kind": "decision",
                "project": "alpha",
                "text": "Draft freezes anchors",
                "origin": "agent_inferred",
                "anchors": [{"rel_path": "src/app.py", "anchor_kind": "file_blob"}],
            },
            agent="a1",
            session="s1",
        )
        d2 = store.propose_entry(
            self.root,
            {
                "kind": "decision",
                "project": "alpha",
                "text": "Draft freezes anchors",
                "origin": "agent_inferred",
                "anchors": [{"rel_path": "src/other.py", "anchor_kind": "file_blob"}],
                "links": [{"to_id": target["id"], "rel_type": "supersedes"}],
            },
            agent="a2",
            session="s2",
        )
        self.assertEqual(d2["status"], "updated_draft")
        loaded = store.get_entry(self.root, d1["id"])
        self.assertEqual([a["rel_path"] for a in loaded["anchors"]], ["src/app.py"])
        self.assertEqual(loaded["links"], [])

    def test_connect_ro_with_hash_in_provenance_home_creates_no_stray_file(self):
        hash_root = self.base / "dir#hash" / "prov"
        store.init_store(hash_root)
        store.register_project(hash_root, "beta", self.repo, title="Beta")
        res = store.propose_entry(
            hash_root,
            {"kind": "fact", "project": "beta", "text": "Hash path safe lookup"},
        )
        store.transition_state(hash_root, res["id"], "confirmed")
        hits = store.search_entries(hash_root, "Hash path", project="beta")
        self.assertEqual([h["id"] for h in hits], [res["id"]])
        self.assertFalse((self.base / "dir").exists())

    def test_search_valid_until_stale_fts_keys_bm25_and_validation(self):
        expired = store.propose_entry(
            self.root,
            {
                "kind": "fact",
                "project": "alpha",
                "text": "Quartz expired claim",
                "valid_from": "2019-01-01T00:00:00Z",
                "valid_until": "2020-01-01T00:00:00Z",
            },
        )
        store.transition_state(self.root, expired["id"], "confirmed")

        stale_e = store.propose_entry(
            self.root,
            {"kind": "fact", "project": "alpha", "text": "Quartz stale claim"},
        )
        store.transition_state(self.root, stale_e["id"], "confirmed")
        store.transition_state(self.root, stale_e["id"], "stale", stale_reason="anchor_changed")

        stale_hits = store.search_entries(self.root, "Quartz", states=["confirmed", "stale"])
        self.assertEqual([h["id"] for h in stale_hits], [stale_e["id"]])

        p_low = store.propose_entry(
            self.root,
            {
                "kind": "procedure",
                "project": "alpha",
                "text": "Run smoke build",
                "why": "Fast feedback",
                "payload": {
                    "trigger": "xyz",
                    "steps": ["alpha_step", "cobaltverify check"],
                    "verification": "verify_token check",
                },
            },
        )
        p_mid = store.propose_entry(
            self.root,
            {
                "kind": "fact",
                "project": "alpha",
                "text": "General guidance",
                "why": "cobaltverify in rationale only",
            },
        )
        p_high = store.propose_entry(
            self.root,
            {
                "kind": "fact",
                "project": "alpha",
                "text": "cobaltverify primary rule",
                "why": "Core rule",
            },
        )
        for item in (p_low, p_mid, p_high):
            store.transition_state(self.root, item["id"], "confirmed")

        self.assertEqual(store.search_entries(self.root, "verification"), [])
        self.assertEqual(store.search_entries(self.root, "tr"), [])
        self.assertEqual([h["id"] for h in store.search_entries(self.root, "alpha_step")], [p_low["id"]])

        ranked = store.search_entries(self.root, "cobaltverify")
        self.assertEqual([h["id"] for h in ranked], [p_high["id"], p_mid["id"], p_low["id"]])

        for bad_kw in ({"kinds": "fact"}, {"states": "confirmed"}, {"origins": "user_stated"}):
            with self.subTest(bad_kw=bad_kw):
                with self.assertRaises(ES.EntryValidationError):
                    store.search_entries(self.root, "cobaltverify", **bad_kw)

        self.assertEqual(len(store.search_entries(self.root, "cobaltverify\x00", limit=0)), 1)



if __name__ == "__main__":
    unittest.main(verbosity=2)
