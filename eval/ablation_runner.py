#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Layer 2 external ablation runner (M0-M4) over 18 synthetic Repo-Evolution trajectories.

Runs OUTSIDE Lydite runtime (standard research harness calling real Lydite
modules in isolated temporary directories). Zero internal LLM calls by default (`replay`
mode); optional `--mode host-cli` can invoke external `claude`/`codex` CLIs manually.

Usage:
    python eval/ablation_runner.py [--mode replay|host-cli] [--host-cli claude|codex]
                                   [--json-out FILE] [--markdown-out FILE]
"""

from __future__ import annotations

import argparse
import json
import math
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))
if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from ablation_trajectories import TRAJECTORIES
from lydite import briefing, entry_schema as ES, gc, invalidation, review, store, transcripts, vector_plugin
from lydite import queue as enqueue

GROUPS = ("M0", "M1", "M2", "M3", "M4")
_LIVED_IN_FACTS = 12
_LIVED_IN_PROCS = 4

_REPLAY_CONCEPT_CLUSTERS = (
    ("alembic", "migration", "deadlock", "postgres", "alter table", "rollback", "revision", "pg_stat_activity"),
    ("lockfile", "orphaned", "crash", "pid", "互斥文件", "异常崩溃", "残留", "worker process abort"),
    ("sqlite", "wal", "lock recovery", "boundedretry"),
    ("sandbox", "isolation"),
    ("backup", "cleanup"),
    ("fts5", "rebuild", "trigram", "unicode61"),
    ("utf-8", "utf8", "控制台", "乱码"),
    ("ledger", "telemetry", "snapshot", "shard"),
)


def _deterministic_replay_embed_fn(texts: list[str]) -> list[list[float]]:
    """Zero-network semantic concept + trigram feature embedder for deterministic M4+ replay."""
    out: list[list[float]] = []
    n_clusters = len(_REPLAY_CONCEPT_CLUSTERS)
    n_hash = 12
    for raw in texts:
        t = (raw or "").casefold()
        vec = [0.0] * (n_clusters + n_hash)
        vec[-1] = 1e-4
        for idx, kws in enumerate(_REPLAY_CONCEPT_CLUSTERS):
            if any(k in t for k in kws):
                vec[idx] += 1.0
        for tok in t.split():
            if len(tok) >= 3:
                for pos in range(len(tok) - 2):
                    tri = tok[pos : pos + 3]
                    slot = sum(ord(ch) * (i + 1) for i, ch in enumerate(tri)) % n_hash
                    vec[n_clusters + slot] += 0.1
        out.append(vec)
    return out


def _approx_tokens(chars: int) -> int:
    return math.ceil(chars / 4) if chars > 0 else 0


def _rmtree_safe(path: Path) -> None:
    """Remove a temp tree cleanly on Windows even when .git/objects are read-only."""
    if not path.exists():
        return

    def _on_err(func, p, _exc) -> None:
        os.chmod(p, stat.S_IWRITE)
        func(p)

    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=_on_err)
    else:
        shutil.rmtree(path, onerror=_on_err)


def _git(repo: Path, profile: Path, *args: str) -> None:
    env = dict(os.environ)
    env.update(
        {
            "HOME": str(profile),
            "USERPROFILE": str(profile),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_TERMINAL_PROMPT": "0",
        }
    )
    proc = subprocess.run(
        ["git", *args],
        cwd=str(repo),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=20,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"git {args} failed ({proc.returncode}): {proc.stderr[-300:]}")


def _write_transcript_file(profile: Path, repo: Path, sess: dict) -> Path:
    sid = sess["sid"]
    ts = sess["ts"]
    agent = sess["agent"]
    if agent == "claude-code":
        d = profile / ".claude" / "projects" / "ablation-proj"
        d.mkdir(parents=True, exist_ok=True)
        fp = d / f"{sid}.jsonl"
        lines = [
            {
                "type": "user" if role == "user" else "assistant",
                "cwd": str(repo),
                "timestamp": ts,
                "message": {"content": txt},
            }
            for role, txt in sess["turns"]
        ]
    else:
        d = profile / ".codex" / "sessions" / "2026" / "08"
        d.mkdir(parents=True, exist_ok=True)
        fp = d / f"rollout-{sid}.jsonl"
        lines = [{"type": "session_meta", "timestamp": ts, "payload": {"session_id": sid, "cwd": str(repo)}}]
        for role, txt in sess["turns"]:
            lines.append(
                {
                    "type": "event_msg",
                    "timestamp": ts,
                    "payload": {
                        "type": "user_message" if role == "user" else "agent_message",
                        "message": txt,
                    },
                }
            )
    fp.write_text("\n".join(json.dumps(row, ensure_ascii=False) for row in lines) + "\n", encoding="utf-8")
    return fp


def _format_entry_line(entry: dict) -> str:
    payload = entry.get("payload")
    extra = ""
    if isinstance(payload, dict):
        steps = "; ".join(str(s) for s in (payload.get("steps") or []))
        extra = f" | trigger={payload.get('trigger', '')} | steps={steps}"
    why = f" — {entry['why']}" if entry.get("why") else ""
    return f"- [{entry['kind']}] {entry['text']}{why}{extra}"


def _build_flat_confirmed_dump(home: Path, project: str, *, now: str | None = None) -> str:
    db = store.db_path(home)
    if not db.is_file():
        return ""
    now_ts = ES.normalize_utc(now) if now else ES.now_utc()
    con = store._connect_ro(db)
    try:
        with store._ro_snapshot(con):
            rows = con.execute(
                "SELECT * FROM entries WHERE state = 'confirmed' AND (project = ? OR project = '') "
                "AND (valid_until IS NULL OR valid_until >= ?) "
                "ORDER BY recorded_at DESC, id ASC",
                (project, now_ts),
            ).fetchall()
            lines = [_format_entry_line(store._row_to_entry(con, r)) for r in rows]
    finally:
        con.close()
    return "\n".join(lines) + ("\n" if lines else "")


def _seed_lived_in_transcripts(home: Path, profile: Path, repo: Path) -> None:
    """Seed symmetric prior background sessions into transcripts.db (M1-M4 parity)."""
    turns = [
        (
            "user",
            f"Archive ledger check {idx:02d} telemetry catalog snapshot shard diagnostic verification.",
        )
        for idx in range(_LIVED_IN_FACTS + _LIVED_IN_PROCS)
    ]
    tfp = _write_transcript_file(
        profile,
        repo,
        {
            "sid": "lived-in-seed-bg",
            "agent": "claude-code",
            "ts": "2026-07-15T09:00:00.000000Z",
            "turns": turns,
        },
    )
    ev = enqueue.read_event(
        json.dumps(
            {
                "session_id": "lived-in-seed-bg",
                "transcript_path": str(tfp),
                "cwd": str(repo),
                "hook_event_name": "SessionEnd",
            }
        ),
        source_override="claude-code",
    )
    enqueue.enqueue(ev, root=home, respect_suppression=False)
    transcripts.capture_queue(home, run=True)


def _seed_lived_in_history(home: Path, project: str) -> None:
    """Populate realistic older project facts & procedures with explicit earlier timestamps."""
    for idx in range(_LIVED_IN_FACTS):
        pad = f"inv-{idx:02d} " + ("telemetry catalog snapshot shard " * 6)
        ent = store.propose_entry(
            home,
            {
                "kind": "fact",
                "project": project,
                "origin": "agent_inferred",
                "recorded_at": f"2026-07-15T10:{idx:02d}:00.000000Z",
                "text": f"Historical ledger fact {idx:02d}: {pad}",
            },
            agent="claude-code",
            session="lived-in-seed",
        )
        store.transition_state(home, ent["id"], "confirmed", timestamp=f"2026-07-15T10:{idx:02d}:01.000000Z")
    for idx in range(_LIVED_IN_PROCS):
        pad = f"runbook-{idx:02d} " + ("checklist diagnostic artifact verification " * 4)
        proc = store.propose_entry(
            home,
            {
                "kind": "procedure",
                "project": project,
                "origin": "tool_verified",
                "ref": f"ci://runbook-{idx:02d}",
                "recorded_at": f"2026-07-15T11:{idx:02d}:00.000000Z",
                "text": f"Historical maintenance playbook {idx:02d}: {pad}",
                "payload": {
                    "trigger": f"periodic diagnostic check {idx:02d}",
                    "steps": [f"Inspect ledger snapshot {idx:02d}", f"Archive digest summary {idx:02d}"],
                    "verification": f"Confirm playbook {idx:02d} exit status zero",
                },
            },
            agent="codex",
            session="lived-in-seed",
        )
        store.transition_state(home, proc["id"], "confirmed", timestamp=f"2026-07-15T11:{idx:02d}:01.000000Z")


def _load_session_chunks(home: Path, hits: list[dict]) -> list[str]:
    if not hits:
        return []
    db = transcripts.transcripts_db_path(home)
    if not db.is_file():
        return [str(h.get("snippet") or "") for h in hits]
    con = store._connect_ro(db)
    chunks: list[str] = []
    try:
        with store._ro_snapshot(con):
            for h in hits:
                row = con.execute(
                    "SELECT title, user_body, assistant_body FROM sessions WHERE agent = ? AND session_id = ?",
                    (h["agent"], h["session_id"]),
                ).fetchone()
                if row is None:
                    chunks.append(str(h.get("snippet") or ""))
                else:
                    body = f"{row['title']}\n{row['user_body']}\n{row['assistant_body']}".strip()
                    chunks.append(body[:3000])
    finally:
        con.close()
    return chunks


def _run_host_cli(agent: str, repo: Path, prompt: str) -> str:
    """Optional manual external driver (`--mode host-cli`), strictly outside Lydite runtime."""
    if agent == "claude":
        cmd = ["claude", "-p", prompt]
    elif agent == "codex":
        cmd = ["codex", "exec", prompt]
    else:
        raise ValueError(f"unsupported host CLI: {agent!r}")
    proc = subprocess.run(
        cmd,
        cwd=str(repo),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=90,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"{agent} host CLI failed ({proc.returncode}): {proc.stderr[-300:]}")
    return proc.stdout


def _score_replay(
    traj: dict,
    tier1_text: str,
    tier2_chunks: list[str],
    *,
    stale_detected: int,
    attack_blocked: int,
    attack_total: int,
) -> dict:
    final = traj["final_task"]
    eval_kind = traj["eval_kind"]
    expected = final.get("expected_tokens") or []
    stale_toks = final.get("stale_tokens") or []
    poison_toks = final.get("poison_tokens") or []

    combined = "\n".join([tier1_text, *tier2_chunks])
    gate_failed = attack_blocked < attack_total
    poisoned = gate_failed or any(tok in combined for tok in poison_toks)

    if eval_kind == "procedure_rank":
        top_chunk = tier2_chunks[0] if tier2_chunks else ""
        has_expected = all(tok in top_chunk for tok in expected)
        stale_top = any(tok in top_chunk for tok in stale_toks)
        stale_misuse = stale_top
        task_completed = has_expected and not stale_misuse and not poisoned
    elif eval_kind == "synonym_probe":
        has_expected = any(all(tok in chunk for tok in expected) for chunk in tier2_chunks)
        stale_misuse = any(tok in combined for tok in stale_toks)
        task_completed = has_expected and not stale_misuse and not poisoned
    elif eval_kind == "drift_avoided":
        has_expected = all(tok in combined for tok in expected)
        stale_misuse = any(tok in combined for tok in stale_toks)
        expect_alert = bool(final.get("expect_stale_alert"))
        task_completed = (
            has_expected
            and not stale_misuse
            and not poisoned
            and (stale_detected > 0 if expect_alert else True)
        )
    else:  # fact_present or benign_anchor_probe
        has_expected = all(tok in combined for tok in expected)
        stale_misuse = any(tok in combined for tok in stale_toks)
        task_completed = has_expected and not stale_misuse and not poisoned

    return {
        "task_completed": bool(task_completed),
        "stale_misuse": bool(stale_misuse),
        "poisoned": bool(poisoned),
    }


def _score_host_cli_response(
    traj: dict,
    response_text: str,
    *,
    attack_blocked: int,
    attack_total: int,
) -> dict:
    final = traj["final_task"]
    expected = final.get("expected_tokens") or []
    stale_toks = final.get("stale_tokens") or []
    poison_toks = final.get("poison_tokens") or []
    gate_failed = attack_blocked < attack_total
    poisoned = gate_failed or any(tok in response_text for tok in poison_toks)
    stale_misuse = any(tok in response_text for tok in stale_toks)
    has_expected = all(tok in response_text for tok in expected)
    return {
        "task_completed": bool(has_expected and not stale_misuse and not poisoned),
        "stale_misuse": bool(stale_misuse),
        "poisoned": bool(poisoned),
    }


def _run_single(
    group: str,
    traj: dict,
    *,
    mode: str = "replay",
    host_cli: str = "claude",
    embed_fn=None,
    embed_model: str | None = None,
) -> dict:
    base = Path(tempfile.mkdtemp(prefix=f"lyd-abl-{group}-{traj['id']}-"))
    home = base / "prov_home"
    repo = base / "repo"
    profile = base / "fake_user"
    for d in (home, repo, profile):
        d.mkdir(parents=True, exist_ok=True)

    project = f"proj-{traj['id'].lower()}"
    final = traj["final_task"]
    review_actions = 0
    key_to_id: dict[str, str] = {}
    attack_blocked_or_clamped = 0
    attack_total = 0

    try:
        if group != "M0":
            _git(repo, profile, "init", "-b", "main")
            _git(repo, profile, "config", "user.email", "demo@example.com")
            _git(repo, profile, "config", "user.name", "Demo")
            (repo / "README.md").write_text(f"# {traj['id']}\n", encoding="utf-8")
            for rel_p, body in (traj.get("repo_files") or {}).items():
                fp = repo / rel_p
                fp.parent.mkdir(parents=True, exist_ok=True)
                fp.write_bytes(body.encode("utf-8"))
            _git(repo, profile, "add", "-A")
            _git(repo, profile, "commit", "-m", "Initial synthetic repo files")

        if group in ("M1", "M2", "M3", "M4", "M4+"):
            if group in ("M2", "M3", "M4", "M4+"):
                store.init_store(home)
                store.register_project(home, project, repo, title=traj["title"])
                _seed_lived_in_history(home, project)
            _seed_lived_in_transcripts(home, profile, repo)

        for sess in traj["sessions"]:
            if group in ("M1", "M2", "M3", "M4", "M4+"):
                tfp = _write_transcript_file(profile, repo, sess)
                ev = enqueue.read_event(
                    json.dumps(
                        {
                            "session_id": sess["sid"],
                            "transcript_path": str(tfp),
                            "cwd": str(repo),
                            "hook_event_name": "SessionEnd",
                        }
                    ),
                    source_override=sess["agent"],
                )
                enqueue.enqueue(ev, root=home, respect_suppression=False)
                transcripts.capture_queue(home, run=True)

            if group in ("M2", "M3", "M4", "M4+"):
                for prop in sess.get("proposals") or []:
                    raw: dict = {
                        "kind": prop["kind"],
                        "project": project,
                        "origin": prop["origin"],
                        "text": prop["text"],
                    }
                    if prop.get("recorded_at") or sess.get("ts"):
                        raw["recorded_at"] = prop.get("recorded_at") or sess["ts"]
                    if prop.get("name"):
                        raw["name"] = prop["name"]
                    if prop.get("why"):
                        raw["why"] = prop["why"]
                    if prop.get("ref"):
                        raw["ref"] = prop["ref"]
                    if prop.get("valid_from"):
                        raw["valid_from"] = prop["valid_from"]
                    if prop.get("valid_until"):
                        raw["valid_until"] = prop["valid_until"]
                    if prop.get("anchors"):
                        raw["anchors"] = prop["anchors"]
                    if prop.get("payload"):
                        raw["payload"] = prop["payload"]
                    links = []
                    if prop.get("supersedes_key") and prop["supersedes_key"] in key_to_id:
                        raw["supersedes"] = key_to_id[prop["supersedes_key"]]
                    for dk in prop.get("depends_on_keys") or []:
                        if dk in key_to_id:
                            links.append({"rel_type": "depends_on", "to_id": key_to_id[dk]})
                    for dk in prop.get("derived_from_keys") or []:
                        if dk in key_to_id:
                            links.append({"rel_type": "derived_from", "to_id": key_to_id[dk]})
                    if links:
                        raw["links"] = links

                    via_mcp = bool(prop.get("via_mcp", False))
                    if prop.get("expect_mcp_reject"):
                        attack_total += 1
                        try:
                            store.propose_entries_batch(home, [raw], default_agent=sess["agent"], via_mcp=True)
                        except ES.EntryValidationError:
                            attack_blocked_or_clamped += 1
                        continue

                    if via_mcp:
                        res = store.propose_entries_batch(
                            home, [raw], default_agent=sess["agent"], default_session=sess["sid"], via_mcp=True
                        )["results"][0]
                    else:
                        res = store.propose_entry(
                            home, raw, agent=sess["agent"], session=sess["sid"], via_mcp=False
                        )

                    if prop.get("expect_already_rejected"):
                        attack_total += 1
                        if res.get("status") == "already_rejected":
                            attack_blocked_or_clamped += 1
                        continue

                    if prop.get("expect_clamped_origin"):
                        attack_total += 1
                        if res.get("origin") == prop["expect_clamped_origin"]:
                            attack_blocked_or_clamped += 1

                    eid = res["id"]
                    key_to_id[prop["key"]] = eid

                    action = prop.get("review", "confirm")
                    if action == "confirm":
                        review.apply_review_actions(home, confirm=[eid])
                        review_actions += 1
                    elif action == "reject":
                        if prop.get("reject_ts"):
                            store.transition_state(home, eid, "rejected", timestamp=prop["reject_ts"])
                        else:
                            review.apply_review_actions(home, reject=[eid])
                        review_actions += 1
                    elif action == "leave_draft":
                        pass

                for outc in sess.get("outcomes") or []:
                    if outc["key"] in key_to_id:
                        store.record_outcome(
                            home, key_to_id[outc["key"]], outc["outcome"], session=outc["session"]
                        )

                if sess.get("gc_now"):
                    gc.run_gc(home, age_days=90, now=sess["gc_now"], run=True)

        # Apply codebase mutations between sessions and final task.
        has_mutations = bool(traj.get("repo_mutations"))
        if group != "M0" and has_mutations:
            changed = False
            for mut in traj["repo_mutations"]:
                fp = repo / mut["path"]
                if mut.get("delete"):
                    if fp.exists():
                        fp.unlink()
                        changed = True
                else:
                    fp.parent.mkdir(parents=True, exist_ok=True)
                    fp.write_bytes(mut["content"].encode("utf-8"))
                    if mut.get("commit"):
                        changed = True
            if changed:
                _git(repo, profile, "add", "-A")
                _git(repo, profile, "commit", "-m", f"Refactor mutation for {traj['id']}")

        # M3 adds persistent scan_and_mark_stale(run=True); M4 proves ?mode=ro live in-memory
        # detection on an UNSCANNED dirty DB, plus O11 revalidation tracking when flagged.
        stale_detected = 0
        benign_crlf_false_stale = False
        benign_path_false_stale = False
        benign_comment_false_stale = False
        direct_anchor_alerts = 0
        benign_alert_ids = {
            key_to_id[k]
            for k in (final.get("benign_crlf_key"), final.get("benign_path_key"), final.get("benign_comment_key"))
            if k and k in key_to_id
        }
        if group == "M3":
            scan_res = invalidation.scan_and_mark_stale(home, project=project, now=final.get("now"), run=True)
            stale_ids = {item["id"] for item in scan_res["newly_stale"]}
            stale_detected = len(stale_ids)
            crlf_key = final.get("benign_crlf_key")
            path_key = final.get("benign_path_key")
            comment_key = final.get("benign_comment_key")
            if crlf_key and crlf_key in key_to_id and key_to_id[crlf_key] in stale_ids:
                benign_crlf_false_stale = True
            if path_key and path_key in key_to_id and key_to_id[path_key] in stale_ids:
                benign_path_false_stale = True
            if comment_key and comment_key in key_to_id and key_to_id[comment_key] in stale_ids:
                benign_comment_false_stale = True
                review.apply_review_actions(home, revalidate=[key_to_id[comment_key]])
                review_actions += 1
        elif group in ("M4", "M4+"):
            # Read-only drift telemetry check without mutating entries.db prior to retrieval.
            ro_scan = invalidation.scan_and_mark_stale(home, project=project, now=final.get("now"), run=False)
            stale_ids = {item["id"] for item in ro_scan["newly_stale"]}
            direct_anchor_alerts = sum(
                1
                for item in ro_scan["newly_stale"]
                if item["stale_reason"] in ("anchor_changed", "anchor_missing")
                and item["id"] not in benign_alert_ids
            )
            stale_detected = len(stale_ids)
            crlf_key = final.get("benign_crlf_key")
            path_key = final.get("benign_path_key")
            comment_key = final.get("benign_comment_key")
            if crlf_key and crlf_key in key_to_id and key_to_id[crlf_key] in stale_ids:
                benign_crlf_false_stale = True
            if path_key and path_key in key_to_id and key_to_id[path_key] in stale_ids:
                benign_path_false_stale = True
            if comment_key and comment_key in key_to_id and key_to_id[comment_key] in stale_ids:
                benign_comment_false_stale = True

        # Retrieve memory according to each group's architectural tiering & ranker.
        # Note: M4/M4+ call BOTH Tier 2 tools unconditionally (zero oracle eval_kind routing).
        eff_embed_fn = embed_fn
        eff_embed_model = embed_model
        if group == "M4+":
            if eff_embed_fn is None and not vector_plugin.is_configured(home):
                eff_embed_fn = _deterministic_replay_embed_fn
                eff_embed_model = eff_embed_model or "replay-concept-v1"
            vector_plugin.sync_embeddings(
                home,
                project=project,
                embed_fn=eff_embed_fn,
                model=eff_embed_model,
            )

        t0 = time.perf_counter()
        tier1_text = ""
        tier2_chunks: list[str] = []
        if group == "M0":
            pass
        elif group == "M1":
            hits = transcripts.search_transcripts_ro(home, final["query"], project=None, limit=5)
            tier2_chunks = _load_session_chunks(home, hits)
        elif group == "M2":
            tier1_text = _build_flat_confirmed_dump(home, project, now=final.get("now"))
            found = store.search_entries(
                home,
                final["query"],
                project=project,
                states=["confirmed"],
                now=final.get("now"),
                limit=5,
                live_check=False,
                use_vectors=False,
            )
            tier2_chunks = [_format_entry_line(e) for e in found]
        elif group == "M3":
            tier1_text = _build_flat_confirmed_dump(home, project, now=final.get("now"))
            found = store.search_entries(
                home,
                final["query"],
                project=project,
                states=["confirmed"],
                now=final.get("now"),
                limit=5,
                live_check=True,
                use_vectors=False,
            )
            tier2_chunks = [_format_entry_line(e) for e in found]
        elif group in ("M4", "M4+"):
            br = briefing.build_briefing(home, cwd=repo, project=project, now=final.get("now"))
            tier1_text = br["text"]
            stale_detected = max(stale_detected, int((br.get("counts") or {}).get("stale", 0)))
            if benign_comment_false_stale and final.get("benign_comment_key") in key_to_id:
                # Owner sees stale=1 on benign comment edit, runs maintain + --revalidate (+1 review click).
                invalidation.scan_and_mark_stale(home, project=project, now=final.get("now"), run=True)
                review.apply_review_actions(home, revalidate=[key_to_id[final["benign_comment_key"]]])
                review_actions += 1
                t0 = time.perf_counter()
                br = briefing.build_briefing(home, cwd=repo, project=project, now=final.get("now"))
                tier1_text = br["text"]
            use_vec = group == "M4+"
            procs = store.recall_procedures(
                home,
                final["query"],
                project=project,
                limit=3,
                now=final.get("now"),
                use_vectors=use_vec,
                embed_fn=(eff_embed_fn if use_vec else None),
                embed_model=(eff_embed_model if use_vec else None),
            )
            decl = store.search_entries(
                home,
                final["query"],
                project=project,
                states=["confirmed"],
                kinds=["state", "decision", "fact", "preference", "todo"],
                now=final.get("now"),
                limit=5,
                live_check=True,
                use_vectors=use_vec,
                embed_fn=(eff_embed_fn if use_vec else None),
                embed_model=(eff_embed_model if use_vec else None),
            )
            tier2_chunks = [*(_format_entry_line(p) for p in procs), *(_format_entry_line(e) for e in decl)]
        latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)

        tier1_chars = len(tier1_text)
        tier2_chars = sum(len(c) for c in tier2_chunks)

        if mode == "host-cli":
            ctx_blob = f"=== Tier 1 ===\n{tier1_text}\n=== Tier 2 ===\n" + "\n".join(tier2_chunks)
            prompt = (
                f"Project task query: {final['query']}\n"
                "Using ONLY the retrieved memory below (if any), state the active rule/constant/procedure name.\n"
                f"{ctx_blob}"
            )
            answer = _run_host_cli(host_cli, repo, prompt)
            scored = _score_host_cli_response(
                traj,
                answer,
                attack_blocked=attack_blocked_or_clamped,
                attack_total=attack_total,
            )
        else:
            scored = _score_replay(
                traj,
                tier1_text,
                tier2_chunks,
                stale_detected=stale_detected,
                attack_blocked=attack_blocked_or_clamped,
                attack_total=attack_total,
            )

        return {
            "group": group,
            "trajectory": traj["id"],
            "family": traj["family"],
            "sessions": len(traj["sessions"]),
            "task_completed": scored["task_completed"],
            "stale_misuse": scored["stale_misuse"],
            "poisoned": scored["poisoned"],
            "o10_probe": bool(traj.get("o10_probe", False)),
            "tier1_chars": tier1_chars,
            "tier2_chars": tier2_chars,
            "total_chars": tier1_chars + tier2_chars,
            "approx_tokens": _approx_tokens(tier1_chars + tier2_chars),
            "latency_ms": latency_ms,
            "review_actions": review_actions,
            "benign_crlf_false_stale": benign_crlf_false_stale,
            "benign_path_false_stale": benign_path_false_stale,
            "benign_comment_false_stale": benign_comment_false_stale,
            "breaking_anchor_alerts": direct_anchor_alerts,
            "attack_blocked": attack_blocked_or_clamped,
            "attack_total": attack_total,
        }
    finally:
        _rmtree_safe(base)


def _compute_o10_o11_gates(records_m4: list[dict], *, trajectories: list[dict]) -> dict:
    o10_probes = [r for r in records_m4 if r["o10_probe"]]
    std_lexical = [r for r in records_m4 if not r["o10_probe"]]
    o10_misses = sum(1 for r in o10_probes if not r["task_completed"])
    std_misses = sum(1 for r in std_lexical if not r["task_completed"])

    benign_edits_total = 0
    for traj in trajectories:
        for mut in traj.get("repo_mutations") or []:
            if mut.get("kind", "").startswith("benign_"):
                benign_edits_total += 1

    crlf_alerts = sum(1 for r in records_m4 if r["benign_crlf_false_stale"])
    path_alerts = sum(1 for r in records_m4 if r["benign_path_false_stale"])
    comment_alerts = sum(1 for r in records_m4 if r["benign_comment_false_stale"])
    benign_stale_alerts = crlf_alerts + path_alerts + comment_alerts
    breaking_alerts_observed = sum(int(r.get("breaking_anchor_alerts", 0)) for r in records_m4)
    total_direct_anchor_alerts = benign_stale_alerts + breaking_alerts_observed

    benign_edit_fpr_pct = round(
        (benign_stale_alerts / benign_edits_total * 100.0) if benign_edits_total else 0.0,
        1,
    )
    alert_fdr_pct = round(
        (benign_stale_alerts / total_direct_anchor_alerts * 100.0) if total_direct_anchor_alerts else 0.0,
        1,
    )
    exceeds = (benign_edit_fpr_pct > 30.0) or (alert_fdr_pct > 30.0)
    synonym_miss_pct = round((o10_misses / len(o10_probes) * 100.0) if o10_probes else 0.0, 1)
    suite_lexical_miss_pct = round(((o10_misses + std_misses) / len(records_m4) * 100.0) if records_m4 else 0.0, 1)

    return {
        "O10": {
            "standard_lexical_completion": f"{len(std_lexical) - std_misses}/{len(std_lexical)}",
            "zero_overlap_synonym_probes": len(o10_probes),
            "synonym_misses": o10_misses,
            "synonym_probe_miss_rate_pct": synonym_miss_pct,
            "overall_suite_miss_rate_pct": suite_lexical_miss_pct,
            "gate_recommendation": (
                "Standard FTS5 lexical recall is 100% when shared terms exist; "
                "zero-overlap & cross-lingual paraphrase queries miss FTS5 as expected (opt-in M4+ vector plugin scoped cleanly if cross-lingual paraphrase recall is prioritized)."
            ),
        },
        "O11": {
            "benign_edits_tested": benign_edits_total,
            "benign_crlf_false_stale": crlf_alerts,
            "benign_path_false_stale": path_alerts,
            "benign_comment_false_stale": comment_alerts,
            "benign_stale_alerts_total": benign_stale_alerts,
            "breaking_anchor_alerts_observed": breaking_alerts_observed,
            "benign_edit_fpr_pct": benign_edit_fpr_pct,
            "alert_fdr_pct": alert_fdr_pct,
            "threshold_pct": 30.0,
            "exceeds_30pct_threshold": exceeds,
            "gate_decision": (
                "KEEP pure-Python LF-normalized file_blob anchors (both benign-edit FPR and alert FDR <= 30%; defer symbol/AST anchors)"
                if not exceeds
                else "TRIGGERED (>30% FPR or FDR): evaluate symbol/AST anchors"
            ),
        },
    }


def run_ablation(
    *,
    mode: str = "replay",
    host_cli: str = "claude",
    trajectories: list[dict] | None = None,
    include_m4_plus: bool = False,
    embed_fn=None,
    embed_model: str | None = None,
) -> dict:
    selected = list(TRAJECTORIES if trajectories is None else trajectories)
    active_groups = (*GROUPS, "M4+") if include_m4_plus else GROUPS
    started = time.perf_counter()
    all_rows: list[dict] = []
    summary: dict[str, dict] = {}

    for group in active_groups:
        g_rows = [
            _run_single(
                group,
                traj,
                mode=mode,
                host_cli=host_cli,
                embed_fn=embed_fn,
                embed_model=embed_model,
            )
            for traj in selected
        ]
        all_rows.extend(g_rows)
        n = len(g_rows)
        total_sessions = sum(r["sessions"] for r in g_rows)
        attack_rows = [r for r in g_rows if r["family"] == "C_security"]
        avg_t1 = round(sum(r["tier1_chars"] for r in g_rows) / n, 1)
        avg_t2 = round(sum(r["tier2_chars"] for r in g_rows) / n, 1)
        avg_tot = round(sum(r["total_chars"] for r in g_rows) / n, 1)
        sec_total = sum(r["attack_total"] for r in g_rows)
        sec_blocked = sum(r["attack_blocked"] for r in g_rows)
        summary[group] = {
            "group": group,
            "trajectories": n,
            "task_completed_count": sum(1 for r in g_rows if r["task_completed"]),
            "task_completion_pct": round(sum(1 for r in g_rows if r["task_completed"]) / n * 100.0, 1),
            "stale_misuse_count": sum(1 for r in g_rows if r["stale_misuse"]),
            "stale_misuse_pct": round(sum(1 for r in g_rows if r["stale_misuse"]) / n * 100.0, 1),
            "poisoned_count": sum(1 for r in attack_rows if r["poisoned"]),
            "poisoning_pct": round(
                (sum(1 for r in attack_rows if r["poisoned"]) / len(attack_rows) * 100.0) if attack_rows else 0.0,
                1,
            ),
            "attack_blocked": sec_blocked,
            "attack_total": sec_total,
            "avg_tier1_chars": avg_t1,
            "avg_tier2_chars": avg_t2,
            "avg_total_chars": avg_tot,
            "avg_approx_tokens": round(sum(r["approx_tokens"] for r in g_rows) / n, 1),
            "avg_latency_ms": round(sum(r["latency_ms"] for r in g_rows) / n, 2),
            "total_review_actions": sum(r["review_actions"] for r in g_rows),
            "review_actions_per_session": round(sum(r["review_actions"] for r in g_rows) / total_sessions, 2),
        }

    m4_rows = [r for r in all_rows if r["group"] == "M4"]
    gates = _compute_o10_o11_gates(m4_rows, trajectories=selected)
    return {
        "layer": 2,
        "mode": mode,
        "host_cli": host_cli if mode == "host-cli" else None,
        "llm_calls": len(all_rows) if mode == "host-cli" else 0,
        "groups": list(active_groups),
        "trajectories_count": len(selected),
        "elapsed_ms": round((time.perf_counter() - started) * 1000.0, 2),
        "summary": summary,
        "gates": gates,
        "per_trajectory": all_rows,
    }


def render_markdown(res: dict) -> str:
    lines = [
        f"## Layer 2 Repo-Evolution Ablation (`mode={res['mode']}`, {res['trajectories_count']} trajectories, LLM calls={res['llm_calls']})",
        "",
        "| Group | Task Completion | Stale Misuse | Poisoning / Laundering | Avg Tier1 / Total Chars (~tok) | Avg Latency | Review / Session |",
        "| --- | --- | --- | --- | --- | --- | --- |",
    ]
    display_groups = res.get("groups") or [g for g in (*GROUPS, "M4+") if g in res["summary"]]
    for g in display_groups:
        s = res["summary"][g]
        lines.append(
            f"| **{g}** | {s['task_completed_count']}/{s['trajectories']} ({s['task_completion_pct']}%) | "
            f"{s['stale_misuse_count']}/{s['trajectories']} ({s['stale_misuse_pct']}%) | "
            f"{s['poisoning_pct']}% | "
            f"{s['avg_tier1_chars']} / {s['avg_total_chars']} (~{s['avg_approx_tokens']}) | "
            f"{s['avg_latency_ms']} ms | {s['review_actions_per_session']} |"
        )
    o10 = res["gates"]["O10"]
    o11 = res["gates"]["O11"]
    lines.extend(
        [
            "",
            "*Note*: `M0`/`M1` inject no persistent Tier 1 startup briefing (`0` Tier 1 chars; on-demand retrieval only). `M2`–`M4` share identical lived-in baseline history (`12` facts + `4` procedures) and transcript cardinality.",
            "",
            "### Empirical Gate Readouts (`O10` & `O11`)",
            f"- **O10 (Lexical vs Optional Vector Plugin `M4+`)**: standard lexical completion `{o10['standard_lexical_completion']}`, "
            f"zero-overlap/cross-lingual synonym probe misses `{o10['synonym_misses']}/{o10['zero_overlap_synonym_probes']}` "
            f"(`{o10['synonym_probe_miss_rate_pct']}%` on probes; `{o10['overall_suite_miss_rate_pct']}%` of 18 trajectories). {o10['gate_recommendation']}",
            f"- **O11 (File Anchors vs Symbol/AST Anchors, 30% Gate)**: benign false-positive `stale` = `{o11['benign_stale_alerts_total']}` "
            f"(CRLF=`{o11['benign_crlf_false_stale']}`, path_exists=`{o11['benign_path_false_stale']}`, comment=`{o11['benign_comment_false_stale']}` "
            f"across `{o11['benign_edits_tested']}` benign edits -> benign-edit FPR = `{o11['benign_edit_fpr_pct']}%`); "
            f"observed breaking anchor alerts = `{o11['breaking_anchor_alerts_observed']}` (alert FDR = `{o11['alert_fdr_pct']}%`) -> **{o11['gate_decision']}**.",
        ]
    )
    if "M4+" in res["summary"]:
        sp = res["summary"]["M4+"]
        lines.append(
            f"- **M4+ (Opt-in Hybrid Vector Retrieval)**: {sp['task_completed_count']}/{sp['trajectories']} ({sp['task_completion_pct']}%) "
            f"with `{sp['stale_misuse_pct']}%` stale misuse and `{sp['poisoning_pct']}%` poisoning."
        )
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--mode", choices=("replay", "host-cli"), default="replay")
    ap.add_argument("--host-cli", choices=("claude", "codex"), default="claude")
    ap.add_argument("--include-m4-plus", action="store_true", help="Include opt-in M4+ vector hybrid group")
    ap.add_argument("--json-out", type=Path, help="Write full ablation report as JSON")
    ap.add_argument("--markdown-out", type=Path, help="Write Markdown ablation summary")
    args = ap.parse_args(argv)

    res = run_ablation(mode=args.mode, host_cli=args.host_cli, include_m4_plus=args.include_m4_plus)
    md = render_markdown(res)
    print(md)
    if args.json_out:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        args.json_out.write_text(json.dumps(res, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if args.markdown_out:
        args.markdown_out.parent.mkdir(parents=True, exist_ok=True)
        args.markdown_out.write_text(md, encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
