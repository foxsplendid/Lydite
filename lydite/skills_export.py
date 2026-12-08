# -*- coding: utf-8 -*-
"""Memory-to-Skills bridge: export verified confirmed procedures as validated `SKILL.md` (P3.3)."""

from __future__ import annotations

import json
import os
import re
import tempfile
import unicodedata
from pathlib import Path
from typing import Sequence

from lydite import entry_schema as ES
from lydite import invalidation, redact, store

_SKILL_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}\Z")
_SLOT_TOKEN_RE = re.compile(r"^[a-z][a-z0-9_]{0,31}\Z")
_RECEIPT_TOKEN_RE = re.compile(r"^rcpt_[0-9a-f]{16}\Z")
_FENCE_OPEN_RE = re.compile(r"^[ ]{0,3}(`{3,}|~{3,})(.*)$")
_COMPILED_ENVELOPE_KEYS = frozenset({
    "compiled_mode",
    "ifc_taint",
    "corroborated_episodes",
    "receipt_ids",
    "capability_allowed_paths",
    "capability_allowed_verify_cmds",
    "template_slots",
})
_REQUIRED_SECTIONS = ("When to use", "Steps", "Pitfalls", "Verification", "Lydite")
_RAW_HOST_PATH_PATTERNS = (
    re.compile(r"(?i)[A-Za-z]:[\\/]Users[\\/](?!<user>(?:[^A-Za-z0-9_-]|$))[^\\/\s\"']+"),
    re.compile(r"(?i)(?<![A-Za-z0-9_])/Users/(?!<user>(?:[^A-Za-z0-9_-]|$))[^/\s\"']+"),
    re.compile(r"(?i)(?<![A-Za-z0-9_])/home/(?!<user>(?:[^A-Za-z0-9_-]|$))[^/\s\"']+"),
)
_SECRET_RULES = tuple(rule for rule in redact._RULES if rule[0] not in ("posixhome", "winuser"))


class SkillExportError(ValueError):
    """Raised when an entry is ineligible for skill export or fails SKILL.md validation."""


def derive_skill_name(text: str) -> str:
    slug = re.sub(r"[^a-z0-9-]+", "-", unicodedata.normalize("NFKC", text or "").casefold()).strip("-")
    slug = re.sub(r"-{2,}", "-", slug)
    if not slug or not slug[0].isalnum():
        slug = ("lyd-" + slug).strip("-") or "lyd-skill"
    return slug[:64].rstrip("-") or "lyd-skill"


def _has_secret_material(text: str) -> bool:
    for _name, rx, _repl in _SECRET_RULES:
        if rx.search(text):
            return True
    return False


def _strip_controls(text: str, *, allow_newlines: bool) -> str:
    raw = (text or "").replace("\x00", "")
    if allow_newlines:
        out: list[str] = []
        for ch in raw:
            if ch in ("\u2028", "\u2029"):
                out.append("\n")
            elif ch in ("\n", "\r", "\t") or unicodedata.category(ch) not in ("Cf", "Cc"):
                out.append(ch)
        cleaned = "".join(out)
    else:
        out = []
        for ch in raw:
            if ch in ("\n", "\r", "\t", "\u2028", "\u2029"):
                out.append(" ")
            elif unicodedata.category(ch) not in ("Cf", "Cc"):
                out.append(ch)
        cleaned = " ".join("".join(out).split())
    return redact.redact(cleaned).strip()


