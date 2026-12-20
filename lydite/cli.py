#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Core CLI entrypoint (`lyd`) for Lydite memory store."""

from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
import unicodedata
from pathlib import Path

from lydite import entry_schema as ES
from lydite import (
    briefing,
    compilation,
    fold_plan,
    folding,
    gc,
    hooks,
    maintain,
    mcp_server,
    render_note,
    review,
    skills_export,
    store,
    transcripts,
)


def _configure_utf8() -> None:
    for stream in (sys.stdout, sys.stderr):
        if stream is not None and hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass


def _derive_project_id(name: str) -> str:
    slug = re.sub(r"[^a-z0-9._-]+", "-", name.strip().lower()).strip("._-")
    if not slug or not slug[0].isalnum():
        slug = f"proj-{slug}" if slug else "default"
    return slug[:128]


def _validate_project_id(project_id: str) -> str:
    if not isinstance(project_id, str):
        raise ES.EntryValidationError("project id must be a string")
    if any(unicodedata.category(c) in ("Cc", "Cf") for c in project_id):
        raise ES.EntryValidationError("project id contains control characters")
    cleaned = unicodedata.normalize("NFKC", project_id).strip()
    if not cleaned or len(cleaned) > 128:
        raise ES.EntryValidationError("project id must be 1..128 characters")
    return cleaned


def _resolve_root(root_arg: str | None) -> Path:
    return Path(root_arg) if root_arg else store.default_data_root()


def _print_json(data: object) -> None:
    sys.stdout.write(json.dumps(data, ensure_ascii=False, indent=2) + "\n")


def _cmd_init(args: argparse.Namespace, root: Path, root_arg: str | None = None) -> int:
    target = Path(args.path) if args.path else Path.cwd()
    if not target.is_dir():
        sys.stderr.write(f"error: directory does not exist: {target}\n")
        return 1
    canonical = store.canonical_repo_root(target)
    pid = _validate_project_id(args.id) if args.id is not None else _derive_project_id(canonical.name)
    _ = store._clean_project_title(args.title)
    db = store.init_store(root)
    reg = store.register_project(root, pid, canonical, title=args.title or "")
    out: dict = {"data_root": str(root), "db_path": str(db), **reg}
    if getattr(args, "setup", None):
        setup_res = hooks.setup_host(args.setup, run=True, root=root_arg)
        out["setup"] = setup_res
    if args.json:
        _print_json(out)
    else:
        sys.stdout.write(f"Initialized store: {db}\n")
        sys.stdout.write(f"Registered project {reg['project_id']!r} -> {canonical.as_posix()}\n")
        if "setup" in out:
            applied = [f["path"] for f in out["setup"]["files"] if f["applied"]]
            sys.stdout.write(
                f"Configured host wiring ({args.setup}): {len(applied)} file(s) updated.\n"
            )
    return 0


def _cmd_doctor(args: argparse.Namespace, root: Path) -> int:
    from lydite import __version__, vector_plugin

    fts_trigram_ok = False
    mem_con = sqlite3.connect(":memory:")
    try:
        mem_con.execute("CREATE VIRTUAL TABLE _probe USING fts5(x, tokenize='trigram')")
        fts_trigram_ok = True
    except sqlite3.Error:
        fts_trigram_ok = False
    finally:
        mem_con.close()

    st = store.store_status(root)
    cwd_proj = store.resolve_project(root, Path.cwd()) if st["db_exists"] else None
    wiring = hooks.inspect_host_wiring()
    emb = dict(st.get("embeddings") or {})
    if args.ping and emb.get("enabled"):
        try:
            vec = vector_plugin.embed_texts(["lydite health probe"])
            emb["ping_ok"] = bool(vec and vec[0])
            emb["ping_dim"] = len(vec[0]) if vec and vec[0] else 0
        except Exception as exc:
            emb["ping_ok"] = False
            emb["ping_error"] = str(exc)

    report = {
        "version": __version__,
        "python": sys.version.split()[0],
        "sqlite": sqlite3.sqlite_version,
        "fts5_trigram": fts_trigram_ok,
        "data_root": st["data_root"],
        "db_exists": st["db_exists"],
        "projects": st["projects"],
        "cwd_project": cwd_proj,
        "counts": st["counts"],
        "queued_events": st["queued_events"],
        "captured_sessions": st.get("captured_sessions", 0),
        "wiring": wiring,
        "embeddings": emb,
    }
    if args.json:
        _print_json(report)
        return 0 if fts_trigram_ok else 1

    ok_tag = "OK" if fts_trigram_ok else "FAIL (requires SQLite >= 3.34)"
    sys.stdout.write(f"Lydite v{__version__} | Python {report['python']} | SQLite {report['sqlite']} | FTS5 trigram: {ok_tag}\n")
    st_lbl = "initialized" if st["db_exists"] else "not initialized (run `lyd init`)"
    sys.stdout.write(f"Data root: {st['data_root']} ({st_lbl})\n")
    sys.stdout.write(
        f"Current directory project: {cwd_proj or '(unregistered — run `lyd init` in repo)'} "
        f"| Total projects: {st['projects']}\n"
    )
    cc = wiring["claude_code"]
    cx = wiring["codex"]
    sys.stdout.write(
        f"Claude Code wiring: hooks={'yes' if cc['hooks_configured'] else 'no'}, "
        f"mcp={'yes' if cc['mcp_configured'] else 'no'}\n"
    )
    sys.stdout.write(
        f"Codex wiring:       hooks={'yes' if cx['hooks_configured'] else 'no'}, "
        f"mcp={'yes' if cx['mcp_configured'] else 'no'}\n"
    )
    if emb.get("enabled"):
        ping_str = ""
        if "ping_ok" in emb:
            ping_str = f", ping={'OK (' + str(emb.get('ping_dim', 0)) + 'd)' if emb['ping_ok'] else 'FAIL: ' + str(emb.get('ping_error'))}"
        sys.stdout.write(
            f"Embeddings:         enabled ({emb['model']} @ {emb['url']}, cached={emb.get('cached_vectors', 0)}{ping_str})\n"
        )
    else:
        sys.stdout.write("Embeddings:         optional / unconfigured (FTS5 lexical active)\n")
    return 0 if fts_trigram_ok else 1


def _cmd_status(args: argparse.Namespace, root: Path) -> int:
    st = store.store_status(root)
    if args.json:
        _print_json(st)
        return 0
    state_label = "initialized" if st["db_exists"] else "uninitialized"
    sys.stdout.write(f"Store: {st['data_root']} ({state_label}, {st['db_bytes']} bytes)\n")
    last_cap = f" | Last capture: {st['last_captured_at']}" if st.get("last_captured_at") else ""
    sys.stdout.write(
        f"Projects: {st['projects']} | Tombstones: {st['tombstones']} | Queued: {st['queued_events']} "
        f"| Captured: {st.get('captured_sessions', 0)}{last_cap}\n"
    )
    counts = ", ".join(f"{s}={st['counts'].get(s, 0)}" for s in ES.STATES)
    sys.stdout.write(f"Entries: {counts}\n")
    emb = st.get("embeddings") or {}
    if emb.get("enabled"):
        sys.stdout.write(
            f"Embeddings: enabled ({emb['model']} via {emb['url']}, source={emb['source']}, "
            f"auto_sync={emb['auto_sync']}, cached={emb.get('cached_vectors', 0)})\n"
        )
    else:
        sys.stdout.write("Embeddings: unconfigured (FTS5 only; run `lyd config embed --url ... --model ...`)\n")
    return 0


