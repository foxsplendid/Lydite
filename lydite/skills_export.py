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


def validate_skill_markdown(
    content: str,
    *,
    forbidden_paths: Sequence[str] = (),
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

    section_bodies: dict[str, str] = {}
    matches = list(re.finditer(r"(?m)^##\s+(.+?)\s*$", body))
    found_titles = [m.group(1).strip() for m in matches]
    if len(found_titles) != len(set(found_titles)):
        errors.append("duplicate '##' section headings are forbidden")
    for req in _REQUIRED_SECTIONS:
        if req not in found_titles:
            errors.append(f"missing required section '## {req}'")
    unexpected = set(found_titles) - set(_REQUIRED_SECTIONS)
    if unexpected:
        errors.append(f"unexpected '##' section headings: {sorted(unexpected)}")
    for idx, m in enumerate(matches):
        sec_name = m.group(1).strip()
        start = m.end()
        end = matches[idx + 1].start() if idx + 1 < len(matches) else len(body)
        sec_text = body[start:end].strip()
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

    if not section_bodies.get("Lydite", "").strip():
        errors.append("section '## Lydite' must be non-empty")

    return errors


def render_skill_markdown(entry: dict, *, skill_name: str) -> str:
    if not _SKILL_NAME_RE.match(skill_name):
        raise SkillExportError(f"invalid skill name {skill_name!r} (expected lowercase [a-z0-9-])")
    payload = entry.get("payload") or {}
    trigger_raw = _strip_controls(str(payload.get("trigger") or ""), allow_newlines=True)
    # Prevent embedded markdown '## ' headings inside prose from splitting sections.
    trigger = "\n".join(
        ("\\" + ln if re.match(r"^\s*#{1,6}\s", ln) else ln)
        for ln in trigger_raw.replace("\r\n", "\n").split("\n")
    )
    steps = [_strip_controls(str(s), allow_newlines=False) for s in (payload.get("steps") or ())]
    pitfalls = [_strip_controls(str(p), allow_newlines=False) for p in (payload.get("pitfalls") or ())]
    verification = _strip_controls(str(payload.get("verification") or ""), allow_newlines=False)
    title = _strip_controls(str(entry.get("text") or ""), allow_newlines=False)
    why = _strip_controls(str(entry.get("why") or ""), allow_newlines=False)

    desc_base = f"{' '.join(title.split())}. Use when: {' '.join(trigger.split())}"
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