def _parse_frontmatter(content: str) -> tuple[dict[str, str], str]:
    normalized = content.replace("\r\n", "\n")
    if not normalized.startswith("---\n"):
        raise SkillExportError("SKILL.md must begin with YAML frontmatter ('---')")
    end_idx = normalized.find("\n---\n", 4)
    if end_idx < 0:
        raise SkillExportError("SKILL.md frontmatter is missing closing '---'")
    fm_block = normalized[4:end_idx]
    body = normalized[end_idx + 5 :]
    meta: dict[str, str] = {}
    for line in fm_block.split("\n"):
        if not line.strip():
            continue
        if ":" not in line:
            raise SkillExportError(f"invalid frontmatter line: {line!r}")
        k, v = line.split(":", 1)
        key = k.strip()
        raw_val = v.strip()
        if raw_val.startswith('"'):
            if not raw_val.endswith('"') or len(raw_val) < 2:
                raise SkillExportError(f"unclosed quoted frontmatter value for {key!r}")
            try:
                raw_val = json.loads(raw_val)
            except json.JSONDecodeError as exc:
                raise SkillExportError(f"malformed quoted frontmatter value for {key!r}") from exc
        if not isinstance(raw_val, str):
            raise SkillExportError(f"frontmatter field {key!r} must be a string")
        meta[key] = raw_val
    return meta, body


def _escape_markdown_block_openers(text: str) -> str:
    escaped_lines: list[str] = []
    for ln in text.replace("\r\n", "\n").split("\n"):
        escaped_lines.append(re.sub(r"^(\s*)(#{1,6}\s|`{3,}|~{3,})", r"\1\\\2", ln))
    return "\n".join(escaped_lines)


def _unwrap_single_backtick(raw: str) -> str | None:
    s = raw.strip()
    if len(s) >= 2 and s.startswith("`") and s.endswith("`") and "`" not in s[1:-1]:
        return s[1:-1]
    return None


def _scan_fences_and_sections(body: str) -> tuple[bool, list[tuple[str, str]]]:
    """Scan CommonMark code fences so fenced blocks cannot spoof '##' sections or stay unclosed."""
    lines = body.replace("\r\n", "\n").split("\n")
    open_fence: tuple[str, int] | None = None
    sections: list[tuple[str, list[str]]] = []
    current_title: str | None = None
    current_buf: list[str] = []

    for ln in lines:
        if open_fence is None:
            fm = _FENCE_OPEN_RE.match(ln)
            if fm is not None:
                fchars, rest = fm.group(1), fm.group(2)
                if fchars[0] == "~" or "`" not in rest:
                    open_fence = (fchars[0], len(fchars))
                    if current_title is not None:
                        current_buf.append(ln)
                    continue
            hm = re.match(r"^##\s+(.+?)\s*$", ln)
            if hm is not None:
                if current_title is not None:
                    sections.append((current_title, current_buf))
                current_title = hm.group(1).strip()
                current_buf = []
                continue
            if current_title is not None:
                current_buf.append(ln)
        else:
            fchar, flen = open_fence
            if re.match(rf"^[ ]{{0,3}}{re.escape(fchar)}{{{flen},}}\s*$", ln):
                open_fence = None
            if current_title is not None:
                current_buf.append(ln)

    if current_title is not None:
        sections.append((current_title, current_buf))
    return (
        open_fence is not None,
        [(title, "\n".join(buf).strip()) for title, buf in sections],
    )