def _cmd_config(args: argparse.Namespace, root: Path) -> int:
    from lydite import vector_plugin

    if args.config_section == "embed":
        if args.clear:
            cfg = vector_plugin.save_file_config(root=root, clear=True)
        elif args.url is not None or args.model is not None:
            current = vector_plugin.load_file_config(root=root)
            eff_url = args.url if args.url is not None else str(current.get("url") or "")
            eff_model = args.model if args.model is not None else str(current.get("model") or "")
            eff_key_env = (
                args.api_key_env
                if args.api_key_env is not None
                else str(current.get("api_key_env") or "")
            )
            eff_timeout = (
                args.timeout
                if args.timeout is not None
                else float(current.get("timeout") or vector_plugin.DEFAULT_TIMEOUT)
            )
            eff_auto = not args.no_auto_sync
            cfg = vector_plugin.save_file_config(
                root=root,
                url=eff_url,
                model=eff_model,
                api_key_env=eff_key_env,
                timeout=eff_timeout,
                auto_sync=eff_auto,
            )
        else:
            cfg = vector_plugin.get_config(root=root)

        safe_out = {k: v for k, v in cfg.items() if k != "api_key"}
        safe_out["has_api_key"] = bool(cfg.get("api_key"))
        if args.json:
            _print_json(safe_out)
            return 0
        if safe_out["enabled"]:
            sys.stdout.write(
                f"Embedding config ({safe_out['source']}): model={safe_out['model']} "
                f"url={safe_out['url']} timeout={safe_out['timeout']}s "
                f"auto_sync={safe_out['auto_sync']} config={safe_out['config_path']}\n"
            )
        else:
            sys.stdout.write(
                f"Embedding config: unconfigured (config={safe_out['config_path']})\n"
            )
        return 0
    raise ES.EntryValidationError(f"unknown config section: {args.config_section!r}")


def _cmd_show(args: argparse.Namespace, root: Path) -> int:
    entry = store.get_entry(root, args.id, include_evidence=args.with_evidence)
    if entry is None:
        sys.stderr.write(f"error: entry not found: {args.id}\n")
        return 1
    if args.json:
        _print_json(entry)
        return 0
    lines = [
        f"ID: {entry['id']}",
        f"State: {entry['state']} | Kind: {entry['kind']} | Origin: {entry['origin']} | Project: {entry['project'] or '-'}",
    ]
    if entry.get("name"):
        lines.append(f"Name: {entry['name']}")
    if entry.get("tags"):
        lines.append(f"Tags: {', '.join(entry['tags'])}")
    if entry.get("contested"):
        lines.append(f"Contested by: {', '.join(entry.get('contested_by', ()))}")
    lines.append(f"Recorded: {entry['recorded_at']} | Valid from: {entry['valid_from']}")
    if entry.get("event_time"):
        lines.append(f"Event time: {entry['event_time']}")
    if entry.get("valid_until"):
        lines.append(f"Valid until: {entry['valid_until']}")
    if entry.get("superseded_at"):
        lines.append(f"Superseded at: {entry['superseded_at']}")
    if entry.get("reviewed_at"):
        lines.append(f"Reviewed: {entry['reviewed_at']} by {entry.get('reviewed_by') or '-'}")
    if entry.get("stale_reason"):
        lines.append(f"Stale reason: {entry['stale_reason']}")
    lines.append(f"Text: {entry['text']}")
    if entry.get("why"):
        lines.append(f"Why: {entry['why']}")
    if entry.get("payload"):
        lines.append(f"Payload: {json.dumps(entry['payload'], ensure_ascii=False)}")
    lines.append(
        f"Counters: used={entry['used_count']} helped={entry['helped_count']} failed={entry['failed_count']}"
    )
    if entry.get("sources"):
        lines.append(f"Sources ({len(entry['sources'])}):")
        for src in entry["sources"]:
            ref = f" ref={src['ref']}" if src.get("ref") else ""
            lines.append(f"  - {src['agent']} [{src['session'] or '-'}] ({src['origin']}){ref}")
    if entry.get("links"):
        lines.append(f"Links ({len(entry['links'])}):")
        for lk in entry["links"]:
            lines.append(f"  - {lk['from_id']} --{lk['rel_type']}--> {lk['to_id']}")
    if entry.get("anchors"):
        from lydite import anchors as ANC

        rev_num = int(entry.get("grounding_rev") or 1)
        lines.append(f"Anchors ({len(entry['anchors'])}, rev={rev_num}):")
        for anc in entry["anchors"]:
            sel_disp = ANC.format_selector_display(anc.get("selector") or ())
            loc = f"{anc['rel_path']}#{sel_disp}" if sel_disp else anc["rel_path"]
            lines.append(f"  - {anc['anchor_kind']}: {loc} ({anc['anchor_hash'] or '-'})")
    if entry.get("evidence"):
        lines.append(f"Evidence ({len(entry['evidence'])}):")
        for ev in entry["evidence"]:
            lines.append(
                f"  - [{ev['kind']}] {ev.get('agent') or '-'}[{ev.get('session') or '-'}]: {ev['snippet']}"
            )
    sys.stdout.write("\n".join(lines) + "\n")
    return 0


