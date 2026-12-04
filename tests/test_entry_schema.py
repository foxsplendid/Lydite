#!/usr/bin/env python3
"""Unit tests for V2 entry schema and canonical validation."""

import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from lydite import entry_schema as ES  # noqa: E402
from lydite import redact  # noqa: E402


class EntrySchemaTest(unittest.TestCase):
    def test_schema_file_parses_and_matches_constants(self):
        schema = json.loads(ES.SCHEMA_PATH.read_text(encoding="utf-8"))
        self.assertEqual(schema["properties"]["schema_version"]["const"], ES.SCHEMA_VERSION)
        self.assertEqual(tuple(schema["properties"]["kind"]["enum"]), ES.KINDS)
        self.assertEqual(tuple(schema["properties"]["origin"]["enum"]), ES.ORIGINS)
        self.assertEqual(tuple(schema["properties"]["state"]["enum"]), ES.STATES)
        self.assertEqual(
            tuple(schema["properties"]["links"]["items"]["properties"]["rel_type"]["enum"]),
            ES.LINK_TYPES,
        )

    def test_accepts_all_six_kinds_and_normalizes_utc(self):
        cases = [
            {"kind": "state", "name": "stage", "text": "Stage: implementation", "project": "alpha"},
            {"kind": "decision", "text": "Use SQLite FTS5 trigram", "why": "Zero deps", "project": "alpha"},
            {"kind": "fact", "text": "Sandbox blocks NT handle publish", "project": "alpha"},
            {"kind": "fact", "name": "current_city", "text": "Lives in Tokyo", "project": "alpha"},
            {"kind": "preference", "text": "Reply in Chinese; code in English", "project": ""},
            {"kind": "preference", "name": "drink_order", "text": "Oat cortado hot", "project": ""},
            {
                "kind": "todo",
                "text": "Add unit tests for anchors",
                "project": "alpha",
                "valid_from": "2026-11-22T08:00:00+08:00",
                "valid_until": "2026-11-23T00:00:00Z",
            },
            {
                "kind": "procedure",
                "text": "Recover from locked SQLite WAL in tests",
                "project": "alpha",
                "payload": {
                    "trigger": "OperationalError: database is locked",
                    "steps": ["Check open read handles", "Retry with jittered backoff"],
                    "pitfalls": ["Do not ignore WorkerStateError"],
                    "verification": "python -m unittest passes cleanly",
                },
            },
        ]
        for raw in cases:
            with self.subTest(kind=raw["kind"]):
                out = ES.validate_entry_input(raw)
                self.assertRegex(out["id"], r"^e_[0-9a-f]{12}$")
                self.assertEqual(out["state"], "draft")
                self.assertRegex(out["valid_from"], r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{6}Z$")
        todo = ES.validate_entry_input(cases[6])
        self.assertEqual(todo["valid_from"], "2026-11-22T00:00:00.000000Z")
        self.assertEqual(todo["valid_until"], "2026-11-23T00:00:00.000000Z")

    def test_canonical_id_blocks_zero_width_and_distinguishes_procedure_payload(self):
        a = ES.validate_entry_input({"kind": "fact", "project": "alpha", "text": "Use WAL mode"})
        b = ES.validate_entry_input({"kind": "fact", "project": "alpha", "text": "u\u200bse\u200d  wal\tmode\ufeff"})
        self.assertEqual(a["id"], b["id"])

        p1 = ES.validate_entry_input({
            "kind": "procedure", "project": "alpha", "text": "Fix search",
            "payload": {"trigger": "empty", "steps": ["step A"], "verification": "unittest passes"},
        })
        p2 = ES.validate_entry_input({
            "kind": "procedure", "project": "alpha", "text": "Fix search",
            "payload": {"trigger": "empty", "steps": ["step B"], "verification": "unittest passes"},
        })
        self.assertNotEqual(p1["id"], p2["id"])

    def test_redaction_runs_before_id_hashing(self):
        fake_key = "sk-ant-" + "synthetic" + "0123456789abcdef"
        k1 = ES.validate_entry_input(
            {"kind": "fact", "project": "alpha", "text": f"Rotate {fake_key}"},
            redact_fn=redact.redact,
        )
        k2 = ES.validate_entry_input(
            {"kind": "fact", "project": "alpha", "text": "Rotate [REDACTED:api-key]"},
            redact_fn=redact.redact,
        )
        self.assertEqual(k1["id"], k2["id"])
        self.assertNotIn("sk-ant-", k1["text"])

    def test_rejects_invalid_shapes_and_mcp_gates(self):
        bad_cases = [
            {"kind": "bogus", "text": "hello"},
            {"kind": "state", "name": "", "text": "Stage: x"},
            {"kind": "state", "name": "BadCase", "text": "Stage: x"},
            {"kind": "decision", "name": "stage", "text": "Non-slot must omit name"},
            {"kind": "todo", "name": "stage", "text": "Todo must omit name"},
            {"kind": "fact", "name": "BadSlot!", "text": "Named fact slot must be snake/kebab"},
            {"kind": "preference", "name": "BadPref", "text": "Named preference slot must be lowercase"},
            {"kind": "fact", "text": "   \n\t  "},
            {"kind": "fact", "text": "x" * 601},
            {"kind": "fact", "text": "ok", "why": "y" * 601},
            {"kind": "fact", "text": "ok", "payload": {"trigger": "a", "steps": ["b"], "verification": "valid check"}},
            {"kind": "todo", "text": "bad window", "valid_from": "2026-11-22T02:00:00Z", "valid_until": "2026-11-22T01:00:00Z"},
            {"kind": "todo", "text": "naive ts", "valid_from": "2026-11-22T02:00:00"},
            {"kind": "procedure", "text": "missing payload"},
            {"kind": "procedure", "text": "empty steps", "payload": {"trigger": "t", "steps": [], "verification": "runs clean"}},
            {"kind": "procedure", "text": "bad ver", "payload": {"trigger": "t", "steps": ["a"], "verification": "TBD"}},
            {"kind": "procedure", "text": "short ver", "payload": {"trigger": "t", "steps": ["a"], "verification": "  o k  "}},
            {"kind": "fact", "text": "bad anchor", "anchors": [{"rel_path": "../secret.txt", "anchor_kind": "file_blob"}]},
            {"kind": "fact", "text": "abs anchor", "anchors": [{"rel_path": "C:/secret.txt", "anchor_kind": "file_blob"}]},
            {"kind": "fact", "text": "bad link", "links": [{"to_id": "not-an-id", "rel_type": "depends_on"}]},
        ]
        for raw in bad_cases:
            with self.subTest(raw=raw):
                with self.assertRaises(ES.EntryValidationError):
                    ES.validate_entry_input(raw)

        with self.assertRaises(ES.EntryValidationError):
            ES.validate_entry_input(
                {"kind": "decision", "text": "Use SQLite", "origin": "user_stated"},
                via_mcp=True,
            )
        with self.assertRaises(ES.EntryValidationError):
            ES.validate_entry_input(
                {"kind": "fact", "text": "Tests passed", "origin": "tool_verified"},
                via_mcp=True,
            )
        verified_ok = ES.validate_entry_input(
            {"kind": "fact", "text": "Tests passed", "origin": "tool_verified", "ref": "turn:4"},
            via_mcp=True,
        )
        self.assertEqual(verified_ok["origin"], "tool_verified")


if __name__ == "__main__":
    unittest.main(verbosity=2)