def _validate_compiled_envelope(
    lydite_body: str,
    *,
    non_lydite_text: str,
    require_compiled_envelope: bool,
) -> list[str]:
    from pathlib import PurePosixPath

    errs: list[str] = []
    kv: dict[str, str] = {}
    for raw_ln in lydite_body.splitlines():
        ln = raw_ln.strip()
        if not ln:
            continue
        m = re.match(r"^-\s+([a-z0-9_]+):\s*(.+?)\s*$", ln)
        if m is None:
            errs.append(f"malformed bullet line in '## Lydite': {ln!r}")
            continue
        k, v = m.group(1), m.group(2)
        if k in kv:
            errs.append(f"duplicate key {k!r} in '## Lydite'")
        kv[k] = v

    present_env_keys = set(kv.keys()) & _COMPILED_ENVELOPE_KEYS
    if not present_env_keys and not require_compiled_envelope:
        return errs

    missing_env = sorted(_COMPILED_ENVELOPE_KEYS - set(kv.keys()))
    if missing_env:
        errs.append(f"incomplete compiled skill capability envelope; missing keys: {missing_env}")
        return errs

    mode_val = _unwrap_single_backtick(kv["compiled_mode"])
    if mode_val != "slow_corroborated_v1":
        errs.append(f"compiled_mode must be `slow_corroborated_v1` (got {kv['compiled_mode']!r})")

    ifc_val = _unwrap_single_backtick(kv["ifc_taint"])
    if ifc_val != "CLEAN":
        errs.append(f"ifc_taint in compiled skill must be `CLEAN` (got {kv['ifc_taint']!r})")

    cm = re.match(r"^`(\d+)`\s*\(min_required=`(\d+)`\)\Z", kv["corroborated_episodes"])
    corrob_n = 0
    if cm is None:
        errs.append("corroborated_episodes must match `<N> (min_required=<K>)`")
    else:
        corrob_n = int(cm.group(1))
        min_req = int(cm.group(2))
        if min_req < 1 or corrob_n < min_req:
            errs.append(f"corroborated_episodes ({corrob_n}) is below min_required ({min_req})")

    rids_raw = _unwrap_single_backtick(kv["receipt_ids"])
    if rids_raw is None:
        errs.append("receipt_ids must be backtick-wrapped")
    else:
        rids = [tok.strip() for tok in rids_raw.split(",") if tok.strip()]
        if not rids or any(not _RECEIPT_TOKEN_RE.match(r) for r in rids) or len(rids) != len(set(rids)):
            errs.append("receipt_ids must contain unique valid rcpt_<16hex> identifiers")
        elif corrob_n and len(rids) != corrob_n:
            errs.append(f"receipt_ids count ({len(rids)}) disagrees with corroborated_episodes ({corrob_n})")

    paths_raw = _unwrap_single_backtick(kv["capability_allowed_paths"])
    if paths_raw is None:
        errs.append("capability_allowed_paths must be backtick-wrapped JSON")
    else:
        try:
            paths_obj = json.loads(paths_raw)
        except json.JSONDecodeError:
            errs.append("capability_allowed_paths contains invalid JSON")
            paths_obj = None
        if paths_obj is not None:
            if (
                not isinstance(paths_obj, list)
                or not paths_obj
                or any(not isinstance(p, str) or not p.strip() for p in paths_obj)
                or paths_obj != sorted(set(paths_obj))
            ):
                errs.append("capability_allowed_paths must be a non-empty sorted list of unique relative paths")
            else:
                for p in paths_obj:
                    pp = PurePosixPath(p.replace("\\", "/"))
                    if p.startswith("/") or ".." in pp.parts:
                        errs.append(f"capability_allowed_paths entry {p!r} must be a clean relative path")

    cmds_raw = _unwrap_single_backtick(kv["capability_allowed_verify_cmds"])
    if cmds_raw is None:
        errs.append("capability_allowed_verify_cmds must be backtick-wrapped JSON")
    else:
        try:
            cmds_obj = json.loads(cmds_raw)
        except json.JSONDecodeError:
            errs.append("capability_allowed_verify_cmds contains invalid JSON")
            cmds_obj = None
        if cmds_obj is not None:
            if not isinstance(cmds_obj, list) or not cmds_obj:
                errs.append("capability_allowed_verify_cmds must be a non-empty list of argv lists")
            else:
                from lydite import compilation as COMP

                for cmd_argv in cmds_obj:
                    try:
                        COMP.validate_portable_verify_argv(cmd_argv)
                    except Exception as exc:
                        errs.append(f"invalid capability_allowed_verify_cmds entry: {exc}")

    slots_raw = _unwrap_single_backtick(kv["template_slots"])
    if slots_raw is None:
        errs.append("template_slots must be backtick-wrapped JSON")
    else:
        try:
            slots_obj = json.loads(slots_raw)
        except json.JSONDecodeError:
            errs.append("template_slots contains invalid JSON")
            slots_obj = None
        if slots_obj is not None:
            if (
                not isinstance(slots_obj, list)
                or any(not isinstance(s, str) or not _SLOT_TOKEN_RE.match(s) for s in slots_obj)
                or slots_obj != sorted(set(slots_obj))
            ):
                errs.append("template_slots must be a sorted list of unique valid slot identifiers")
            else:
                for sname in slots_obj:
                    if ("{" + sname + "}") not in non_lydite_text:
                        errs.append(f"declared template_slot {sname!r} has no placeholder '{{{sname}}}' in skill body")

    return errs


