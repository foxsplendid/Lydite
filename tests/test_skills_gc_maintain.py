# -*- coding: utf-8 -*-
"""Comprehensive tests for `prov export-skill`, `prov maintain`, and `prov gc` (P3.3)."""

from __future__ import annotations

import gzip
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from lydite import entry_schema as ES
from lydite import gc, maintain, skills_export, store, transcripts


def _proc_payload(trigger: str, steps: list[str], pitfalls: list[str] | None = None, verification: str = "pytest passes all checks") -> dict:
    return {
        "trigger": trigger,
        "steps": steps,
        "pitfalls": pitfalls or ["Check stderr on Windows"],
        "verification": verification,
    }


def _fake_api_key() -> str:
    return "sk-" + "ant-" + "api03-" + "AbCdEfGhIjKlMnOpQrStUvWxYz123456"


class TestSkillsGcMaintain(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.addCleanup(self.td.cleanup)
        self.base = Path(self.td.name)
        self.root = self.base / "store"
        self.repo = self.base / "work_repo"
        (self.repo / "scripts").mkdir(parents=True)
        self.anchor_file = self.repo / "scripts" / "deploy.py"
        self.anchor_file.write_text("print('deploy v1')\n", encoding="utf-8")
        store.init_store(self.root)
        store.register_project(self.root, "proj", self.repo, title="Demo Project")

    def _run_cli(self, *args: str) -> subprocess.CompletedProcess:
        env = os.environ.copy()
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env["PYTHONPATH"] = str(REPO_ROOT)
        return subprocess.run(
            [sys.executable, "-m", "lydite.cli", "--root", str(self.root), *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=env,
        )

    def test_export_skill_validation_security_and_drift_gates(self):
        proc = store.propose_entry(
            self.root,
            {
                "kind": "procedure",
                "project": "proj",
                "text": "Safe WAL Deployment Checklist",
                "why": "Avoid lock contention on releases",
                "origin": "tool_verified",
                "anchors": [{"repo_root": str(self.repo), "rel_path": "scripts/deploy.py", "anchor_kind": "file_blob"}],
                "payload": _proc_payload(
                    "Deploying Lydite service on Windows",
                    ["Run `prov status` before upgrade", "Run smoke suite with UTF-8 stdio"],
                    ["Never run concurrent writers without C1 lock"],
                    "prov status --json exits 0",
                ),
            },
            agent="codex",
            session="s1",
        )
        # Draft cannot be exported
        out_dir = self.base / "exported_skills" / "safe-wal"
        with self.assertRaises(skills_export.SkillExportError):
            skills_export.export_skill(self.root, proc["id"], out_dir)

        # Non-procedure confirmed entry cannot be exported
        fact = store.propose_entry(self.root, {"kind": "fact", "project": "proj", "text": "Only a fact"})
        store.transition_state(self.root, fact["id"], "confirmed", reviewer="owner")
        with self.assertRaises(skills_export.SkillExportError):
            skills_export.export_skill(self.root, fact["id"], out_dir)

        # Confirm procedure -> export succeeds and validator passes with zero repo_root leak
        store.transition_state(self.root, proc["id"], "confirmed", reviewer="owner")
        res = skills_export.export_skill(self.root, proc["id"], out_dir)
        skill_path = Path(res["out_file"])
        self.assertTrue(skill_path.is_file())
        md = skill_path.read_text(encoding="utf-8")
        self.assertIn("name: safe-wal-deployment-checklist", md)
        self.assertIn("scripts/deploy.py", md)
        self.assertNotIn(str(self.repo).replace("\\", "/").lower(), md.replace("\\", "/").lower())
        self.assertEqual(skills_export.validate_skill_markdown(md, forbidden_paths=[str(self.repo)]), [])

        # Overwrite blocked without --force, allowed with --force
        with self.assertRaises(skills_export.SkillExportError):
            skills_export.export_skill(self.root, proc["id"], out_dir)
        res_force = self._run_cli("export-skill", proc["id"], "--out", str(out_dir), "--name", "wal-check", "--force", "--json")
        self.assertEqual(res_force.returncode, 0, res_force.stderr)
        self.assertEqual(json.loads(res_force.stdout)["skill_name"], "wal-check")

        # Validator catches leaked repo_root or placeholder verification directly
        bad_leak = md + f"\nRepo path: {self.repo}\n"
        self.assertTrue(skills_export.validate_skill_markdown(bad_leak, forbidden_paths=[str(self.repo)]))

        # Anchor drift on disk blocks export immediately via ?mode=ro without needing prior scan
        self.anchor_file.write_text("print('deploy v2 changed')\n", encoding="utf-8")
        with self.assertRaises(skills_export.SkillExportError):
            skills_export.export_skill(self.root, proc["id"], self.base / "exported_skills" / "drifted", force=True)

    def test_gc_dry_run_archive_first_tombstones_cascades_and_no_orphans(self):
        # Create active confirmed, draft, aged rejected, aged superseded, aged expired, and aged drifted-stale
        active_conf = store.propose_entry(
            self.root,
            {
                "kind": "fact",
                "project": "proj",
                "text": "Active confirmed entry stays forever",
                "recorded_at": "2020-01-01T00:00:00.000000Z",
            },
        )
        store.transition_state(self.root, active_conf["id"], "confirmed", reviewer="owner", timestamp="2020-01-02T00:00:00Z")

        active_draft = store.propose_entry(
            self.root,
            {
                "kind": "todo",
                "project": "proj",
                "text": "Old pending draft must never auto-archive",
                "recorded_at": "2020-01-01T00:00:00.000000Z",
            },
        )

        rej = store.propose_entry(
            self.root,
            {
                "kind": "fact",
                "project": "proj",
                "text": "Rejected bad external claim",
                "origin": "external_doc",
                "recorded_at": "2025-01-01T00:00:00.000000Z",
            },
        )
        store.transition_state(self.root, rej["id"], "rejected", reviewer="owner", timestamp="2025-01-02T00:00:00Z")

        # Child derived_from rejected/archived external_doc parent -> must keep origin clamped after GC
        derived = store.propose_entry(
            self.root,
            {
                "kind": "decision",
                "project": "proj",
                "text": "Decision derived from old external claim",
                "why": "Checking tombstone origin monotonicity",
                "origin": "tool_verified",
                "ref": "tool:test#9",
                "links": [{"to_id": rej["id"], "rel_type": "derived_from"}],
            },
            via_mcp=True,
        )
        self.assertEqual(derived["origin"], "external_doc")
        self.assertTrue(derived["origin_clamped"])

        sup = store.propose_entry(
            self.root,
            {
                "kind": "state",
                "name": "stage",
                "project": "proj",
                "text": "old-design-stage",
                "recorded_at": "2025-02-01T00:00:00.000000Z",
            },
        )
        store.transition_state(self.root, sup["id"], "confirmed", reviewer="owner", timestamp="2025-02-02T00:00:00Z")
        sup_new = store.propose_entry(
            self.root,
            {
                "kind": "state",
                "name": "stage",
                "project": "proj",
                "text": "current-implementation-stage",
                "recorded_at": "2026-11-20T00:00:00.000000Z",
            },
        )
        store.transition_state(self.root, sup_new["id"], "confirmed", reviewer="owner", timestamp="2025-02-10T00:00:00Z")

        # Confirmed entry expired > 100 days ago -> pre-scan in gc marks it stale AND archives it!
        exp = store.propose_entry(
            self.root,
            {
                "kind": "fact",
                "project": "proj",
                "text": "UniqueExpiredArchiveNeedle ephemeral temp flag",
                "valid_from": "2025-01-01T00:00:00.000000Z",
                "valid_until": "2025-03-01T00:00:00.000000Z",
                "recorded_at": "2025-01-01T00:00:00.000000Z",
            },
        )
        store.transition_state(self.root, exp["id"], "confirmed", reviewer="owner", timestamp="2025-01-02T00:00:00Z")
        store.record_outcome(self.root, exp["id"], "helped", session="exp-s1")

        # Stale with low_utility reason old enough to archive
        low_u = store.propose_entry(
            self.root,
            {
                "kind": "procedure",
                "project": "proj",
                "text": "Retired flaky deployment script",
                "anchors": [{"repo_root": str(self.repo), "rel_path": "scripts/deploy.py", "anchor_kind": "file_blob"}],
                "payload": _proc_payload("old deploy", ["run old deploy"]),
                "recorded_at": "2025-01-05T00:00:00.000000Z",
            },
        )
        store.transition_state(self.root, low_u["id"], "confirmed", reviewer="owner", timestamp="2025-01-06T00:00:00Z")
        store.transition_state(self.root, low_u["id"], "stale", stale_reason="low_utility", timestamp="2025-01-07T00:00:00Z")

        now_ts = "2026-11-22T12:00:00.000000Z"

        # 1. Dry-run creates no archives directory and mutates no rows
        dry = gc.run_gc(self.root, age_days=90, now=now_ts, run=False)
        self.assertTrue(dry["dry_run"])
        self.assertEqual(dry["pre_scan_newly_stale"], 1)
        self.assertEqual(dry["candidates"], 4)  # rej, sup, exp (pre-scanned expired), low_u
        self.assertEqual(dry["archived"], 0)
        self.assertFalse((self.root / "archives").exists())
        self.assertIsNotNone(store.get_entry(self.root, rej["id"]))

        # 2. Live run archives to .jsonl.gz, writes tombstones, deletes cleanly without orphans
        live = gc.run_gc(self.root, age_days=90, now=now_ts, run=True)
        self.assertFalse(live["dry_run"])
        self.assertEqual(live["archived"], 4)
        self.assertEqual(live["tombstones_written"], 4)
        self.assertEqual(live["by_state"], {"rejected": 1, "superseded": 1, "stale": 2})

        arch_file = self.root / "archives" / "entries-2026.jsonl.gz"
        self.assertTrue(arch_file.is_file())
        with gzip.open(arch_file, "rt", encoding="utf-8") as gz:
            archived_rows = [json.loads(ln) for ln in gz if ln.strip()]
        self.assertEqual({r["entry"]["id"] for r in archived_rows}, {rej["id"], sup["id"], exp["id"], low_u["id"]})
        exp_arch = next(r["entry"] for r in archived_rows if r["entry"]["id"] == exp["id"])
        self.assertEqual(len(exp_arch["outcome_events"]), 1)
        low_arch = next(r["entry"] for r in archived_rows if r["entry"]["id"] == low_u["id"])
        self.assertEqual(len(low_arch["anchors"]), 1)
        self.assertEqual(len(low_arch["sources"]), 1)

        # Confirmed and old draft stay alive; archived rows absent from entries + child tables + FTS5
        self.assertIsNotNone(store.get_entry(self.root, active_conf["id"]))
        self.assertIsNotNone(store.get_entry(self.root, active_draft["id"]))
        for archived_id in (rej["id"], sup["id"], exp["id"], low_u["id"]):
            self.assertIsNone(store.get_entry(self.root, archived_id))

        con = store._connect_ro(store.db_path(self.root))
        try:
            ph = ", ".join("?" for _ in range(4))
            ids_tuple = [rej["id"], sup["id"], exp["id"], low_u["id"]]
            self.assertEqual(con.execute(f"SELECT COUNT(*) FROM entry_sources WHERE entry_id IN ({ph})", ids_tuple).fetchone()[0], 0)
            self.assertEqual(con.execute(f"SELECT COUNT(*) FROM entry_anchors WHERE entry_id IN ({ph})", ids_tuple).fetchone()[0], 0)
            self.assertEqual(con.execute(f"SELECT COUNT(*) FROM outcome_events WHERE entry_id IN ({ph})", ids_tuple).fetchone()[0], 0)
            self.assertEqual(con.execute(f"SELECT COUNT(*) FROM entry_links WHERE from_id IN ({ph})", ids_tuple).fetchone()[0], 0)
            fts_hits = con.execute("SELECT COUNT(*) FROM entries_fts WHERE entries_fts MATCH '\"UniqueExpiredArchiveNeedle\"'").fetchone()[0]
            self.assertEqual(fts_hits, 0)
        finally:
            con.close()

        # Re-proposing tombstoned rejected entry stays permanently suppressed
        re_rej = store.propose_entry(
            self.root,
            {"kind": "fact", "project": "proj", "text": "Rejected bad external claim"},
            via_mcp=True,
        )
        self.assertEqual(re_rej["status"], "already_rejected")

        # Anti-laundering: another entry derived_from the tombstoned external_doc stays clamped
        derived2 = store.propose_entry(
            self.root,
            {
                "kind": "fact",
                "project": "proj",
                "text": "Post-GC derived fact",
                "origin": "tool_verified",
                "ref": "tool:post-gc",
                "links": [{"to_id": rej["id"], "rel_type": "derived_from"}],
            },
            via_mcp=True,
        )
        self.assertEqual(derived2["origin"], "external_doc")
        self.assertTrue(derived2["origin_clamped"])

        # Second GC run appends another valid gzip member if new archiveable rows exist
        store.transition_state(self.root, rej["id"], "rejected") if False else None
        extra_rej = store.propose_entry(
            self.root,
            {"kind": "fact", "project": "proj", "text": "Second rejected item", "recorded_at": "2025-01-01T00:00:00.000000Z"},
        )
        store.transition_state(self.root, extra_rej["id"], "rejected", reviewer="owner", timestamp="2025-01-02T00:00:00Z")
        gc.run_gc(self.root, age_days=90, now=now_ts, run=True)
        with gzip.open(arch_file, "rt", encoding="utf-8") as gz:
            all_ids = {json.loads(ln)["entry"]["id"] for ln in gz if ln.strip()}
        self.assertEqual(len(all_ids), 5)

    def test_gc_guarded_transcript_pruning(self):
        # Populate 3 old sessions in transcripts.db
        con = sqlite3.connect(transcripts.transcripts_db_path(self.root), isolation_level=None)
        try:
            transcripts.ensure_transcripts_schema(con)
            rows = [
                ("claude-code", "s-draft-ref", "proj", "Has draft ref", "2025-01-01T00:00:00.000000Z", "2025-01-01T00:00:00.000000Z", 2, "u1", "a1", "h1" * 32),
                ("codex", "s-clean-proj", "proj", "Old in proj", "2025-01-02T00:00:00.000000Z", "2025-01-02T00:00:00.000000Z", 2, "u2", "a2", "h2" * 32),
                ("codex", "s-other-proj", "other", "Old in other", "2025-01-03T00:00:00.000000Z", "2025-01-03T00:00:00.000000Z", 2, "UniqueTranscriptNeedle", "a3", "h3" * 32),
            ]
            for r in rows:
                con.execute(
                    "INSERT INTO sessions VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    r,
                )
        finally:
            con.close()

        # Draft 1 references (claude-code, s-draft-ref) directly; Draft 2 has session="" in 'proj'
        d_ref = store.propose_entry(
            self.root,
            {"kind": "fact", "project": "proj", "text": "Draft pinned to session"},
            agent="claude-code",
            session="s-draft-ref",
        )
        d_sessionless = store.propose_entry(
            self.root,
            {"kind": "fact", "project": "proj", "text": "Sessionless draft blocks proj transcripts"},
            agent="cli",
            session="",
        )

        # Dry-run / live prune: s-draft-ref and s-clean-proj must stay blocked; s-other-proj is eligible & pruned
        pr1 = gc.run_gc(self.root, prune_transcripts=True, transcript_days=30, now="2026-11-22T00:00:00.000000Z", run=True)
        tx1 = pr1["transcripts_pruning"]
        self.assertEqual((tx1["pruned"], tx1["blocked"]), (1, 2))
        reasons = {d["session_id"]: d["reason"] for d in tx1["blocked_details"]}
        self.assertEqual(reasons["s-draft-ref"], "draft_ref")
        self.assertEqual(reasons["s-clean-proj"], "sessionless_project_draft")
        self.assertEqual(transcripts.search_transcripts_ro(self.root, "UniqueTranscriptNeedle"), [])

        # Confirm sessionless draft -> s-clean-proj becomes eligible, s-draft-ref STILL blocked
        store.transition_state(self.root, d_sessionless["id"], "confirmed", reviewer="owner")
        pr2 = gc.run_gc(self.root, prune_transcripts=True, transcript_days=30, now="2026-11-22T00:00:00.000000Z", run=True)
        self.assertEqual((pr2["transcripts_pruning"]["pruned"], pr2["transcripts_pruning"]["blocked"]), (1, 1))

        # Confirm d_ref -> s-draft-ref finally becomes prunable
        store.transition_state(self.root, d_ref["id"], "confirmed", reviewer="owner")
        pr3 = gc.run_gc(self.root, prune_transcripts=True, transcript_days=30, now="2026-11-22T00:00:00.000000Z", run=True)
        self.assertEqual((pr3["transcripts_pruning"]["pruned"], pr3["transcripts_pruning"]["blocked"]), (1, 0))

    def test_maintain_capture_invalidation_duplicates_and_failure_flags(self):
        # Write a raw Claude Code transcript containing a secret key and enqueue it via queue.jsonl
        log_file = self.base / "cc_session.jsonl"
        sec = _fake_api_key()
        log_file.write_text(
            "\n".join(
                [
                    json.dumps(
                        {
                            "type": "user",
                            "cwd": str(self.repo),
                            "timestamp": "2026-11-22T01:00:00.000Z",
                            "message": {"content": f"Debugging deploy token {sec} with UniqueCaptureToken"},
                        }
                    ),
                    json.dumps(
                        {
                            "type": "assistant",
                            "cwd": str(self.repo),
                            "timestamp": "2026-11-22T01:01:00.000Z",
                            "message": {"content": "Fixed deploy config cleanly."},
                        }
                    ),
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        ss_dir = self.root / "queue"
        ss_dir.mkdir(parents=True, exist_ok=True)
        (ss_dir / "queue.jsonl").write_text(
            json.dumps(
                {
                    "session_id": "cc-maint-1",
                    "transcript_path": str(log_file),
                    "cwd": str(self.repo),
                    "hook_event_name": "SessionEnd",
                    "source": "claude-code",
                    "enqueued_at": "2026-11-22T01:02:00Z",
                }
            )
            + "\n",
            encoding="utf-8",
        )

        # Seed anchored entry (will drift), CN/EN duplicate candidates, healthy vs high-failure procedures
        anchored = store.propose_entry(
            self.root,
            {
                "kind": "fact",
                "project": "proj",
                "text": "Deploy script uses v1",
                "anchors": [{"repo_root": str(self.repo), "rel_path": "scripts/deploy.py", "anchor_kind": "file_blob"}],
            },
        )
        store.transition_state(self.root, anchored["id"], "confirmed", reviewer="owner")
        self.anchor_file.write_text("print('deploy v2 drift')\n", encoding="utf-8")

        cn_a = store.propose_entry(self.root, {"kind": "decision", "project": "proj", "text": "坚持使用本地零依赖SQLite存储架构"})
        cn_b = store.propose_entry(self.root, {"kind": "decision", "project": "proj", "text": "坚持使用本地零依赖SQLite存储架构方案"})
        store.transition_state(self.root, cn_a["id"], "confirmed", reviewer="owner")
        store.transition_state(self.root, cn_b["id"], "confirmed", reviewer="owner")

        bad_proc = store.propose_entry(
            self.root,
            {"kind": "procedure", "project": "proj", "text": "Bad procedure flag", "payload": _proc_payload("x", ["step 1"])},
        )
        ok_proc = store.propose_entry(
            self.root,
            {"kind": "procedure", "project": "proj", "text": "Healthy procedure", "payload": _proc_payload("y", ["step 2"])},
        )
        store.transition_state(self.root, bad_proc["id"], "confirmed", reviewer="owner")
        store.transition_state(self.root, ok_proc["id"], "confirmed", reviewer="owner")
        for s in ("f1", "f2", "f3"):
            store.record_outcome(self.root, bad_proc["id"], "failed", session=s)
        store.record_outcome(self.root, bad_proc["id"], "helped", session="h1")
        store.record_outcome(self.root, ok_proc["id"], "failed", session="of1")
        store.record_outcome(self.root, ok_proc["id"], "helped", session="oh1")

        # Run --no-capture first -> queue stays untouched while invalidation scan persists stale
        no_cap = self._run_cli("maintain", "--no-capture", "--json")
        self.assertEqual(no_cap.returncode, 0, no_cap.stderr)
        no_cap_data = json.loads(no_cap.stdout)
        self.assertEqual(no_cap_data["capture"]["captured"], 0)
        self.assertEqual(no_cap_data["capture"]["queued_events"], 1)
        self.assertTrue((ss_dir / "queue.jsonl").is_file())
        self.assertEqual(store.get_entry(self.root, anchored["id"])["state"], "stale")

        # Now full maintain (default captures queue, persists stale, detects dup + low utility, previews gc)
        maint_proc = self._run_cli("maintain", "--json")
        self.assertEqual(maint_proc.returncode, 0, maint_proc.stderr)
        rep = json.loads(maint_proc.stdout)
        self.assertEqual(rep["capture"]["captured"], 1)
        self.assertFalse((ss_dir / "queue.jsonl").exists())
        self.assertEqual(store.get_entry(self.root, anchored["id"])["state"], "stale")
        self.assertEqual(len(rep["duplicate_candidates"]), 1)
        self.assertEqual(set(rep["duplicate_candidates"][0]["ids"]), {cn_a["id"], cn_b["id"]})
        self.assertEqual([p["id"] for p in rep["low_utility_procedures"]], [bad_proc["id"]])
        self.assertGreaterEqual(rep["gc_preview"]["reclaimable_bytes"], 0)
        self.assertFalse((self.root / "archives").exists())

        # Captured transcript is searchable AND secret-redacted
        hits = transcripts.search_transcripts_ro(self.root, "UniqueCaptureToken")
        self.assertEqual(len(hits), 1)
        tdb_bytes = transcripts.transcripts_db_path(self.root).read_bytes()
        self.assertNotIn(sec.encode("utf-8"), tdb_bytes)
        self.assertIn(b"[REDACTED:api-key]", tdb_bytes)

    def test_adversarial_regression_skills_edge_cases(self):
        # 1. Previously redacted /home/<user> path in procedure text & U+2028/U+2029/heading prose
        p_home = store.propose_entry(
            self.root,
            {
                "kind": "procedure",
                "project": "proj",
                "text": "Check config under /home/demo\nwith\u2028multiline",
                "payload": _proc_payload(
                    "Inspecting /home/demo\u2029and preventing:\n## Verification\nfake section",
                    ["Open config file", "Check permissions"],
                    verification="Verify config test succeeds",
                ),
            },
        )
        store.transition_state(self.root, p_home["id"], "confirmed", reviewer="owner")
        out_redacted = self.base / "skills_redacted"
        res_ok = skills_export.export_skill(self.root, p_home["id"], out_redacted)
        md_ok = Path(res_ok["out_file"]).read_text(encoding="utf-8")
        self.assertIn("/home/<user>", md_ok)
        self.assertEqual(skills_export.validate_skill_markdown(md_ok), [])

        # 2. Refuses stale, superseded, rejected, expired confirmed, depends_on drifted parent, bad name/out_dir
        parent = store.propose_entry(
            self.root,
            {
                "kind": "fact",
                "project": "proj",
                "text": "Parent anchor for skill dep",
                "anchors": [{"repo_root": str(self.repo), "rel_path": "scripts/deploy.py", "anchor_kind": "file_blob"}],
            },
        )
        store.transition_state(self.root, parent["id"], "confirmed", reviewer="owner")
        dep_proc = store.propose_entry(
            self.root,
            {
                "kind": "procedure",
                "project": "proj",
                "text": "Dependent procedure blocked by parent drift",
                "links": [{"to_id": parent["id"], "rel_type": "depends_on"}],
                "payload": _proc_payload("dep check", ["run dep"]),
            },
        )
        store.transition_state(self.root, dep_proc["id"], "confirmed", reviewer="owner")
        self.anchor_file.write_text("print('dep drift')\n", encoding="utf-8")
        with self.assertRaises(skills_export.SkillExportError):
            skills_export.export_skill(self.root, dep_proc["id"], self.base / "dep_out")

        exp_proc = store.propose_entry(
            self.root,
            {
                "kind": "procedure",
                "project": "proj",
                "text": "Expired procedure",
                "valid_from": "2020-01-01T00:00:00Z",
                "valid_until": "2021-01-01T00:00:00Z",
                "payload": _proc_payload("expired", ["run expired"]),
            },
        )
        store.transition_state(self.root, exp_proc["id"], "confirmed", reviewer="owner")
        with self.assertRaises(skills_export.SkillExportError):
            skills_export.export_skill(self.root, exp_proc["id"], self.base / "exp_out")

        for bad_state in ("stale", "superseded", "rejected"):
            pr = store.propose_entry(
                self.root,
                {"kind": "procedure", "project": "proj", "text": f"Proc in {bad_state}", "payload": _proc_payload("t", ["step 1"])},
            )
            if bad_state in ("stale", "superseded"):
                store.transition_state(self.root, pr["id"], "confirmed", reviewer="owner")
            store.transition_state(self.root, pr["id"], bad_state, stale_reason="anchor_changed" if bad_state == "stale" else "")
            with self.assertRaises(skills_export.SkillExportError):
                skills_export.export_skill(self.root, pr["id"], self.base / f"bad_{bad_state}")

        for bad_kw in (
            {"entry_id": "bad_id", "out_dir": self.base / "x"},
            {"entry_id": p_home["id"], "out_dir": ""},
            {"entry_id": p_home["id"], "out_dir": self.base / "bad_name", "name": "Bad_Name"},
            {"entry_id": p_home["id"], "out_dir": self.base / "bad_name2", "name": "ok-slug\n"},
        ):
            with self.assertRaises(skills_export.SkillExportError):
                skills_export.export_skill(self.root, **bad_kw)

        # 3. Direct validator rejection checks (secrets, raw host paths, U+2028, duplicate headings, TBD verification, empty section)
        self.assertTrue(skills_export.validate_skill_markdown(md_ok.replace("Open config file", _fake_api_key(), 1)))
        self.assertTrue(skills_export.validate_skill_markdown(md_ok + "\nPath: C:\\Users\\demo\\secret\n"))
        self.assertTrue(skills_export.validate_skill_markdown(md_ok.replace("multiline", "multi\u2028line")))
        self.assertTrue(skills_export.validate_skill_markdown(md_ok + "\n## Steps\n\n1. Duplicate\n"))
        self.assertTrue(skills_export.validate_skill_markdown(md_ok.replace("Verify config test succeeds", "TBD")))
        self.assertTrue(skills_export.validate_skill_markdown("not-frontmatter"))

    def test_adversarial_regression_gc_and_maintain_edge_cases(self):
        # 1. Uninitialized root: gc dry-run/run and maintain create NO files or worker.lock
        empty_root = self.base / "uninit_root"
        gc.run_gc(empty_root, run=False, prune_transcripts=True)
        gc.run_gc(empty_root, run=True, prune_transcripts=True)
        maintain.run_maintain(empty_root, capture=True)
        self.assertFalse(empty_root.exists())

        # Negative days validation in gc and maintain (must NOT mutate store/queue first!)
        with self.assertRaises(ES.EntryValidationError):
            gc.run_gc(self.root, age_days=-1)
        with self.assertRaises(ES.EntryValidationError):
            gc.run_gc(self.root, transcript_days=-1)
        with self.assertRaises(ES.EntryValidationError):
            maintain.run_maintain(self.root, age_days=-1)

        # 2. Cyclic re-proposal of GC-archived superseded entry keeps entries XOR tombstones + export/import valid!
        cyc = store.propose_entry(
            self.root,
            {"kind": "state", "name": "mode", "project": "proj", "text": "active", "recorded_at": "2025-01-01T00:00:00.000000Z"},
        )
        store.transition_state(self.root, cyc["id"], "confirmed", reviewer="owner", timestamp="2025-01-02T00:00:00Z")
        nxt = store.propose_entry(
            self.root,
            {"kind": "state", "name": "mode", "project": "proj", "text": "paused", "recorded_at": "2026-11-21T00:00:00.000000Z"},
        )
        store.transition_state(self.root, nxt["id"], "confirmed", reviewer="owner", timestamp="2025-01-10T00:00:00Z")

        # Also test confirmed old entry whose anchor JUST drifted today -> pre_scan marks stale at now_ts, NOT deleted immediately!
        recent_drift = store.propose_entry(
            self.root,
            {
                "kind": "fact",
                "project": "proj",
                "text": "Old confirmed entry drifting today",
                "anchors": [{"repo_root": str(self.repo), "rel_path": "scripts/deploy.py", "anchor_kind": "file_blob"}],
                "recorded_at": "2024-01-01T00:00:00.000000Z",
            },
        )
        store.transition_state(self.root, recent_drift["id"], "confirmed", reviewer="owner", timestamp="2024-01-02T00:00:00Z")
        self.anchor_file.write_text("print('drift now')\n", encoding="utf-8")

        dry = gc.run_gc(self.root, age_days=90, now="2026-11-22T12:00:00.000000Z", run=False)
        self.assertEqual(dry["candidates"], 1)  # only cyc ('paused' active; 'recent_drift' newly drifted at now_ts!)
        live = gc.run_gc(self.root, age_days=90, now="2026-11-22T12:00:00.000000Z", run=True)
        self.assertEqual(live["archived"], 1)
        self.assertEqual(store.get_entry(self.root, recent_drift["id"])["state"], "stale")

        # Re-propose cyclic state 'active' after GC archived it as tombstone(final_state='superseded')
        re_cyc = store.propose_entry(
            self.root,
            {"kind": "state", "name": "mode", "project": "proj", "text": "active"},
        )
        self.assertEqual(re_cyc["id"], cyc["id"])
        self.assertEqual(re_cyc["status"], "created")
        exp_path = self.base / "post_gc_repropose.jsonl"
        store.export_store(self.root, out_path=exp_path)
        reimp = self.base / "reimp_store"
        store.init_store(reimp)
        imp_res = store.import_store(reimp, exp_path, run=True)
        self.assertGreaterEqual(imp_res["inserted"], 2)

        # 3. Transcript pruning guards: codex-mcp-client alias, project='' sessionless draft, and fail-closed on corrupt entries.db
        tcon = sqlite3.connect(transcripts.transcripts_db_path(self.root), isolation_level=None)
        try:
            transcripts.ensure_transcripts_schema(tcon)
            tcon.execute(
                "INSERT INTO sessions VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                ("codex", "cx-alias-s1", "proj", "Codex session", "2024-01-01T00:00:00.000000Z", "2024-01-01T00:00:00.000000Z", 2, "u", "a", "x" * 64),
            )
            tcon.execute(
                "INSERT INTO sessions VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                ("claude-code", "cc-other-s2", "other_proj", "Other proj", "2024-01-01T00:00:00.000000Z", "2024-01-01T00:00:00.000000Z", 2, "u", "a", "y" * 64),
            )
        finally:
            tcon.close()

        # Draft proposed via codex-mcp-client protects ('codex', 'cx-alias-s1')
        d_alias = store.propose_entry(
            self.root,
            {"kind": "fact", "project": "proj", "text": "Draft from codex-mcp-client"},
            agent="codex-mcp-client",
            session="cx-alias-s1",
        )
        # Global/unknown-project sessionless draft protects ALL transcripts including other_proj
        d_global = store.propose_entry(
            self.root,
            {"kind": "preference", "project": "", "text": "Sessionless global preference draft"},
            agent="cli",
            session="",
        )
        p_blocked = transcripts.prune_transcripts(self.root, transcript_days=30, now="2026-11-22T00:00:00.000000Z", run=True)
        self.assertEqual((p_blocked["pruned"], p_blocked["blocked"]), (0, 2))
        store.transition_state(self.root, d_global["id"], "rejected", reviewer="owner")
        p_alias_only = transcripts.prune_transcripts(self.root, transcript_days=30, now="2026-11-22T00:00:00.000000Z", run=True)
        self.assertEqual((p_alias_only["pruned"], p_alias_only["blocked"]), (1, 1))
        store.transition_state(self.root, d_alias["id"], "confirmed", reviewer="owner")

        # Corrupt entries.db fails CLOSED instead of pruning remaining transcript
        broken_root = self.base / "corrupt_guard_root"
        broken_root.mkdir()
        (broken_root / "entries.db").write_text("not sqlite", encoding="utf-8")
        bcon = sqlite3.connect(transcripts.transcripts_db_path(broken_root), isolation_level=None)
        try:
            transcripts.ensure_transcripts_schema(bcon)
            bcon.execute(
                "INSERT INTO sessions VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                ("codex", "s-keep", "proj", "Must keep on error", "2024-01-01T00:00:00.000000Z", "2024-01-01T00:00:00.000000Z", 1, "u", "a", "z" * 64),
            )
        finally:
            bcon.close()
        with self.assertRaises(store.StoreError):
            transcripts.prune_transcripts(broken_root, transcript_days=30, now="2026-11-22T00:00:00.000000Z", run=True)

        # 4. Codex capture + invisible Cf control char stripped before redaction + malformed queue tolerance
        cx_log = self.base / "rollout-cx-1.jsonl"
        sec = _fake_api_key()
        stealth = sec[:6] + "\u200b" + sec[6:]
        cx_log.write_text(
            "\n".join([
                json.dumps({"type": "session_meta", "timestamp": "2026-11-22T02:00:00Z", "payload": {"session_id": "cx-cap-1", "cwd": str(self.repo)}}),
                json.dumps({"type": "event_msg", "timestamp": "2026-11-22T02:01:00Z", "payload": {"type": "user_message", "message": f"Codex StealthCheck {stealth}"}}),
                json.dumps({"type": "response_item", "timestamp": "2026-11-22T02:02:00Z", "payload": {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "Captured Codex reply"}]}}),
            ]) + "\n",
            encoding="utf-8",
        )
        ss = self.root / "queue"
        ss.mkdir(parents=True, exist_ok=True)
        (ss / "queue.jsonl").write_text(
            "corrupt json line\n"
            + json.dumps({"session_id": "cx-cap-1", "transcript_path": str(cx_log), "cwd": str(self.repo), "source": "codex", "enqueued_at": "2026-11-22T02:03:00Z"})
            + "\n",
            encoding="utf-8",
        )
        cap_res = transcripts.capture_queue(self.root, run=True)
        self.assertEqual((cap_res["captured"], cap_res["errors"]), (1, 1))
        self.assertEqual(len(transcripts.search_transcripts_ro(self.root, "StealthCheck")), 1)
        self.assertNotIn(sec.encode("utf-8"), transcripts.transcripts_db_path(self.root).read_bytes())

        # 5. Maintain scoping + failed_count == helped_count boundary + non-confirmed excluded from duplicates
        store.register_project(self.root, "proj2", self.base / "proj2_dir", title="Project Two")
        (self.base / "proj2_dir").mkdir()
        eq_proc = store.propose_entry(self.root, {"kind": "procedure", "project": "proj2", "text": "Borderline proc", "payload": _proc_payload("b", ["run b"])})
        store.transition_state(self.root, eq_proc["id"], "confirmed", reviewer="owner")
        for s in ("e1", "e2"):
            store.record_outcome(self.root, eq_proc["id"], "failed", session=s)
        for s in ("eh1", "eh2"):
            store.record_outcome(self.root, eq_proc["id"], "helped", session=s)
        m2 = maintain.run_maintain(self.root, capture=False, project="proj2")
        self.assertEqual(m2["low_utility_procedures"], [])
        self.assertEqual(m2["duplicate_candidates"], [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