def _cmd_search(args: argparse.Namespace, root: Path) -> int:
    recon: dict = {}
    ev_opt: bool | str = (
        True
        if args.with_evidence
        else ("excerpt" if args.excerpt_only else ("auto" if args.auto_evidence else False))
    )
    results = store.search_entries(
        root,
        args.query,
        kinds=args.kind,
        states=args.state,
        origins=args.origin,
        project=args.project,
        as_of=args.as_of,
        limit=args.limit,
        use_vectors=(False if args.no_vector else None),
        expand_hops=args.expand_hops,
        include_evidence=ev_opt,
        adaptive_limit=args.adaptive_limit,
        event_after=args.after,
        event_before=args.before,
        sort_by=args.sort,
        recon_out=recon if args.auto_transcripts else None,
    )
    conf: dict | None = None
    tx_hits: list[dict] = []
    if args.auto_transcripts:
        conf = store.assess_retrieval_confidence(args.query, results)
        if conf["should_fallback"] and args.as_of is None:
            tx_hits = transcripts.search_transcripts_ro(
                root,
                args.query,
                project=args.project,
                limit=min(max(1, args.limit), 5),
                trusted_only=True,
            )
            suppressed = recon.get("suppressed_sessions", set())
            tx_hits = [hit for hit in tx_hits if hit.get("session_id") not in suppressed]
    if args.json:
        payload: dict = {"count": len(results), "results": results}
        if args.auto_transcripts:
            payload["retrieval_confidence"] = conf
            payload["transcripts"] = tx_hits
            if recon.get("cues"):
                payload["reconsolidation_cues"] = recon["cues"]
        _print_json(payload)
        return 0
    if not results and not tx_hits:
        sys.stdout.write("No matching entries.\n")
        return 0
    for idx, entry in enumerate(results, start=1):
        proj = entry["project"] or "-"
        ev_tag = f" [event: {entry['event_time'][:10]}]" if entry.get("event_time") else ""
        contested_tag = " [contested]" if entry.get("contested") else ""
        sys.stdout.write(
            f"{idx}. [{entry['id']}] ({entry['state']} | {entry['kind']} | {entry['origin']} | {proj}){ev_tag}{contested_tag} "
            f"{entry['text']}\n"
        )
        if entry.get("why"):
            sys.stdout.write(f"   why: {entry['why']}\n")
        if entry.get("tags"):
            sys.stdout.write(f"   tags: {', '.join(entry['tags'])}\n")
        for ev in entry.get("evidence", ()):
            sys.stdout.write(f"   evidence [{ev['kind']}]: {ev['snippet']}\n")
    if tx_hits:
        sys.stdout.write("Fallback transcripts (trusted_only):\n")
        for th in tx_hits:
            sys.stdout.write(
                f"  - [{th['agent']}:{th['session_id']}] ({th.get('session_at', '')[:10]}) {th['snippet']}\n"
            )
    return 0


def _cmd_export(args: argparse.Namespace, root: Path) -> int:
    res = store.export_store(root, out_path=args.out)
    if args.out is None:
        if args.json:
            _print_json({"format": res["format"], "records": res["records"], "out_path": None})
        elif hasattr(sys.stdout, "buffer"):
            sys.stdout.flush()
            sys.stdout.buffer.write(res["content"].encode("utf-8"))
            sys.stdout.buffer.flush()
        else:
            sys.stdout.write(res["content"])
        return 0
    if args.json:
        _print_json(
            {
                "format": res["format"],
                "records": res["records"],
                "out_path": res["out_path"],
            }
        )
    else:
        sys.stdout.write(f"Exported {res['records']} records to {res['out_path']}\n")
    return 0


def _cmd_import(args: argparse.Namespace, root: Path) -> int:
    res = store.import_store(root, args.file, run=args.run)
    if args.json:
        _print_json(res)
        return 0
    mode = "Dry-run" if res["dry_run"] else "Imported"
    sys.stdout.write(
        f"{mode}: entries={res['inserted']} skipped_rejected={res['skipped_rejected']} "
        f"skipped_existing={res['skipped_existing']}\n"
    )
    if res["dry_run"]:
        sys.stdout.write("Pass --run to apply import changes.\n")
    return 0



def _cmd_review(args: argparse.Namespace, root: Path) -> int:
    if args.compact and args.for_task is None:
        raise review.ReviewSafetyError("--compact requires --for-task")
    if args.for_task is not None and not args.confirm:
        raise review.ReviewSafetyError("--for-task requires explicit --confirm targets")
    if args.interactive and (
        args.auto_verify or args.edit or args.confirm or args.reject or args.revalidate or args.confirm_all
    ):
        raise review.ReviewError("--interactive cannot be combined with batch action flags")
    if args.auto_verify and (
        args.edit or args.confirm or args.reject or args.revalidate or args.confirm_all
    ):
        raise review.ReviewError("--auto-verify cannot be combined with --edit or batch action flags")
    if (args.run or args.check_cmd is not None) and not args.auto_verify:
        raise review.ReviewError("--run and --check-cmd require --auto-verify")
    if args.edit and (args.confirm or args.reject or args.revalidate or args.confirm_all):
        raise review.ReviewError("--edit cannot be combined with batch action flags")

    if args.interactive:
        res = review.interactive_review(root, project=args.project, kind=args.kind)
        if args.json:
            _print_json(res)
        return 0

    if args.auto_verify:
        res = review.auto_verify_drafts(
            root,
            project=args.project,
            check_cmd=args.check_cmd,
            run=args.run,
        )
        if args.json:
            _print_json(res)
        else:
            mode = "Dry-run auto-verify" if res["dry_run"] else "Auto-verified"
            chk = ""
            if res["check_cmd_passed"] is not None:
                chk = f" check_cmd={'PASS' if res['check_cmd_passed'] else 'FAIL'}"
            sys.stdout.write(
                f"{mode} (project={res['project']}{chk}): scanned={res['scanned']} "
                f"eligible={len(res['eligible'])} verified={len(res['verified'])} "
                f"skipped={len(res['skipped'])}\n"
            )
            for item in res["skipped"][:10]:
                sys.stdout.write(f"  skipped {item['id']}: {item['reason']}\n")
            if res["dry_run"] and res["eligible"]:
                sys.stdout.write("Pass --run to promote eligible tool_verified drafts as reviewer='verifier'.\n")
        return 1 if res["check_cmd_passed"] is False else 0

    if args.edit:
        res = review.edit_entry_interactive(
            root,
            args.edit,
            project=args.project,
            kind=args.kind,
            snapshot=args.snapshot,
        )
        if args.json:
            _print_json(res)
        elif res["status"] == "unchanged":
            sys.stdout.write(f"No changes made to {res['id']}.\n")
        elif res["superseded_id"]:
            sys.stdout.write(f"Edited {res['superseded_id']} -> confirmed {res['id']}.\n")
        else:
            sys.stdout.write(f"Updated and confirmed {res['id']}.\n")
        return 0

    if args.confirm or args.reject or args.revalidate or args.confirm_all:
        res = review.apply_review_actions(
            root,
            confirm=args.confirm or (),
            for_task=args.for_task,
            compact=args.compact,
            reject=args.reject or (),
            revalidate=args.revalidate or (),
            confirm_all=args.confirm_all,
            project=args.project,
            kind=args.kind,
            snapshot=args.snapshot,
        )
        if args.json:
            _print_json(res)
        else:
            retr_str = f" retracted={len(res['retracted'])}" if res.get("retracted") else ""
            sys.stdout.write(
                f"Reviewed: confirmed={len(res['confirmed'])}{retr_str} rejected={len(res['rejected'])} "
                f"revalidated={len(res['revalidated'])}\n"
            )
            if "approved" in res:
                sys.stdout.write(f"Approved for task {res['approved_for_task']}: {len(res['approved'])}\n")
        return 0

    queue = review.list_review_queue(root, project=args.project, kind=args.kind)
    if args.json:
        _print_json(queue)
    else:
        sys.stdout.write(review.format_review_list(queue, verbose=args.verbose))
    return 0


def _cmd_brief(args: argparse.Namespace, root: Path) -> int:
    res = briefing.build_briefing(root, cwd=args.cwd, project=args.project)
    if args.json:
        _print_json(res)
    else:
        sys.stdout.write(res["text"])
    return 0