def validate_skill_markdown(
    content: str,
    *,
    forbidden_paths: Sequence[str] = (),
    require_compiled_envelope: bool = False,
) -> list[str]:
    """Built-in Python validator for exported `SKILL.md` files (zero external script deps)."""
    errors: list[str] = []
    if not isinstance(content, str) or not content.strip():
        return ["SKILL.md content is empty"]
    if "\x00" in content or "\u2028" in content or "\u2029" in content or any(
        ch not in ("\n", "\r", "\t") and unicodedata.category(ch) in ("Cf", "Cc")
        for ch in content
    ):
        errors.append("SKILL.md contains disallowed control characters or line separators")

    if _has_secret_material(content):
        errors.append("SKILL.md contains unredacted secret or PII patterns")

    for rx in _RAW_HOST_PATH_PATTERNS:
        if rx.search(content):
            errors.append(f"SKILL.md leaks host home path matching {rx.pattern}")
            break

    content_cf = content.replace("\\", "/").casefold()
    for fpath in forbidden_paths:
        norm = str(fpath or "").strip().replace("\\", "/").rstrip("/").casefold()
        if norm and norm in content_cf:
            errors.append(f"SKILL.md leaks local repository root path {norm!r}")

    try:
        meta, body = _parse_frontmatter(content)
    except SkillExportError as exc:
        return [*errors, str(exc)]

    name = meta.get("name", "")
    desc = meta.get("description", "")
    if not _SKILL_NAME_RE.match(name):
        errors.append(f"frontmatter name must match ^[a-z0-9][a-z0-9-]{{0,63}}$ (got {name!r})")
    if not desc.strip() or len(desc) > 1024 or any(c in desc for c in ("\n", "\r", "\u2028", "\u2029")):
        errors.append("frontmatter description must be a non-empty single-line string <= 1024 chars")

    has_unclosed_fence, parsed_sections = _scan_fences_and_sections(body)
    if has_unclosed_fence:
        errors.append("SKILL.md contains an unclosed Markdown code fence")

    section_bodies: dict[str, str] = {}
    found_titles = [title for title, _ in parsed_sections]
    if len(found_titles) != len(set(found_titles)):
        errors.append("duplicate '##' section headings are forbidden")
    for req in _REQUIRED_SECTIONS:
        if req not in found_titles:
            errors.append(f"missing required section '## {req}'")
    unexpected = set(found_titles) - set(_REQUIRED_SECTIONS)
    if unexpected:
        errors.append(f"unexpected '##' section headings: {sorted(unexpected)}")
    for sec_name, sec_text in parsed_sections:
        if sec_name not in section_bodies:
            section_bodies[sec_name] = sec_text

    if not section_bodies.get("When to use", "").strip():
        errors.append("section '## When to use' must be non-empty")

    steps_body = section_bodies.get("Steps", "")
    step_lines = [ln.strip() for ln in steps_body.splitlines() if ln.strip()]
    if not step_lines or not re.match(r"^1\.\s+\S", step_lines[0]):
        errors.append("section '## Steps' must contain numbered steps starting at '1.'")
    elif any(not re.match(r"^\d+\.\s+\S", ln) for ln in step_lines):
        errors.append("every step in '## Steps' must contain non-empty text")

    verif_body = section_bodies.get("Verification", "").lstrip("- ").strip()
    if len("".join(verif_body.split())) < 5 or ES.canonicalize_text(verif_body) in ES.PLACEHOLDER_VERIFICATIONS:
        errors.append("section '## Verification' must state a concrete verification check (>=5 chars)")

    lydite_sec = section_bodies.get("Lydite", "").strip()
    if not lydite_sec:
        errors.append("section '## Lydite' must be non-empty")
    else:
        lydite_marker = "\n## Lydite\n"
        non_lydite_body = body.split(lydite_marker, 1)[0] if lydite_marker in body else body
        errors.extend(
            _validate_compiled_envelope(
                lydite_sec,
                non_lydite_text=f"{desc}\n{non_lydite_body}",
                require_compiled_envelope=require_compiled_envelope,
            )
        )

    return errors


