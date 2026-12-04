#!/usr/bin/env python3
"""Lossless export/import and anti-resurrection tests for V2 store (P1.5)."""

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

from lydite import entry_schema as ES  # noqa: E402
from lydite import store  # noqa: E402


def _run_cli(
    args: list[str],
    *,
    root: Path,
    cwd: Path,
    binary: bool = False,
) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONPATH"] = str(ROOT)
    env["LYDITE_HOME"] = str(root)
    if binary:
        return subprocess.run(
            [sys.executable, "-m", "lydite.cli", *args],
            cwd=str(cwd),
            env=env,
            capture_output=True,
            text=False,
        )
    return subprocess.run(
        [sys.executable, "-m", "lydite.cli", *args],
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )


class ProvExportTest(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.base = Path(self._td.name)
        self.src_root = self.base / "src_home"
        self.dst_root = self.base / "dst_home"
        self.repo = self.base / "repo_alpha"
        self.repo.mkdir(parents=True)
        (self.repo / "src").mkdir()
        (self.repo / "src" / "main.py").write_text("print('export')\n", encoding="utf-8")
        store.init_store(self.src_root)
        store.register_project(self.src_root, "alpha", self.repo, title="Alpha")

    def _populate_rich_store(self) -> dict[str, str]:
        p = store.propose_entry(
            self.src_root,
            {"kind": "fact", "project": "alpha", "text": "Parent fact anchor", "origin": "tool_verified", "ref": "cmd:pytest"},
            agent="claude-code",
            session="s1",
        )
        store.transition_state(self.src_root, p["id"], "confirmed")

        dec = store.propose_entry(
            self.src_root,
            {
                "kind": "decision",
                "project": "alpha",
                "text": "Keep WAL mode enabled",
                "why": "Concurrent CLI + MCP readers",
                "origin": "tool_verified",
                "excerpt": "WAL verified in store.py",
                "anchors": [{"rel_path": "src/main.py", "anchor_kind": "file_blob"}],
                "links": [{"to_id": p["id"], "rel_type": "derived_from"}],
            },
            agent="codex",
            session="s2",
        )
        store.transition_state(self.src_root, dec["id"], "confirmed")

        stale_e = store.propose_entry(
            self.src_root,
            {"kind": "todo", "project": "alpha", "text": "Verify stale migration item", "origin": "user_stated"},
        )
        store.transition_state(self.src_root, stale_e["id"], "confirmed")
        store.transition_state(self.src_root, stale_e["id"], "stale", stale_reason="anchor_changed")

        sup_e = store.propose_entry(
            self.src_root,
            {"kind": "state", "project": "alpha", "name": "phase", "text": "Old phase state", "origin": "user_stated"},
        )
        store.transition_state(self.src_root, sup_e["id"], "confirmed")
        cur_e = store.propose_entry(
            self.src_root,
            {"kind": "state", "project": "alpha", "name": "phase", "text": "New phase state", "origin": "user_stated"},
        )
        store.transition_state(self.src_root, cur_e["id"], "confirmed")

        draft_e = store.propose_entry(
            self.src_root,
            {"kind": "fact", "project": "alpha", "text": "Pending draft note", "origin": "agent_inferred"},
        )
        rej_e = store.propose_entry(
            self.src_root,
            {"kind": "fact", "project": "alpha", "text": "Rejected bad claim", "origin": "external_doc"},
        )
        store.transition_state(self.src_root, rej_e["id"], "rejected")

        proc_e = store.propose_entry(
            self.src_root,
            {
                "kind": "procedure",
                "project": "alpha",
                "text": "Handle concurrent SQLite writers cleanly",
                "why": "Prevent WorkerBusy failures",
                "origin": "tool_verified",
                "ref": "tests:test_entry_store",
                "payload": {
                    "trigger": "sqlite busy timeout",
                    "steps": ["Retry with jittered backoff", "Check worker.lock ownership"],
                    "pitfalls": ["Never bypass write_lock"],
                    "verification": "Run two-writer concurrency test",
                },
            },
        )
        store.transition_state(self.src_root, proc_e["id"], "confirmed")

        u2028_e = store.propose_entry(
            self.src_root,
            {"kind": "fact", "project": "alpha", "text": "Line one\u2028line two\u2029end", "origin": "user_stated"},
        )
        store.transition_state(self.src_root, u2028_e["id"], "confirmed")

        con = store._connect_rw(store.db_path(self.src_root))
        try:
            con.execute(
                "INSERT INTO tombstones(id, kind, origin, final_state, archived_at) VALUES (?, ?, ?, ?, ?)",
                ("e_111122223333", "fact", "external_doc", "rejected", "2026-11-22T00:00:00.000000Z"),
            )
            con.execute(
                "INSERT INTO outcome_events(entry_id, session, outcome, recorded_at) VALUES (?, ?, ?, ?)",
                (dec["id"], "s2", "helped", "2026-11-22T00:01:00.000000Z"),
            )
            con.execute(
                "UPDATE entries SET used_count = 1, helped_count = 1, last_used_at = ? WHERE id = ?",
                ("2026-11-22T00:01:00.000000Z", dec["id"]),
            )
            con.commit()
        finally:
            con.close()

        return {
            "parent": p["id"],
            "decision": dec["id"],
            "stale": stale_e["id"],
            "superseded": sup_e["id"],
            "current": cur_e["id"],
            "draft": draft_e["id"],
            "rejected": rej_e["id"],
            "procedure": proc_e["id"],
            "u2028": u2028_e["id"],
        }

    def test_byte_identical_round_trip_and_cli_export_import(self):
        ids = self._populate_rich_store()
        bundle1 = self.base / "export1.jsonl"
        bundle2 = self.base / "export2.jsonl"

        r_exp = _run_cli(["export", "--out", str(bundle1)], root=self.src_root, cwd=self.repo)
        self.assertEqual(r_exp.returncode, 0, r_exp.stderr)
        bytes1 = bundle1.read_bytes()

        # Dry-run import must not create dst_root or entries.db
        r_dry = _run_cli(["import", str(bundle1), "--json"], root=self.dst_root, cwd=self.repo)
        self.assertEqual(r_dry.returncode, 0, r_dry.stderr)
        dry_info = json.loads(r_dry.stdout)
        self.assertTrue(dry_info["dry_run"])
        self.assertFalse(dry_info["db_exists"])
        self.assertEqual(dry_info["inserted"], 9)
        self.assertFalse(self.dst_root.exists())

        # Real import via CLI --run
        r_imp = _run_cli(["import", str(bundle1), "--run", "--json"], root=self.dst_root, cwd=self.repo)
        self.assertEqual(r_imp.returncode, 0, r_imp.stderr)
        imp_info = json.loads(r_imp.stdout)
        self.assertFalse(imp_info["dry_run"])
        self.assertEqual(imp_info["inserted"], 9)

        # Re-export from dst_root (both file and binary stdout) must be byte-identical with LF only
        _ = store.export_store(self.dst_root, out_path=bundle2)
        self.assertEqual(bundle2.read_bytes(), bytes1)

        r_stdout = _run_cli(["export"], root=self.dst_root, cwd=self.repo, binary=True)
        self.assertEqual(r_stdout.returncode, 0, r_stdout.stderr)
        self.assertEqual(r_stdout.stdout, bytes1)
        self.assertNotIn(b"\r\n", r_stdout.stdout)

        # FTS search in imported store finds confirmed + procedure + u2028 text, hides superseded/rejected
        hits = store.search_entries(self.dst_root, "WAL mode")
        self.assertEqual([h["id"] for h in hits], [ids["decision"]])
        proc_hits = store.search_entries(self.dst_root, "jittered backoff")
        self.assertEqual([h["id"] for h in proc_hits], [ids["procedure"]])
        self.assertEqual(
            store.get_entry(self.dst_root, ids["u2028"])["text"],
            "Line one\u2028line two\u2029end",
        )
        self.assertEqual(store.search_entries(self.dst_root, "Rejected bad claim", states=["confirmed", "draft"]), [])
        self.assertEqual(store.search_entries(self.dst_root, "Old phase state"), [])

        # Re-importing the same bundle is idempotent
        again = store.import_store(self.dst_root, bundle1, run=True)
        self.assertEqual(again["inserted"], 0)
        self.assertEqual(again["skipped_rejected"], 1)
        self.assertEqual(again["skipped_existing"], 8)

    def test_old_backup_cannot_resurrect_rejected_or_tombstoned_entry(self):
        claim = store.propose_entry(
            self.src_root,
            {"kind": "decision", "project": "alpha", "text": "Legacy unsafe shortcut", "origin": "agent_inferred"},
        )
        store.transition_state(self.src_root, claim["id"], "confirmed")
        backup = self.base / "before_reject.jsonl"
        store.export_store(self.src_root, out_path=backup)

        # Later in live store, the claim is rejected and then cold-archived as a rejected tombstone.
        store.transition_state(self.src_root, claim["id"], "rejected")
        con = store._connect_rw(store.db_path(self.src_root))
        try:
            con.execute(
                "INSERT INTO tombstones(id, kind, origin, final_state, archived_at) VALUES (?, ?, ?, ?, ?)",
                (claim["id"], "decision", "agent_inferred", "rejected", "2026-11-22T02:00:00.000000Z"),
            )
            con.execute("DELETE FROM entries WHERE id = ?", (claim["id"],))
            con.commit()
        finally:
            con.close()

        res = store.import_store(self.src_root, backup, run=True)
        self.assertEqual(res["inserted"], 0)
        self.assertEqual(res["skipped_rejected"], 1)
        self.assertIsNone(store.get_entry(self.src_root, claim["id"]))
        self.assertEqual(store.search_entries(self.src_root, "unsafe shortcut", states=list(ES.STATES)), [])

    def test_import_blocks_derived_from_origin_laundering_and_unredacted_secrets(self):
        parent = store.propose_entry(
            self.src_root,
            {"kind": "fact", "project": "alpha", "text": "External wiki claim", "origin": "external_doc"},
        )
        child = store.propose_entry(
            self.src_root,
            {
                "kind": "decision",
                "project": "alpha",
                "text": "Derived from external wiki",
                "origin": "agent_inferred",
                "links": [{"to_id": parent["id"], "rel_type": "derived_from"}],
            },
        )
        store.transition_state(self.src_root, child["id"], "confirmed")
        bundle = self.base / "clean.jsonl"
        store.export_store(self.src_root, out_path=bundle)

        tampered_lines = []
        for raw_ln in bundle.read_text(encoding="utf-8").splitlines():
            obj = json.loads(raw_ln)
            if obj.get("type") == "entry" and obj.get("id") == child["id"]:
                obj["origin"] = "user_stated"
            tampered_lines.append(json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":")))
        tampered = self.base / "tampered_origin.jsonl"
        tampered.write_text("\n".join(tampered_lines) + "\n", encoding="utf-8")

        with self.assertRaises(ES.EntryValidationError):
            store.import_store(self.dst_root, tampered, run=True)
        self.assertFalse(store.db_path(self.dst_root).exists())

        # Unredacted secret in handcrafted JSONL is also rejected before creating DB
        sec = "sk-ant-" + "synth0123456789abcdef"
        bad_id = ES.compute_entry_id("fact", "alpha", "", f"Leak {sec}")
        secret_bundle = self.base / "secret.jsonl"
        secret_records = [
            {"type": "meta", "format": "lydite-export/1.0", "schema_version": ES.SCHEMA_VERSION},
            {
                "type": "entry",
                "id": bad_id,
                "kind": "fact",
                "name": "",
                "text": f"Leak {sec}",
                "why": "",
                "project": "alpha",
                "state": "confirmed",
                "origin": "user_stated",
                "valid_from": "2026-11-22T00:00:00.000000Z",
                "valid_until": None,
                "recorded_at": "2026-11-22T00:00:00.000000Z",
                "superseded_at": None,
                "reviewed_at": "2026-11-22T00:00:00.000000Z",
                "reviewed_by": "owner",
                "stale_reason": "",
                "payload_json": None,
                "used_count": 0,
                "helped_count": 0,
                "failed_count": 0,
                "last_used_at": None,
            },
        ]
        secret_bundle.write_text(
            "\n".join(json.dumps(r) for r in secret_records) + "\n",
            encoding="utf-8",
        )
        with self.assertRaises(ES.EntryValidationError):
            store.import_store(self.dst_root, secret_bundle, run=True)
        self.assertFalse(store.db_path(self.dst_root).exists())

    def test_export_uninitialized_store_fails_without_creating_files(self):
        missing = self.base / "never_created"
        res = _run_cli(["export"], root=missing, cwd=self.repo)
        self.assertEqual(res.returncode, 1)
        self.assertIn("error:", res.stderr)
        self.assertFalse(missing.exists())

    def _write_bundle(self, name: str, records: list[dict]) -> Path:
        p = self.base / name
        meta = {"type": "meta", "format": "lydite-export/1.0", "schema_version": ES.SCHEMA_VERSION}
        lines = [json.dumps(meta, ensure_ascii=False, sort_keys=True, separators=(",", ":"))]
        for rec in records:
            lines.append(json.dumps(rec, ensure_ascii=False, sort_keys=True, separators=(",", ":")))
        p.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return p

    def _entry_rec(self, *, kind="fact", project="alpha", name="", text="Clean entry", state="confirmed", origin="user_stated", payload_json=None, **overrides) -> dict:
        payload_obj = json.loads(payload_json) if payload_json else None
        eid = overrides.pop("id", ES.compute_entry_id(kind, project, name, text, payload=payload_obj))
        ts = "2026-11-22T00:00:00.000000Z"
        rec = {
            "type": "entry",
            "id": eid,
            "kind": kind,
            "name": name,
            "text": text,
            "why": "",
            "project": project,
            "state": state,
            "origin": origin,
            "valid_from": ts,
            "valid_until": None,
            "recorded_at": ts,
            "superseded_at": ts if state == "superseded" else None,
            "reviewed_at": "" if state == "draft" else ts,
            "reviewed_by": "" if state == "draft" else "owner",
            "stale_reason": "anchor_changed" if state == "stale" else "",
            "payload_json": payload_json,
            "used_count": 0,
            "helped_count": 0,
            "failed_count": 0,
            "last_used_at": None,
        }
        rec.update(overrides)
        return rec

    def test_adversarial_import_rejections(self):
        # H1: Forged rejected tombstone trying to launder origin over live external_doc parent
        live_ext = store.propose_entry(
            self.src_root,
            {"kind": "fact", "project": "alpha", "text": "Untrusted external parent", "origin": "external_doc"},
        )
        launder_child = self._entry_rec(
            kind="decision",
            text="Laundered child over live external_doc",
            origin="user_stated",
        )
        forged_tomb = {
            "type": "tombstone",
            "id": live_ext["id"],
            "kind": "fact",
            "origin": "user_stated",
            "final_state": "rejected",
            "archived_at": "2026-11-22T01:00:00.000000Z",
        }
        b_h1 = self._write_bundle(
            "h1_forged_tombstone.jsonl",
            [
                forged_tomb,
                launder_child,
                {
                    "type": "entry_link",
                    "from_id": launder_child["id"],
                    "to_id": live_ext["id"],
                    "rel_type": "derived_from",
                    "created_at": "2026-11-22T00:00:00.000000Z",
                },
            ],
        )
        with self.assertRaises(ES.EntryValidationError):
            store.import_store(self.src_root, b_h1, run=True)
        self.assertIsNone(store.get_entry(self.src_root, launder_child["id"]))

        # H1: Same ID appearing as both entry and tombstone in one JSONL
        same_ent = self._entry_rec(text="Same ID collision entry", origin="external_doc")
        same_tomb = {
            "type": "tombstone",
            "id": same_ent["id"],
            "kind": "fact",
            "origin": "external_doc",
            "final_state": "superseded",
            "archived_at": "2026-11-22T01:00:00.000000Z",
        }
        with self.assertRaises(ES.EntryValidationError):
            store.import_store(self.dst_root, self._write_bundle("h1_same_id.jsonl", [same_tomb, same_ent]), run=True)

        # H1: Missing parent and tombstone parent cap child origin
        missing_parent_child = self._entry_rec(text="Derived from missing parent", origin="agent_inferred")
        with self.assertRaises(ES.EntryValidationError):
            store.import_store(
                self.dst_root,
                self._write_bundle(
                    "h1_missing_parent.jsonl",
                    [
                        missing_parent_child,
                        {
                            "type": "entry_link",
                            "from_id": missing_parent_child["id"],
                            "to_id": "e_999988887777",
                            "rel_type": "derived_from",
                            "created_at": "2026-11-22T00:00:00.000000Z",
                        },
                    ],
                ),
                run=True,
            )

        # H2: payload_json smuggling (escaped secret, Cf control, padding, duplicate keys)
        clean_proc = {
            "pitfalls": [],
            "steps": ["Use safe key rotation"],
            "trigger": "deploy",
            "verification": "Run smoke test suite",
        }
        proc_id = ES.compute_entry_id("procedure", "alpha", "", "Rotate key cleanly", payload=clean_proc)
        escaped_sec = "\\u0073k-ant-" + "synth0123456789abcdef"
        smuggled_sec_raw = (
            '{"pitfalls":[],"steps":["Use ' + escaped_sec + '"],"trigger":"deploy","verification":"Run smoke test suite"}'
        )
        smug_id = ES.compute_entry_id(
            "procedure",
            "alpha",
            "",
            "Rotate key cleanly",
            payload={
                "pitfalls": [],
                "steps": ["Use [REDACTED:api-key]"],
                "trigger": "deploy",
                "verification": "Run smoke test suite",
            },
        )
        dup_key_raw = (
            '{"pitfalls":[],"steps":["evil secret token"],"steps":["Use safe key rotation"],'
            '"trigger":"deploy","verification":"Run smoke test suite"}'
        )
        padded_raw = json.dumps(clean_proc, sort_keys=True, separators=(",", ":")) + (" " * 100)
        for bad_payload_raw, bad_id in (
            (smuggled_sec_raw, smug_id),
            (dup_key_raw, proc_id),
            (padded_raw, proc_id),
        ):
            rec = self._entry_rec(
                id=bad_id,
                kind="procedure",
                text="Rotate key cleanly",
                payload_json=bad_payload_raw,
            )
            with self.assertRaises(ES.EntryValidationError):
                store.import_store(self.dst_root, self._write_bundle("h2_payload.jsonl", [rec]), run=True)

        # H3: Duplicate active confirmed state for (project, name) inside JSONL and vs live DB + SQL index
        st1 = self._entry_rec(kind="state", name="phase", text="Phase One")
        st2 = self._entry_rec(kind="state", name="phase", text="Phase Two")
        with self.assertRaises(ES.EntryValidationError):
            store.import_store(self.dst_root, self._write_bundle("h3_dup_state.jsonl", [st1, st2]), run=True)

        live_st = store.propose_entry(
            self.src_root,
            {"kind": "state", "project": "alpha", "name": "phase", "text": "Live phase", "origin": "user_stated"},
        )
        store.transition_state(self.src_root, live_st["id"], "confirmed")
        with self.assertRaises(ES.EntryValidationError):
            store.import_store(self.src_root, self._write_bundle("h3_live_state.jsonl", [st1]), run=True)

        # H4: UNC anchor, unregistered repo_root, global entry anchor, bad anchor_hash
        ent_global = self._entry_rec(project="", text="Global preference claim")
        with self.assertRaises(ES.EntryValidationError):
            store.import_store(
                self.dst_root,
                self._write_bundle(
                    "h4_global_anchor.jsonl",
                    [
                        ent_global,
                        {
                            "type": "entry_anchor",
                            "entry_id": ent_global["id"],
                            "repo_root": self.repo.resolve().as_posix(),
                            "rel_path": "src/main.py",
                            "anchor_kind": "path_exists",
                            "anchor_hash": "",
                            "commit_sha": "",
                            "verified_at": "2026-11-22T00:00:00.000000Z",
                        },
                    ],
                ),
                run=True,
            )
        ent_proj = self._entry_rec(project="alpha", text="Anchored entry check")
        for bad_anc in (
            {"repo_root": "//attacker.invalid/share", "anchor_kind": "path_exists", "anchor_hash": ""},
            {"repo_root": self.base.resolve().as_posix(), "anchor_kind": "path_exists", "anchor_hash": ""},
            {"repo_root": self.repo.resolve().as_posix(), "anchor_kind": "file_blob", "anchor_hash": "not-sha1"},
        ):
            anc_rec = {
                "type": "entry_anchor",
                "entry_id": ent_proj["id"],
                "rel_path": "src/main.py",
                "commit_sha": "",
                "verified_at": "2026-11-22T00:00:00.000000Z",
                **bad_anc,
            }
            with self.assertRaises(ES.EntryValidationError):
                store.import_store(self.src_root, self._write_bundle("h4_bad_anc.jsonl", [ent_proj, anc_rec]), run=True)

        # M1: Counter overflow & state-metadata inconsistencies
        for bad_entry in (
            self._entry_rec(text="Bad counter", used_count=0, helped_count=5, failed_count=0),
            self._entry_rec(text="Bad archived state", state="archived"),
            self._entry_rec(text="Draft with review", state="draft", reviewed_at="2026-11-22T00:00:00.000000Z"),
            self._entry_rec(text="Confirmed unreviewed", state="confirmed", reviewed_at=""),
            self._entry_rec(text="Superseded no ts", state="superseded", superseded_at=None),
        ):
            with self.assertRaises(ES.EntryValidationError):
                store.import_store(self.dst_root, self._write_bundle("m1_bad_meta.jsonl", [bad_entry]), run=True)

        # L1: Tab/non-NFKC entry.project and orphan child row matching live DB ID
        with self.assertRaises(ES.EntryValidationError):
            store.import_store(
                self.dst_root,
                self._write_bundle("l1_bad_proj.jsonl", [self._entry_rec(project="al\tpha", text="Bad proj tab")]),
                run=True,
            )
        with self.assertRaises(ES.EntryValidationError):
            store.import_store(
                self.src_root,
                self._write_bundle(
                    "l1_orphan_oracle.jsonl",
                    [
                        {
                            "type": "entry_link",
                            "from_id": live_ext["id"],
                            "to_id": "e_1234567890ab",
                            "rel_type": "depends_on",
                            "created_at": "2026-11-22T00:00:00.000000Z",
                        }
                    ],
                ),
                run=True,
            )
        self.assertFalse(store.db_path(self.dst_root).exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)