def _cmd_install_hooks(args: argparse.Namespace, root_arg: str | None) -> int:
    res = hooks.render_hook_config(
        args.target,
        fmt=args.format,
        python_executable=args.python,
        root=root_arg,
    )
    if args.json:
        _print_json(res)
    else:
        sys.stdout.write(res["content"])
    return 0


def _cmd_setup(args: argparse.Namespace, root_arg: str | None) -> int:
    res = hooks.setup_host(
        args.target,
        run=args.run,
        uninstall=args.uninstall,
        python_executable=args.python,
        root=root_arg,
        claude_settings_path=args.claude_settings,
        claude_mcp_path=args.claude_mcp,
        codex_config_path=args.codex_config,
    )
    if args.json:
        _print_json(res)
        return 0

    changed_files = [f for f in res["files"] if f["changed"]]
    if not changed_files:
        sys.stdout.write(f"Host wiring ({res['target']}, {res['action']}): already up to date.\n")
        return 0

    mode = "Dry-run preview" if res["dry_run"] else "Applied"
    sys.stdout.write(f"{mode} ({res['target']}, {res['action']}):\n")
    for item in changed_files:
        bak_note = f" (backup: {item['backup_path']})" if item.get("backup_path") else ""
        sys.stdout.write(f"  - {item['component']}: {item['path']}{bak_note}\n")
        if res["dry_run"] and item.get("diff"):
            for ln in item["diff"].splitlines():
                sys.stdout.write(f"    {ln}\n")
    if res["dry_run"]:
        sys.stdout.write("\nPass --run to write these host configuration updates (existing files are backed up to *.bak).\n")
    return 0


def _cmd_import_chat(args: argparse.Namespace, root: Path) -> int:
    res = transcripts.import_chat_archive(
        root,
        args.file,
        project=args.project,
        provider=args.provider,
    )
    if args.json:
        _print_json(res)
    else:
        provs = ", ".join(res["providers"]) if res["providers"] else "none"
        sys.stdout.write(
            f"Imported {res['imported']} conversation(s) from {res['archive']} "
            f"(providers: {provs}) -> {res['db_path']}\n"
        )
    return 0


def _cmd_export_skill(args: argparse.Namespace, root: Path) -> int:
    res = skills_export.export_skill(
        root,
        args.id,
        args.out,
        name=args.name,
        force=args.force,
    )
    if args.json:
        _print_json(res)
    else:
        sys.stdout.write(f"Exported skill {res['skill_name']!r} -> {res['out_file']} ({res['bytes']} bytes)\n")
    return 0


def _cmd_verify_skill(args: argparse.Namespace, root: Path) -> int:
    res = compilation.verify_procedure_execution(
        root,
        args.id,
        task_id=args.task_id,
        episode_root=args.episode_root,
        check_cmd=args.check_cmd,
        timeout_sec=args.timeout,
    )
    if args.json:
        _print_json(res)
    else:
        verdict = "PASS" if res["passed"] else f"FAIL(exit={res['exit_code']})"
        sys.stdout.write(
            f"Skill receipt {res['receipt_id']} [{verdict}] for {res['entry_id']} "
            f"(corroborated_episodes={res['corroborated_episodes']})\n"
        )
    return 0 if res["passed"] else 1


def _cmd_compile_skill(args: argparse.Namespace, root: Path) -> int:
    slot_map: dict[str, str] = {}
    for raw_pair in args.slot or ():
        if "=" not in raw_pair:
            raise compilation.SkillCompilationError(
                f"invalid --slot specification {raw_pair!r} (expected NAME=LITERAL)"
            )
        k, v = raw_pair.split("=", 1)
        key = k.strip()
        if key in slot_map:
            raise compilation.SkillCompilationError(f"duplicate --slot name {key!r}")
        slot_map[key] = v
    res = compilation.compile_verified_skill(
        root,
        args.id,
        args.out,
        min_episodes=args.min_episodes,
        slots=slot_map or None,
        name=args.name,
        force=args.force,
    )
    if args.json:
        _print_json(res)
    else:
        env = res["capability_envelope"]
        sys.stdout.write(
            f"Compiled corroborated skill {res['skill_name']!r} -> {res['out_file']} "
            f"(episodes={env['corroborated_episodes']}, ifc={env['ifc_taint']})\n"
        )
    return 0


def _cmd_maintain(args: argparse.Namespace, root: Path) -> int:
    if args.no_embed:
        embed_opt: bool | None = False
    elif args.embed:
        embed_opt = True
    else:
        embed_opt = None
    res = maintain.run_maintain(
        root,
        capture=not args.no_capture,
        project=args.project,
        age_days=args.age_days,
        prune_transcripts=args.prune_transcripts,
        transcript_days=args.transcript_days,
        embed=embed_opt,
    )
    if args.json:
        _print_json(res)
    else:
        sys.stdout.write(maintain.format_maintain_report(res))
    return 0


def _cmd_gc(args: argparse.Namespace, root: Path) -> int:
    res = gc.run_gc(
        root,
        age_days=args.age_days,
        prune_transcripts=args.prune_transcripts,
        transcript_days=args.transcript_days,
        run=args.run,
    )
    if args.json:
        _print_json(res)
        return 0
    mode = "Dry-run" if res["dry_run"] else "GC completed"
    sys.stdout.write(
        f"{mode}: pre_scan_stale={res['pre_scan_newly_stale']} candidates={res['candidates']} "
        f"archived={res['archived']} tombstones={res['tombstones_written']} bytes={res['reclaimable_bytes']}\n"
    )
    txp = res.get("transcripts_pruning")
    if txp is not None:
        sys.stdout.write(
            f"Transcripts: scanned={txp['scanned']} eligible={txp['eligible']} "
            f"pruned={txp['pruned']} blocked={txp['blocked']} bytes={txp['reclaimable_bytes']}\n"
        )
    if res["dry_run"]:
        sys.stdout.write("Pass --run to write cold archives and tombstones.\n")
    return 0


def _cmd_capture(args: argparse.Namespace, root: Path) -> int:
    res = transcripts.capture_queue(root, run=not args.dry_run)
    if args.json:
        _print_json(res)
        return 0
    mode = "Dry-run" if res["dry_run"] else "Captured"
    sys.stdout.write(
        f"{mode}: captured={res['captured']} queued={res['queued_events']} "
        f"missing={res['missing_transcripts']} errors={res['errors']}\n"
    )
    return 0


def _cmd_sessions(args: argparse.Namespace, root: Path) -> int:
    rows = transcripts.list_unproposed_sessions(root, project=args.project)
    if args.json:
        _print_json({"count": len(rows), "sessions": rows})
        return 0
    if not rows:
        sys.stdout.write("No unproposed captured sessions.\n")
        return 0
    for idx, s in enumerate(rows, start=1):
        proj = s["project"] or "-"
        sys.stdout.write(
            f"{idx}. [{s['agent']}:{s['session_id']}] ({proj}, {s['session_at']}, msgs={s['message_count']}) "
            f"{s['title']}\n"
        )
    return 0