def render_skill_markdown(entry: dict, *, skill_name: str) -> str:
    if not _SKILL_NAME_RE.match(skill_name):
        raise SkillExportError(f"invalid skill name {skill_name!r} (expected lowercase [a-z0-9-])")
    payload = entry.get("payload") or {}
    trigger_raw = _strip_controls(str(payload.get("trigger") or ""), allow_newlines=True)
    # Prevent embedded markdown headings or code fences inside prose from splitting/swallowing sections.
    trigger = _escape_markdown_block_openers(trigger_raw)
    steps = [_strip_controls(str(s), allow_newlines=False) for s in (payload.get("steps") or ())]
    pitfalls = [_strip_controls(str(p), allow_newlines=False) for p in (payload.get("pitfalls") or ())]
    verification = _strip_controls(str(payload.get("verification") or ""), allow_newlines=False)
    title = _strip_controls(str(entry.get("text") or ""), allow_newlines=False)
    why_raw = _strip_controls(str(entry.get("why") or ""), allow_newlines=False)
    why = _escape_markdown_block_openers(why_raw)

    desc_base = f"{' '.join(title.split())}. Use when: {' '.join(trigger_raw.split())}"
    if len(desc_base) > 512:
        desc_base = desc_base[:509].rstrip() + "..."
    desc_json = json.dumps(desc_base, ensure_ascii=False)

    lines = [
        "---",
        f"name: {skill_name}",
        f"description: {desc_json}",
        "---",
        "",
        f"# {title}",
        "",
    ]
    if why:
        lines.extend([why, ""])
    lines.extend(["## When to use", "", trigger, "", "## Steps", ""])
    for idx, step in enumerate(steps, start=1):
        lines.append(f"{idx}. {step}")
    lines.extend(["", "## Pitfalls", ""])
    if pitfalls:
        for pit in pitfalls:
            lines.append(f"- {pit}")
    else:
        lines.append("- None recorded.")
    lines.extend(["", "## Verification", "", f"- {verification}", "", "## Lydite", ""])
    lines.extend(
        [
            f"- entry_id: `{entry['id']}`",
            f"- project: `{entry['project'] or 'global'}`",
            f"- origin: `{entry['origin']}`",
            f"- reviewed_at: `{entry.get('reviewed_at') or '-'}`",
        ]
    )
    anchors = entry.get("anchors") or []
    if anchors:
        from lydite import anchors as ANC

        def _fmt_skill_anchor(anc: dict) -> str:
            sel_disp = ANC.format_selector_display(anc.get("selector") or ())
            loc = f"{anc['rel_path']}#{sel_disp}" if sel_disp else anc["rel_path"]
            rev = int(anc.get("grounding_rev") or 1)
            rev_tag = f", rev={rev}" if rev > 1 else ""
            return f"`{loc}` ({anc['anchor_kind']}{rev_tag}, verified {anc['verified_at']})"

        rel_desc = ", ".join(_fmt_skill_anchor(anc) for anc in anchors)
        lines.append(f"- anchors: {rel_desc}")
    else:
        lines.append("- anchors: none")
    lines.append("")
    return "\n".join(lines)