def _cmd_render_note(args: argparse.Namespace, root: Path) -> int:
    res = render_note.render_project_note(root, args.project, out_path=args.out)
    if args.json:
        _print_json(res)
    elif args.out:
        sys.stdout.write(f"Rendered note for {res['project']!r} -> {res['out_path']} ({res['bytes']} bytes)\n")
    else:
        sys.stdout.write(res["markdown"])
    return 0


def _cmd_fold(args: argparse.Namespace, root: Path) -> int:
    action = args.fold_action
    if action in ("checkpoint", "plan"):
        if args.file == "-":
            raw_json = sys.stdin.read()
        else:
            raw_json = Path(args.file).read_text(encoding="utf-8")
        try:
            payload = json.loads(raw_json)
        except json.JSONDecodeError as exc:
            raise ES.EntryValidationError(f"invalid fold JSON payload: {exc}") from exc
        if action == "plan":
            _print_json(fold_plan.plan_fold(root, payload))
            return 0
        res = folding.fold_context(
            root,
            payload,
            agent=args.agent or "cli",
            session=args.session or "",
            via_mcp=False,
            max_tokens=args.max_tokens,
        )
        if args.json:
            _print_json(res)
        else:
            sys.stdout.write(res["continuation_frame"]["text"])
        return 0

    if action == "resume":
        res = fold_plan.resume_task(
            root,
            project=args.project,
            task_id=args.task_id,
            view=args.view,
            topic=args.topic,
            compact=args.compact,
            capacity=args.capacity,
            max_tokens=args.max_tokens,
        )
        if args.json:
            _print_json(res)
        else:
            sys.stdout.write(res["text"])
        return 0

    if action == "frame":
        res = folding.build_continuation_frame_ro(
            root,
            project=args.project,
            cwd=args.cwd,
            task_id=args.task_id,
            max_tokens=args.max_tokens,
        )
        if args.json:
            _print_json(res)
        else:
            sys.stdout.write(res["text"])
        return 0

    if action == "resolve":
        res = folding.resolve_task_folds(
            root,
            project=args.project,
            task_id=args.task_id,
            status=args.status,
        )
        if args.json:
            _print_json(res)
        else:
            sys.stdout.write(
                f"Task {res['task_id']!r} ({res['project']}) marked {res['status']} "
                f"(checkpoints={res['checkpoints_updated']}, dead_ends={res['dead_ends_updated']}).\n"
            )
        return 0

    if action == "sync":
        res = folding.sync_dead_ends(
            root,
            project=args.project,
            task_id=args.task_id,
            run=args.run,
        )
        if args.json:
            _print_json(res)
        else:
            mode = "Applied" if args.run else "Dry-run"
            sys.stdout.write(f"{mode} dead-end anchor transitions: {len(res['transitions'])}\n")
        return 0
    return 1


_HELP_EPILOG = """Command groups:
  Onboarding & diagnostics:
    init            Initialize $LYDITE_HOME and register canonical git/cwd project root
    setup           Safely configure (or --uninstall) MCP & hooks for Claude Code / Codex
    doctor          Check SQLite trigram, store health, host wiring, and embedding status

  Daily workflow:
    status          Counts by state, queue length, captured sessions, and DB size
    review          Triage pending draft & stale entries (-i interactive or --confirm/--reject)
    maintain        Capture SessionEnd queue, scan drift/duplicates/failures, sync vectors

  Search & recall:
    search          Hybrid lexical/vector search with filters, temporal bounds, and --as-of
    show            Inspect full provenance, sources, links, anchors, and counters
    brief           Emit lock-free confirmed-only Tier 1 session briefing
    fold            Checkpoint work, resume a task, inspect failures, or close a task

  Capture & web chat import:
    import-chat     Import Lydite Capture (.zip) or ChatGPT/Claude (.json) into transcripts.db
    capture         Drain SessionEnd queue into redacted transcripts.db
    sessions        List captured fallback sessions with zero proposed entries

  Skills, views & archival:
    verify-skill    Run shell=False repo check and record an IFC-clean runner receipt
    compile-skill   Compile a multi-episode corroborated IFC-clean procedure as SKILL.md
    export-skill    Export a confirmed verified procedure as validated SKILL.md
    render-note     Render confirmed-only Markdown progress view for one project
    gc              Cold-archive aged non-active entries + guarded transcript pruning
    export          Lossless deterministic JSONL export of live tables & tombstones
    import          Validate and apply JSONL export (dry-run by default; --run commits)
    mcp             Run Lydite stdio MCP server
"""


def build_parser() -> argparse.ArgumentParser:
    root_parent = argparse.ArgumentParser(add_help=False)
    root_parent.add_argument(
        "--root",
        default=argparse.SUPPRESS,
        help="Override $LYDITE_HOME data root directory",
    )

    parser = argparse.ArgumentParser(
        prog="lyd",
        description="Lydite local-first personal memory kernel CLI",
        epilog=_HELP_EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--root", default=None, help="Override $LYDITE_HOME data root directory")
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser(
        "init",
        parents=[root_parent],
        help="Initialize entries.db and register canonical git/cwd project root",
    )
    p_init.add_argument("--id", default=None, help="Explicit project identifier")
    p_init.add_argument("--title", default=None, help="Human-readable project title")
    p_init.add_argument("--path", default=None, help="Repository/project directory (defaults to cwd)")
    p_init.add_argument(
        "--setup",
        choices=hooks.SETUP_TARGETS,
        default=None,
        help="Also install MCP & hook wiring for claude-code, codex, or all",
    )
    p_init.add_argument("--json", action="store_true", help="Emit JSON output")

    p_setup = sub.add_parser(
        "setup",
        parents=[root_parent],
        help="Preview or apply MCP & SessionStart/SessionEnd hook wiring for Claude Code and Codex",
    )
    p_setup.add_argument(
        "target",
        nargs="?",
        choices=hooks.SETUP_TARGETS,
        default="all",
        help="Host target (claude-code, codex, or all; default all)",
    )
    p_setup.add_argument("--run", action="store_true", help="Apply changes on disk (creates *.bak backups)")
    p_setup.add_argument("--uninstall", action="store_true", help="Remove Lydite MCP & hook entries")
    p_setup.add_argument("--python", default=None, help="Override Python interpreter path")
    p_setup.add_argument("--claude-settings", default=None, help="Override ~/.claude/settings.json path")
    p_setup.add_argument("--claude-mcp", default=None, help="Override ~/.claude.json path")
    p_setup.add_argument("--codex-config", default=None, help="Override ~/.codex/config.toml path")
    p_setup.add_argument("--json", action="store_true", help="Emit JSON output")

    p_doc = sub.add_parser(
        "doctor",
        parents=[root_parent],
        help="Check SQLite FTS5 trigram, store health, host wiring, and embedding endpoint",
    )
    p_doc.add_argument("--ping", action="store_true", help="Send a live probe to configured embedding endpoint")
    p_doc.add_argument("--json", action="store_true", help="Emit JSON output")

    p_status = sub.add_parser(
        "status",
        parents=[root_parent],
        help="Show read-only entry counts, queue length, and DB size",
    )
    p_status.add_argument("--json", action="store_true", help="Emit JSON output")

    p_show = sub.add_parser(
        "show",
        parents=[root_parent],
        help="Inspect full provenance, links, anchors, and counters for one entry",
    )
    p_show.add_argument("id", help="Entry ID (e.g. e_0123456789ab)")
    p_show.add_argument("--with-evidence", action="store_true", help="Include bounded episodic evidence snippets")
    p_show.add_argument("--json", action="store_true", help="Emit JSON output")

    p_search = sub.add_parser(
        "search",
        parents=[root_parent],
        help="Search entries with FTS5/LIKE, state/kind/origin filters, and --as-of time travel",
    )
    p_search.add_argument("query", nargs="?", default="", help="Search query text (optional)")
    p_search.add_argument("--project", default=None, help="Filter by project ID")
    p_search.add_argument("--kind", action="append", choices=ES.KINDS, default=None, help="Filter by kind")
    p_search.add_argument("--state", action="append", choices=ES.STATES, default=None, help="Filter by state")
    p_search.add_argument("--origin", action="append", choices=ES.ORIGINS, default=None, help="Filter by origin")
    p_search.add_argument("--as-of", dest="as_of", default=None, help="UTC ISO 8601 timestamp for bi-temporal view")
    p_search.add_argument("--after", default=None, help="Filter entries with event_time >= date (YYYY, YYYY-MM, YYYY-MM-DD, or ISO)")
    p_search.add_argument("--before", default=None, help="Filter entries with event_time <= date (YYYY, YYYY-MM, YYYY-MM-DD, or ISO)")
    p_search.add_argument(
        "--sort",
        choices=("relevance", "event_time_asc", "event_time_desc"),
        default="relevance",
        help="Result ordering (default relevance)",
    )
    p_search.add_argument("--limit", type=int, default=12, help="Maximum results (default 12)")
    p_search.add_argument("--adaptive-limit", action="store_true", help="Automatically widen result cap on cross-session aggregation queries")
    p_search.add_argument("--expand-hops", type=int, choices=(0, 1), default=1, help="Expand 1-hop confirmed links and selective tags (default 1)")
    p_search.add_argument("--with-evidence", action="store_true", help="Always attach bounded episodic evidence snippets")
    p_search.add_argument("--excerpt-only", action="store_true", help="Attach stored source excerpts only (no raw transcript lookup)")
    p_search.add_argument("--auto-evidence", action="store_true", help="Attach bounded episodic evidence dynamically by query intent")
    p_search.add_argument("--auto-transcripts", action="store_true", help="Include trust-isolated transcript fallback when structured retrieval confidence is low")
    p_search.add_argument("--no-vector", action="store_true", help="Disable optional vector hybrid reranking")
    p_search.add_argument("--json", action="store_true", help="Emit JSON output")

    p_export = sub.add_parser(
        "export",
        parents=[root_parent],
        help="Losslessly export all entries, provenance tables, and tombstones to deterministic JSONL",
    )
    p_export.add_argument("--out", default=None, help="Write JSONL atomically to file instead of stdout")
    p_export.add_argument("--json", action="store_true", help="Emit JSON summary metadata")

    p_import = sub.add_parser(
        "import",
        parents=[root_parent],
        help="Validate and import a JSONL store export (dry-run by default; pass --run to commit)",
    )
    p_import.add_argument("file", help="Path to JSONL export file")
    p_import.add_argument("--run", action="store_true", help="Apply import changes under writer lock")
    p_import.add_argument("--json", action="store_true", help="Emit JSON summary")

    p_rev = sub.add_parser(
        "review",
        parents=[root_parent],
        help="List and triage pending draft and drifted stale entries",
    )
    p_rev.add_argument("-i", "--interactive", action="store_true", help="Interactive single-keypress terminal triage")
    p_rev.add_argument("--project", default=None, help="Scope queue or --confirm-all by project ID")
    p_rev.add_argument("--kind", choices=ES.KINDS, default=None, help="Scope queue or --confirm-all by kind")
    p_rev.add_argument("--verbose", action="store_true", help="Show provenance, anchors, links, and payload")
    p_rev.add_argument("--snapshot", default=None, help="Queue snapshot hash required for #N handles")
    p_rev.add_argument("--confirm", action="append", default=None, help="Confirm draft ID(s) or #N handle(s)")
    p_rev.add_argument("--for-task", help="Also approve explicit --confirm targets for this open task in --project")
    p_rev.add_argument("--compact", action="store_true", help="Verify long history for explicit task approval")
    p_rev.add_argument("--reject", action="append", default=None, help="Reject entry ID(s) or #N handle(s)")
    p_rev.add_argument("--revalidate", action="append", default=None, help="Re-hash and restore stale ID(s)")
    p_rev.add_argument("--edit", default=None, help="Edit an entry in $VISUAL/$EDITOR and supersede + confirm")
    p_rev.add_argument("--confirm-all", action="store_true", help="Confirm all drafts matching --project & --kind")
    p_rev.add_argument(
        "--auto-verify",
        action="store_true",
        help="Verify exact tool_verified config_key facts (path#key = number, boolean or null)",
    )
    p_rev.add_argument("--run", action="store_true", help="Apply promotions for --auto-verify (dry-run by default)")
    p_rev.add_argument(
        "--check-cmd",
        default=None,
        help="Optional explicit repo verification command (shell=False) required to pass before --auto-verify promotes",
    )
    p_rev.add_argument("--json", action="store_true", help="Emit JSON output")

    p_brief = sub.add_parser(
        "brief",
        parents=[root_parent],
        help="Emit lock-free confirmed-only Tier 1 session briefing",
    )
    p_brief.add_argument("--project", default=None, help="Explicit project identifier")
    p_brief.add_argument("--cwd", default=None, help="Directory used to resolve project")
    p_brief.add_argument("--json", action="store_true", help="Emit JSON output")

    p_hooks = sub.add_parser(
        "install-hooks",
        parents=[root_parent],
        help="Print escaped SessionStart/SessionEnd hook config for Claude Code or Codex",
    )
    p_hooks.add_argument("target", choices=hooks.VALID_TARGETS, help="Target agent CLI")
    p_hooks.add_argument("--format", choices=hooks.VALID_FORMATS, default=None, help="Output format")
    p_hooks.add_argument("--python", default=None, help="Override Python interpreter path")
    p_hooks.add_argument("--json", action="store_true", help="Emit JSON wrapper metadata")

    p_mcp = sub.add_parser(
        "mcp",
        parents=[root_parent],
        help="Run Lydite stdio MCP server",
    )
    p_mcp.add_argument("--agent", default=None, help="Override default client agent name")

    p_exp_skill = sub.add_parser(
        "export-skill",
        parents=[root_parent],
        help="Export a verified confirmed procedure as a validated SKILL.md",
    )
    p_exp_skill.add_argument("id", help="Procedure entry ID (e.g. e_0123456789ab)")
    p_exp_skill.add_argument("--out", required=True, help="Destination skill directory")
    p_exp_skill.add_argument("--name", default=None, help="Override lowercase skill slug name")
    p_exp_skill.add_argument("--force", action="store_true", help="Overwrite existing SKILL.md")
    p_exp_skill.add_argument("--json", action="store_true", help="Emit JSON output")

    p_ver_skill = sub.add_parser(
        "verify-skill",
        parents=[root_parent],
        help="Run a shell=False verification command in the project repo and record an attested skill_receipt",
    )
    p_ver_skill.add_argument("id", help="Confirmed procedure entry ID (e.g. e_0123456789ab)")
    p_ver_skill.add_argument("--task-id", required=True, help="Independent task identifier")
    p_ver_skill.add_argument("--episode-root", required=True, help="Same-project captured session ID or task fold episode ID")
    p_ver_skill.add_argument(
        "--check-cmd",
        default=None,
        help="Must match the complete normalized command in procedure payload.verification (used by default)",
    )
    p_ver_skill.add_argument("--timeout", type=int, default=60, help="Command timeout in seconds (1..600, default 60)")
    p_ver_skill.add_argument("--json", action="store_true", help="Emit JSON output")

    p_cmp_skill = sub.add_parser(
        "compile-skill",
        parents=[root_parent],
        help="Compile a multi-episode corroborated IFC-clean procedure into a capability-enveloped SKILL.md",
    )
    p_cmp_skill.add_argument("id", help="Confirmed procedure entry ID (e.g. e_0123456789ab)")
    p_cmp_skill.add_argument("--out", required=True, help="Destination skill directory")
    p_cmp_skill.add_argument(
        "--min-episodes",
        type=int,
        default=compilation.DEFAULT_MIN_CORROBORATED_EPISODES,
        help="Minimum disjoint (task_id, episode_root) corroborated receipts required (default 2)",
    )
    p_cmp_skill.add_argument(
        "--slot",
        action="append",
        default=None,
        help="Optional template slot parameterization NAME=LITERAL (repeatable)",
    )
    p_cmp_skill.add_argument("--name", default=None, help="Override lowercase skill slug name")
    p_cmp_skill.add_argument("--force", action="store_true", help="Overwrite existing SKILL.md")
    p_cmp_skill.add_argument("--json", action="store_true", help="Emit JSON output")

    p_maint = sub.add_parser(
        "maintain",
        parents=[root_parent],
        help="Capture queue, run tri-axis invalidation scan, detect duplicates/failures, and preview gc",
    )
    p_maint.add_argument("--no-capture", action="store_true", help="Skip draining SessionEnd queue")
    p_maint.add_argument("--project", default=None, help="Scope scan and duplicate checks to project ID")
    p_maint.add_argument("--age-days", type=int, default=90, help="GC age threshold in days (default 90)")
    p_maint.add_argument("--prune-transcripts", action="store_true", help="Include raw transcript pruning preview")
    p_maint.add_argument("--transcript-days", type=int, default=30, help="Transcript age threshold in days (default 30)")
    p_maint.add_argument("--embed", action="store_true", help="Force building/updating embeddings for confirmed entries")
    p_maint.add_argument("--no-embed", action="store_true", help="Skip embedding sync even when embedding config is active")
    p_maint.add_argument("--json", action="store_true", help="Emit JSON output")

    p_cfg = sub.add_parser(
        "config",
        parents=[root_parent],
        help="Show or update persisted store configuration (e.g. embedding provider)",
    )
    cfg_sub = p_cfg.add_subparsers(dest="config_section", required=True)
    p_cfg_emb = cfg_sub.add_parser(
        "embed",
        parents=[root_parent],
        help="Show, save, or clear persisted embedding configuration in config.json",
    )
    p_cfg_emb.add_argument("--url", default=None, help="Embedding endpoint URL (e.g. http://127.0.0.1:11434/api/embed)")
    p_cfg_emb.add_argument("--model", default=None, help="Embedding model name (e.g. bge-m3)")
    p_cfg_emb.add_argument("--api-key-env", default=None, help="Environment variable name holding the API key (optional)")
    p_cfg_emb.add_argument("--timeout", type=float, default=None, help="Request timeout in seconds (default 10.0)")
    p_cfg_emb.add_argument("--no-auto-sync", action="store_true", help="Disable automatic embedding sync on maintain/review")
    p_cfg_emb.add_argument("--clear", action="store_true", help="Remove persisted embedding configuration from config.json")
    p_cfg_emb.add_argument("--json", action="store_true", help="Emit JSON output")

    p_gc = sub.add_parser(
        "gc",
        parents=[root_parent],
        help="Cold-archive aged non-active entries and optionally prune safe raw transcripts (dry-run default)",
    )
    p_gc.add_argument("--run", action="store_true", help="Write archives, tombstones, and prune DB")
    p_gc.add_argument("--age-days", type=int, default=90, help="Archive non-active entries older than N days")
    p_gc.add_argument("--prune-transcripts", action="store_true", help="Also prune unreferenced old transcripts")
    p_gc.add_argument("--transcript-days", type=int, default=30, help="Transcript age threshold in days")
    p_gc.add_argument("--json", action="store_true", help="Emit JSON output")

    p_cap = sub.add_parser(
        "capture",
        parents=[root_parent],
        help="Deterministically drain SessionEnd queue into redacted transcripts.db",
    )
    p_cap.add_argument("--dry-run", action="store_true", help="Preview queued events without modifying store")
    p_cap.add_argument("--json", action="store_true", help="Emit JSON output")

    p_ichat = sub.add_parser(
        "import-chat",
        parents=[root_parent],
        help="Import a Lydite Capture (.zip) or ChatGPT/Claude (.json/.jsonl) archive into transcripts.db",
    )
    p_ichat.add_argument("file", help="Path to .zip, .json, or .jsonl conversation archive")
    p_ichat.add_argument("--project", default=None, help="Associate imported sessions with a project ID")
    p_ichat.add_argument("--provider", default=None, help="Explicit provider label (e.g. chatgpt, claude-web)")
    p_ichat.add_argument("--json", action="store_true", help="Emit JSON output")

    p_sess = sub.add_parser(
        "sessions",
        parents=[root_parent],
        help="List captured fallback sessions with zero proposed entries",
    )
    p_sess.add_argument("--project", default=None, help="Filter sessions by project ID")
    p_sess.add_argument("--json", action="store_true", help="Emit JSON output")

    p_rnote = sub.add_parser(
        "render-note",
        parents=[root_parent],
        help="Render lock-free confirmed-only Markdown progress view for one project",
    )
    p_rnote.add_argument("project", help="Project identifier")
    p_rnote.add_argument("--out", default=None, help="Write Markdown atomically to file instead of stdout")
    p_rnote.add_argument("--json", action="store_true", help="Emit JSON output")

    p_fold = sub.add_parser(
        "fold",
        parents=[root_parent],
        help="Cognitive context folding: persist checkpoints/dead-ends, emit ContinuationFrame, or resolve tasks",
    )
    fold_sub = p_fold.add_subparsers(dest="fold_action", required=True)

    p_fold_plan = fold_sub.add_parser(
        "plan", parents=[root_parent], help="Select observations within a slot budget without writing to memory",
    )
    p_fold_plan.add_argument("file", help="Path to plan JSON file or '-' for stdin")

    p_fold_resume = fold_sub.add_parser(
        "resume",
        parents=[root_parent],
        help="Read drafts or locally approved records for one active task",
        description=(
            "Use --view approved for current task decisions. The default draft view is for inspection. "
            "Do not fill gaps with project search results or old summaries."
        ),
    )
    p_fold_resume.add_argument("--project", required=True, help="Registered project identifier")
    p_fold_resume.add_argument("--task-id", help="Task identifier (omit only for a single active task)")
    p_fold_resume.add_argument("--view", choices=fold_plan.RESUME_VIEWS, default="draft",
                               help="Select draft observations or task-approved records (default: draft)")
    p_fold_resume.add_argument("--topic", help="Recover only fact:NAME or state:NAME (--view approved)")
    p_fold_resume.add_argument("--compact", action="store_true",
                               help="Verify long history without retaining old bodies (--view approved)")
    p_fold_resume.add_argument(
        "--capacity", type=int, default=fold_plan.DEFAULT_RESUME_CAPACITY,
        help="Maximum records, 0..20 (default %(default)s)",
    )
    p_fold_resume.add_argument(
        "--max-tokens", type=int, default=fold_plan.DEFAULT_RESUME_TOKENS,
        help="Estimated token budget for the text, 64..4000 (default %(default)s)",
    )
    p_fold_resume.add_argument("--json", action="store_true", help="Emit JSON output")

    p_fold_cp = fold_sub.add_parser(
        "checkpoint",
        parents=[root_parent],
        help="Checkpoint a JSON episode ('-' for stdin) with retry recovery across transcripts.db and entries.db",
    )
    p_fold_cp.add_argument("file", help="Path to fold payload JSON file or '-' for stdin")
    p_fold_cp.add_argument("--agent", default="cli", help="Source agent identifier")
    p_fold_cp.add_argument("--session", default="", help="Source session identifier")
    p_fold_cp.add_argument(
        "--max-tokens",
        type=int,
        default=folding.DEFAULT_MAX_CONTINUATION_TOKENS,
        help="Maximum ContinuationFrame token budget (default 1200)",
    )
    p_fold_cp.add_argument("--json", action="store_true", help="Emit JSON output")

    p_fold_fr = fold_sub.add_parser(
        "frame",
        parents=[root_parent],
        help="Emit lock-free (?mode=ro) token-bounded ContinuationFrame for a project/task",
    )
    p_fold_fr.add_argument("--project", default=None, help="Project identifier")
    p_fold_fr.add_argument("--cwd", default=None, help="Directory used to resolve project")
    p_fold_fr.add_argument("--task-id", default=None, help="Optional task identifier")
    p_fold_fr.add_argument(
        "--max-tokens",
        type=int,
        default=folding.DEFAULT_MAX_CONTINUATION_TOKENS,
        help="Maximum ContinuationFrame token budget (default 1200)",
    )
    p_fold_fr.add_argument("--json", action="store_true", help="Emit JSON output")

    p_fold_res = fold_sub.add_parser(
        "resolve",
        parents=[root_parent],
        help="Mark all checkpoints and dead-ends of a finished task RESOLVED or ARCHIVED",
    )
    p_fold_res.add_argument("--project", required=True, help="Project identifier")
    p_fold_res.add_argument("--task-id", required=True, help="Task identifier")
    p_fold_res.add_argument(
        "--status",
        choices=("RESOLVED", "ARCHIVED"),
        default="RESOLVED",
        help="Target terminal task status (default RESOLVED)",
    )
    p_fold_res.add_argument("--json", action="store_true", help="Emit JSON output")

    p_fold_sync = fold_sub.add_parser(
        "sync",
        parents=[root_parent],
        help="Preview or persist (--run) anchor-driven ACTIVE <-> RETEST_NEEDED dead-end transitions",
    )
    p_fold_sync.add_argument("--project", default=None, help="Optional project filter")
    p_fold_sync.add_argument("--task-id", default=None, help="Optional task filter")
    p_fold_sync.add_argument("--run", action="store_true", help="Persist transitions under writer lock")
    p_fold_sync.add_argument("--json", action="store_true", help="Emit JSON output")

    return parser


def main(argv: list[str] | None = None) -> int:
    _configure_utf8()
    parser = build_parser()
    args = parser.parse_args(argv)
    root_arg = getattr(args, "root", None)
    root = _resolve_root(root_arg)
    try:
        if args.command == "init":
            return _cmd_init(args, root, root_arg)
        if args.command == "setup":
            return _cmd_setup(args, root_arg)
        if args.command == "doctor":
            return _cmd_doctor(args, root)
        if args.command == "status":
            return _cmd_status(args, root)
        if args.command == "show":
            return _cmd_show(args, root)
        if args.command == "search":
            return _cmd_search(args, root)
        if args.command == "export":
            return _cmd_export(args, root)
        if args.command == "import":
            return _cmd_import(args, root)
        if args.command == "review":
            return _cmd_review(args, root)
        if args.command == "brief":
            return _cmd_brief(args, root)
        if args.command == "install-hooks":
            return _cmd_install_hooks(args, root_arg)
        if args.command == "mcp":
            return mcp_server.serve(root=root, default_agent=args.agent)
        if args.command == "export-skill":
            return _cmd_export_skill(args, root)
        if args.command == "verify-skill":
            return _cmd_verify_skill(args, root)
        if args.command == "compile-skill":
            return _cmd_compile_skill(args, root)
        if args.command == "maintain":
            return _cmd_maintain(args, root)
        if args.command == "gc":
            return _cmd_gc(args, root)
        if args.command == "capture":
            return _cmd_capture(args, root)
        if args.command == "import-chat":
            return _cmd_import_chat(args, root)
        if args.command == "sessions":
            return _cmd_sessions(args, root)
        if args.command == "render-note":
            return _cmd_render_note(args, root)
        if args.command == "fold":
            return _cmd_fold(args, root)
        if args.command == "config":
            return _cmd_config(args, root)
    except review.ReviewSafetyError as exc:
        sys.stderr.write(f"error: {exc}\n")
        return 2
    except (ES.EntryValidationError, store.StoreError, sqlite3.Error, OSError, ValueError) as exc:
        sys.stderr.write(f"error: {exc}\n")
        return 1
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