def export_skill(
    root: Path | str | None,
    entry_id: str,
    out_dir: Path | str,
    *,
    name: str | None = None,
    force: bool = False,
    now: str | None = None,
) -> dict:
    """Export one verified, confirmed, non-drifted `procedure` entry as `<out_dir>/SKILL.md`."""
    if not isinstance(entry_id, str) or not ES._ENTRY_ID_RE.match(entry_id.strip()):
        raise SkillExportError(f"invalid entry id: {entry_id!r}")
    if out_dir is None or not str(out_dir).strip():
        raise SkillExportError("out_dir must be a non-empty directory path")
    eid = entry_id.strip()
    data_root = Path(root or store.default_data_root())
    db = store.db_path(data_root)
    if not db.is_file():
        raise SkillExportError(f"entries.db not found under {data_root}")

    con = store._connect_ro(db)
    try:
        with store._ro_snapshot(con):
            row = con.execute("SELECT * FROM entries WHERE id = ?", (eid,)).fetchone()
            if row is None:
                raise SkillExportError(f"entry not found: {eid!r}")
            entry = store._row_to_entry(con, row)
            if entry["kind"] != "procedure":
                raise SkillExportError(f"export-skill requires kind='procedure' (got {entry['kind']!r})")
            if entry["state"] != "confirmed":
                raise SkillExportError(f"export-skill requires state='confirmed' (got {entry['state']!r})")
            ifc = store.evaluate_entry_ifc_ro(con, eid)
            if ifc["has_external_taint"]:
                raise SkillExportError(
                    f"entry {eid} carries untrusted IFC taint ({','.join(ifc['taint_labels'])}) and cannot be exported as a skill"
                )
            eval_res = invalidation.evaluate_active_entries_ro(
                con,
                project=entry["project"],
                include_global_preferences=False,
                now=now,
            )
            if eid not in eval_res["valid_ids"]:
                reason = eval_res["suppressed"].get(eid) or "drifted"
                raise SkillExportError(f"entry {eid} is currently invalid/drifted ({reason})")

            proj_roots: list[str] = []
            for prow in con.execute("SELECT repo_roots_json FROM projects").fetchall():
                proj_roots.extend(json.loads(prow["repo_roots_json"]))
    finally:
        con.close()

    if name is not None:
        if not isinstance(name, str) or not _SKILL_NAME_RE.match(name):
            raise SkillExportError(f"invalid skill name {name!r} (expected lowercase [a-z0-9-])")
        skill_name = name
    else:
        skill_name = derive_skill_name(entry["text"])
    content = render_skill_markdown(entry, skill_name=skill_name)
    errors = validate_skill_markdown(content, forbidden_paths=proj_roots)
    if errors:
        raise SkillExportError("SKILL.md validation failed: " + "; ".join(errors))

    dest_dir = Path(out_dir)
    if store._is_reparse_or_symlink(dest_dir):
        raise SkillExportError(f"refusing symlinked destination directory: {dest_dir}")
    if dest_dir.exists() and not dest_dir.is_dir():
        raise SkillExportError(f"destination path is not a directory: {dest_dir}")
    dest_file = dest_dir / "SKILL.md"
    if os.path.lexists(dest_file):
        if not force:
            raise SkillExportError(f"destination already exists: {dest_file} (pass --force to overwrite)")
        if store._is_reparse_or_symlink(dest_file):
            dest_file.unlink()

    dest_dir.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="\n",
            dir=str(dest_dir),
            prefix=".SKILL-",
            suffix=".tmp",
            delete=False,
        ) as fh:
            tmp_path = Path(fh.name)
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(str(tmp_path), str(dest_file))
        tmp_path = None
    finally:
        if tmp_path is not None and tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass

    return {
        "entry_id": eid,
        "skill_name": skill_name,
        "out_file": str(dest_file),
        "bytes": len(content.encode("utf-8")),
        "validated": True,
    }
