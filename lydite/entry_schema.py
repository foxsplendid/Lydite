# -*- coding: utf-8 -*-
"""V2 entry schema validation, canonicalization, and deterministic ID hashing."""

from __future__ import annotations

import calendar
import hashlib
import json
import re
import unicodedata
from datetime import datetime, timedelta, timezone
from pathlib import Path, PurePosixPath

SCHEMA_VERSION = "entry/1.1"
SUPPORTED_SCHEMA_VERSIONS = ("entry/1.0", "entry/1.1")
SCHEMA_PATH = Path(__file__).resolve().parent.parent / "schemas" / "entry.json"

KINDS = ("state", "decision", "fact", "preference", "todo", "procedure")
NAMED_OPTIONAL_KINDS = ("fact", "preference")
NAMED_SLOT_KINDS = ("state", "fact", "preference")
ORIGINS = ("user_stated", "tool_verified", "agent_inferred", "external_doc")
ORIGIN_RANK = {
    "external_doc": 1,
    "agent_inferred": 2,
    "tool_verified": 3,
    "user_stated": 4,
}
STATES = ("draft", "confirmed", "stale", "superseded", "rejected", "archived")
ACTIVE_STATES = ("draft", "confirmed", "stale")
STALE_REASONS = (
    "",
    "expired",
    "anchor_missing",
    "anchor_changed",
    "dependency_stale",
    "low_utility",
)
LINK_TYPES = ("supersedes", "depends_on", "contradicts", "derived_from", "related_to", "retracts")
ANCHOR_KINDS = ("file_blob", "path_exists", "symbol_ast", "config_key", "symbol_sig")
STRUCTURAL_ANCHOR_KINDS = ("symbol_ast", "config_key", "symbol_sig")
ENTRY_ACTIONS = ("propose", "retract")
MAX_EXCERPT_LEN = 600
MAX_TAGS = 8
PLACEHOLDER_VERIFICATIONS = frozenset({"tbd", "n/a", "na", "none", "todo", "xxx", "unknown"})

_STATE_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_ENTRY_ID_RE = re.compile(r"^e_[0-9a-f]{12}$")
_COMMIT_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")
_DRIVE_PREFIX_RE = re.compile(r"^[A-Za-z]:")
_TAG_CLEAN_RE = re.compile(r"[^a-z0-9\u4e00-\u9fff._-]+")


class EntryValidationError(ValueError):
    """Raised when a proposed or stored V2 entry violates schema or gate rules."""


def _fmt_utc(dt: datetime) -> str:
    u = dt.astimezone(timezone.utc)
    return (
        f"{u.year:04d}-{u.month:02d}-{u.day:02d}"
        f"T{u.hour:02d}:{u.minute:02d}:{u.second:02d}.{u.microsecond:06d}Z"
    )


def now_utc() -> str:
    """Return current UTC timestamp in fixed-width ISO 8601 format."""
    return _fmt_utc(datetime.now(timezone.utc))


def normalize_utc(ts: str) -> str:
    """Parse an offset-aware ISO 8601 string and format as fixed-width UTC."""
    if not isinstance(ts, str) or not ts.strip():
        raise EntryValidationError("timestamp must be a non-empty ISO 8601 string")
    raw = ts.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError as exc:
        raise EntryValidationError(f"invalid ISO 8601 timestamp: {ts!r}") from exc
    if dt.tzinfo is None or dt.utcoffset() is None:
        raise EntryValidationError(f"timestamp must include UTC offset or Z: {ts!r}")
    return _fmt_utc(dt)


_MONTH_NAMES = {
    "jan": 1, "january": 1,
    "feb": 2, "february": 2,
    "mar": 3, "march": 3,
    "apr": 4, "april": 4,
    "may": 5,
    "jun": 6, "june": 6,
    "jul": 7, "july": 7,
    "aug": 8, "august": 8,
    "sep": 9, "sept": 9, "september": 9,
    "oct": 10, "october": 10,
    "nov": 11, "november": 11,
    "dec": 12, "december": 12,
}
_WEEKDAY_NAMES = {
    "mon": 0, "monday": 0,
    "tue": 1, "tues": 1, "tuesday": 1,
    "wed": 2, "wednesday": 2,
    "thu": 3, "thur": 3, "thurs": 3, "thursday": 3,
    "fri": 4, "friday": 4,
    "sat": 5, "saturday": 5,
    "sun": 6, "sunday": 6,
}
_YMD_RE = re.compile(r"^(\d{4})[-/](\d{1,2})[-/](\d{1,2})$")
_YM_RE = re.compile(r"^(\d{4})[-/](\d{1,2})$")
_Y_RE = re.compile(r"^(\d{4})$")
_MDY_TEXT_RE = re.compile(r"^([a-zA-Z]+)\.?\s+(\d{1,2})(?:st|nd|rd|th)?(?:,)?\s+(\d{4})$")
_DMY_TEXT_RE = re.compile(r"^(\d{1,2})(?:st|nd|rd|th)?\s+([a-zA-Z]+)\.?(?:,)?\s+(\d{4})$")
_MY_TEXT_RE = re.compile(r"^([a-zA-Z]+)\.?\s+(\d{4})$")
_EN_AGO_RE = re.compile(r"^(?:(a|an|\d+)\s+)(day|days|week|weeks|month|months|year|years)\s+ago$")
_CN_AGO_RE = re.compile(r"^(\d+)\s*(天|日|周|星期|个月|月|年)前$")
_LAST_WEEKDAY_RE = re.compile(r"^last\s+([a-zA-Z]+)$")


def _subtract_months(dt: datetime, months: int) -> datetime:
    total_m = dt.year * 12 + (dt.month - 1) - months
    if total_m < 0:
        raise EntryValidationError("relative event_time date out of range")
    y, m0 = divmod(total_m, 12)
    m = m0 + 1
    d = min(dt.day, calendar.monthrange(y, m)[1])
    return datetime(y, m, d, tzinfo=timezone.utc)


def _subtract_years(dt: datetime, years: int) -> datetime:
    y = dt.year - years
    if y < 1:
        raise EntryValidationError("relative event_time date out of range")
    d = min(dt.day, calendar.monthrange(y, dt.month)[1])
    return datetime(y, dt.month, d, tzinfo=timezone.utc)


def normalize_event_time(raw_val: object, *, reference_ts: str | None = None) -> str:
    """Normalize an explicit or relative episodic `event_time` into fixed-width UTC ISO 8601 (or `""`)."""
    if raw_val is None:
        return ""
    if not isinstance(raw_val, str):
        raise EntryValidationError("event_time must be a string")
    if "\x00" in raw_val or any(unicodedata.category(c) in ("Cc", "Cf") for c in raw_val):
        raise EntryValidationError("event_time contains invalid control characters")
    s = unicodedata.normalize("NFKC", raw_val).strip()
    if not s:
        return ""

    # 1. Full offset-aware ISO-8601 timestamp
    try:
        return normalize_utc(s)
    except EntryValidationError:
        pass

    # 2. Numeric date formats: YYYY-MM-DD, YYYY/MM/DD, YYYY-MM, YYYY/MM
    m = _YMD_RE.match(s)
    if m:
        y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
        try:
            return _fmt_utc(datetime(y, mo, d, tzinfo=timezone.utc))
        except ValueError as exc:
            raise EntryValidationError(f"invalid calendar event_time: {raw_val!r}") from exc
    m = _YM_RE.match(s)
    if m:
        y, mo = int(m.group(1)), int(m.group(2))
        try:
            return _fmt_utc(datetime(y, mo, 1, tzinfo=timezone.utc))
        except ValueError as exc:
            raise EntryValidationError(f"invalid calendar event_time: {raw_val!r}") from exc

    # 3. English named months: "March 15, 2026", "15 Mar 2026", "March 2026"
    m = _MDY_TEXT_RE.match(s)
    if m and m.group(1).lower() in _MONTH_NAMES:
        mo = _MONTH_NAMES[m.group(1).lower()]
        d, y = int(m.group(2)), int(m.group(3))
        try:
            return _fmt_utc(datetime(y, mo, d, tzinfo=timezone.utc))
        except ValueError as exc:
            raise EntryValidationError(f"invalid calendar event_time: {raw_val!r}") from exc
    m = _DMY_TEXT_RE.match(s)
    if m and m.group(2).lower() in _MONTH_NAMES:
        d, mo, y = int(m.group(1)), _MONTH_NAMES[m.group(2).lower()], int(m.group(3))
        try:
            return _fmt_utc(datetime(y, mo, d, tzinfo=timezone.utc))
        except ValueError as exc:
            raise EntryValidationError(f"invalid calendar event_time: {raw_val!r}") from exc
    m = _MY_TEXT_RE.match(s)
    if m and m.group(1).lower() in _MONTH_NAMES:
        mo, y = _MONTH_NAMES[m.group(1).lower()], int(m.group(2))
        try:
            return _fmt_utc(datetime(y, mo, 1, tzinfo=timezone.utc))
        except ValueError as exc:
            raise EntryValidationError(f"invalid calendar event_time: {raw_val!r}") from exc

    # 4. Deterministic relative date expressions anchored to reference_ts (recorded_at)
    low = " ".join(s.casefold().split())
    if reference_ts is not None:
        ref_norm = normalize_utc(reference_ts)
        ref_dt = datetime.fromisoformat(ref_norm[:-1] + "+00:00")
        ref_day = datetime(ref_dt.year, ref_dt.month, ref_dt.day, tzinfo=timezone.utc)
        if low in ("today", "今天", "今日"):
            return _fmt_utc(ref_day)
        if low in ("yesterday", "昨天", "昨日"):
            return _fmt_utc(ref_day - timedelta(days=1))
        if low in ("the day before yesterday", "前天"):
            return _fmt_utc(ref_day - timedelta(days=2))
        if low in ("tomorrow", "明天", "明日"):
            return _fmt_utc(ref_day + timedelta(days=1))
        m = _EN_AGO_RE.match(low)
        if m:
            n = 1 if m.group(1) in ("a", "an") else int(m.group(1))
            unit = m.group(2)
            if unit.startswith("day"):
                return _fmt_utc(ref_day - timedelta(days=n))
            if unit.startswith("week"):
                return _fmt_utc(ref_day - timedelta(days=7 * n))
            if unit.startswith("month"):
                return _fmt_utc(_subtract_months(ref_day, n))
            if unit.startswith("year"):
                return _fmt_utc(_subtract_years(ref_day, n))
        m = _CN_AGO_RE.match(low)
        if m:
            n = int(m.group(1))
            unit = m.group(2)
            if unit in ("天", "日"):
                return _fmt_utc(ref_day - timedelta(days=n))
            if unit in ("周", "星期"):
                return _fmt_utc(ref_day - timedelta(days=7 * n))
            if unit in ("个月", "月"):
                return _fmt_utc(_subtract_months(ref_day, n))
            if unit == "年":
                return _fmt_utc(_subtract_years(ref_day, n))
        m = _LAST_WEEKDAY_RE.match(low)
        if m and m.group(1) in _WEEKDAY_NAMES:
            target_wd = _WEEKDAY_NAMES[m.group(1)]
            delta = (ref_day.weekday() - target_wd) % 7
            if delta == 0:
                delta = 7
            return _fmt_utc(ref_day - timedelta(days=delta))

    raise EntryValidationError(f"invalid event_time: {raw_val!r}")


def parse_time_bound(raw_val: object, *, end_of_period: bool = False) -> str:
    """Parse a flexible date/time bound (`YYYY`, `YYYY-MM`, `YYYY-MM-DD`, or full ISO 8601) for range queries."""
    if not isinstance(raw_val, str) or not raw_val.strip():
        raise EntryValidationError(f"time bound must be a non-empty string: {raw_val!r}")
    s = unicodedata.normalize("NFKC", raw_val).strip()
    try:
        return normalize_utc(s)
    except EntryValidationError:
        pass
    m = _Y_RE.match(s)
    if m:
        y = int(m.group(1))
        if end_of_period:
            return _fmt_utc(datetime(y, 12, 31, 23, 59, 59, 999999, tzinfo=timezone.utc))
        return _fmt_utc(datetime(y, 1, 1, 0, 0, 0, 0, tzinfo=timezone.utc))
    m = _YM_RE.match(s)
    if m:
        y, mo = int(m.group(1)), int(m.group(2))
        try:
            last_day = calendar.monthrange(y, mo)[1]
            if end_of_period:
                return _fmt_utc(datetime(y, mo, last_day, 23, 59, 59, 999999, tzinfo=timezone.utc))
            return _fmt_utc(datetime(y, mo, 1, 0, 0, 0, 0, tzinfo=timezone.utc))
        except ValueError as exc:
            raise EntryValidationError(f"invalid time bound: {raw_val!r}") from exc
    m = _YMD_RE.match(s)
    if m:
        y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
        try:
            if end_of_period:
                return _fmt_utc(datetime(y, mo, d, 23, 59, 59, 999999, tzinfo=timezone.utc))
            return _fmt_utc(datetime(y, mo, d, 0, 0, 0, 0, tzinfo=timezone.utc))
        except ValueError as exc:
            raise EntryValidationError(f"invalid time bound: {raw_val!r}") from exc
    raise EntryValidationError(f"invalid time bound: {raw_val!r}")


def _strip_cf_cc_keep_ws(text: str) -> str:
    # Convert line/tab controls to spaces before dropping remaining Cc/Cf characters
    # so zero-width characters vanish while multiline boundaries stay separated.
    out = []
    for ch in text:
        if ch in ("\n", "\r", "\t"):
            out.append(" ")
        elif unicodedata.category(ch) in ("Cf", "Cc"):
            continue
        else:
            out.append(ch)
    return "".join(out)


def canonicalize_text(text: str) -> str:
    """Strip Cf/Cc invisibles, NFKC-normalize, casefold, and collapse whitespace."""
    if not isinstance(text, str):
        raise EntryValidationError("text value must be a string")
    cleaned = _strip_cf_cc_keep_ws(text)
    normalized = unicodedata.normalize("NFKC", cleaned).casefold()
    return " ".join(normalized.split()).strip()


def _clean_stored_text(text: str, *, field: str, redact_fn=None) -> str:
    if not isinstance(text, str):
        raise EntryValidationError(f"{field} must be a string")
    # Strip invisible Cf/Cc controls BEFORE redaction so zero-width characters
    # cannot split a secret token past regex rules.
    cleaned = "".join(
        ch for ch in text.replace("\x00", "")
        if ch in ("\n", "\r", "\t") or unicodedata.category(ch) not in ("Cf", "Cc")
    )
    value = redact_fn(cleaned) if redact_fn else cleaned
    return value.strip()


def _canonical_procedure_json(payload: dict) -> str:
    norm = {
        "trigger": canonicalize_text(payload["trigger"]),
        "steps": [canonicalize_text(s) for s in payload["steps"]],
        "pitfalls": [canonicalize_text(p) for p in payload.get("pitfalls") or []],
        "verification": canonicalize_text(payload["verification"]),
    }
    return json.dumps(norm, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def compute_entry_id(
    kind: str,
    project: str,
    name: str,
    text: str,
    payload: dict | None = None,
) -> str:
    """Compute the deterministic `e_<12 hex>` identifier for an entry."""
    norm_text = canonicalize_text(text)
    if kind == "procedure":
        if not isinstance(payload, dict):
            raise EntryValidationError("procedure requires a payload dictionary for ID hashing")
        norm_payload = _canonical_procedure_json(payload)
        raw = f"{kind}\0{project}\0\0{norm_text}\0{norm_payload}"
    else:
        raw = f"{kind}\0{project}\0{name}\0{norm_text}"
    return "e_" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]


def _validate_procedure_payload(payload: object, *, redact_fn=None) -> tuple[dict, str]:
    if not isinstance(payload, dict):
        raise EntryValidationError("procedure entries require a payload object")
    unknown = set(payload) - {"trigger", "steps", "pitfalls", "verification"}
    if unknown:
        raise EntryValidationError(f"unexpected procedure payload keys: {sorted(unknown)}")
    trigger = _clean_stored_text(payload.get("trigger"), field="payload.trigger", redact_fn=redact_fn)
    if not trigger:
        raise EntryValidationError("payload.trigger must be non-empty")

    raw_steps = payload.get("steps")
    if not isinstance(raw_steps, list) or not raw_steps:
        raise EntryValidationError("payload.steps must be a non-empty list")
    steps = []
    for idx, step in enumerate(raw_steps):
        cleaned = _clean_stored_text(step, field=f"payload.steps[{idx}]", redact_fn=redact_fn)
        if not cleaned:
            raise EntryValidationError(f"payload.steps[{idx}] must be non-empty")
        steps.append(cleaned)

    raw_pitfalls = payload.get("pitfalls")
    pitfalls = []
    if raw_pitfalls is not None:
        if not isinstance(raw_pitfalls, list):
            raise EntryValidationError("payload.pitfalls must be a list when provided")
        for idx, pitfall in enumerate(raw_pitfalls):
            cleaned = _clean_stored_text(pitfall, field=f"payload.pitfalls[{idx}]", redact_fn=redact_fn)
            if not cleaned:
                raise EntryValidationError(f"payload.pitfalls[{idx}] must be non-empty")
            pitfalls.append(cleaned)

    verification = _clean_stored_text(
        payload.get("verification"), field="payload.verification", redact_fn=redact_fn
    )
    non_ws_len = len("".join(verification.split()))
    if non_ws_len < 5 or canonicalize_text(verification) in PLACEHOLDER_VERIFICATIONS:
        raise EntryValidationError(
            "payload.verification must state a real verification check (>=5 non-space chars)"
        )

    clean = {
        "trigger": trigger,
        "steps": steps,
        "pitfalls": pitfalls,
        "verification": verification,
    }
    serialized = json.dumps(clean, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    if len(serialized) > 1500:
        raise EntryValidationError("procedure payload_json exceeds 1500 characters")
    return clean, serialized


_WIN_RESERVED_NAMES = frozenset(
    {"con", "prn", "aux", "nul"}
    | {f"com{i}" for i in range(1, 10)}
    | {f"lpt{i}" for i in range(1, 10)}
)


def validate_rel_path(rel_path: object) -> str:
    """Validate and normalize a safe project-relative path for entry_anchors."""
    if not isinstance(rel_path, str) or not rel_path.strip():
        raise EntryValidationError("anchor rel_path must be a non-empty string")
    if "\x00" in rel_path or any(unicodedata.category(c) in ("Cf", "Cc") for c in rel_path):
        raise EntryValidationError(f"anchor rel_path contains control characters: {rel_path!r}")
    if rel_path != rel_path.strip():
        raise EntryValidationError(f"anchor rel_path cannot have leading/trailing whitespace: {rel_path!r}")
    raw = rel_path.replace("\\", "/")
    if raw.startswith("/") or _DRIVE_PREFIX_RE.match(raw) or ":" in raw:
        raise EntryValidationError(f"anchor rel_path must be relative without ':' or ADS: {rel_path!r}")
    parts = [p for p in raw.split("/") if p and p != "."]
    if not parts or any(p == ".." for p in parts):
        raise EntryValidationError(f"anchor rel_path must not traverse parents: {rel_path!r}")
    for part in parts:
        if part.endswith((".", " ")):
            raise EntryValidationError(f"anchor rel_path segment cannot end with dot/space: {rel_path!r}")
        stem = part.split(".", 1)[0].rstrip(" ").casefold()
        if stem in _WIN_RESERVED_NAMES:
            raise EntryValidationError(f"anchor rel_path uses reserved Windows device name: {rel_path!r}")
    return PurePosixPath(*parts).as_posix()


def _validate_anchors(anchors: object) -> list[dict]:
    if anchors is None:
        return []
    if not isinstance(anchors, list):
        raise EntryValidationError("anchors must be a list")
    from lydite import anchors as ANC

    out = []
    seen_keys: set[tuple[str, str, str, str]] = set()
    for idx, item in enumerate(anchors):
        if not isinstance(item, dict):
            raise EntryValidationError(f"anchors[{idx}] must be an object")
        raw_kind = item.get("anchor_kind")
        kind = "file_blob" if raw_kind is None else raw_kind
        if not isinstance(kind, str) or kind not in ANCHOR_KINDS:
            raise EntryValidationError(f"invalid anchor_kind: {kind!r}")
        raw_rel, raw_sel = ANC.split_rel_path_and_selector(
            item.get("rel_path"),
            item.get("selector"),
            kind,
        )
        rel_path = validate_rel_path(raw_rel)
        sel_tuple, selector_json = ANC.normalize_selector(raw_sel, anchor_kind=kind)
        raw_repo = item.get("repo_root")
        repo_root = "" if raw_repo is None else raw_repo
        if not isinstance(repo_root, str) or "\x00" in repo_root or any(
            unicodedata.category(c) in ("Cf", "Cc") for c in repo_root
        ):
            raise EntryValidationError("anchor repo_root must be a clean string")
        raw_sha = item.get("commit_sha")
        commit_sha = "" if raw_sha is None else raw_sha
        if not isinstance(commit_sha, str) or (commit_sha and not _COMMIT_SHA_RE.match(commit_sha)):
            raise EntryValidationError(f"invalid anchor commit_sha: {commit_sha!r}")
        raw_hash = item.get("anchor_hash")
        anchor_hash = "" if raw_hash is None else raw_hash
        if not isinstance(anchor_hash, str):
            raise EntryValidationError("anchor_hash must be a string")
        dedup_key = (repo_root.strip().replace("\\", "/").casefold(), rel_path.casefold(), kind, selector_json)
        if dedup_key in seen_keys:
            raise EntryValidationError(f"duplicate anchor key in proposal: {rel_path!r} ({kind} {selector_json})")
        seen_keys.add(dedup_key)
        out.append({
            "repo_root": repo_root.strip(),
            "rel_path": rel_path,
            "anchor_kind": kind,
            "selector": list(sel_tuple),
            "selector_json": selector_json,
            "anchor_hash": anchor_hash.strip(),
            "commit_sha": commit_sha.strip().lower(),
        })
    return out


def normalize_tag(raw_tag: object, *, redact_fn=None) -> str:
    """Validate and normalize a compact entity/topic tag (2..48 chars)."""
    if not isinstance(raw_tag, str):
        raise EntryValidationError("tag must be a string")
    cleaned = _clean_stored_text(raw_tag, field="tags", redact_fn=redact_fn)
    low = unicodedata.normalize("NFKC", cleaned).casefold()
    if low.startswith("[redacted"):
        raise EntryValidationError("tag must not contain redacted secret material")
    norm = _TAG_CLEAN_RE.sub("-", "-".join(low.split())).strip("._-")
    norm = re.sub(r"-{2,}", "-", norm)
    if len(norm) < 2 or len(norm) > 48:
        raise EntryValidationError(f"tag must normalize to 2..48 chars: {raw_tag!r}")
    return norm


def _validate_tags(raw_tags: object, *, redact_fn=None) -> list[str]:
    if raw_tags is None:
        return []
    if not isinstance(raw_tags, list):
        raise EntryValidationError("tags must be a list of strings")
    if len(raw_tags) > MAX_TAGS:
        raise EntryValidationError(f"tags cannot exceed {MAX_TAGS} items")
    out = sorted({normalize_tag(item, redact_fn=redact_fn) for item in raw_tags})
    return out


def _validate_links(
    links: object,
    entry_id: str,
    supersedes: object,
    retracts: object = None,
) -> list[dict]:
    out = []
    seen = set()
    if links is not None:
        if not isinstance(links, list):
            raise EntryValidationError("links must be a list")
        for idx, item in enumerate(links):
            if not isinstance(item, dict):
                raise EntryValidationError(f"links[{idx}] must be an object")
            rel_type = item.get("rel_type")
            if rel_type not in LINK_TYPES:
                raise EntryValidationError(f"invalid link rel_type: {rel_type!r}")
            from_id = item.get("from_id")
            if from_id is not None and from_id != "" and from_id != entry_id:
                raise EntryValidationError("link from_id must match the entry's own id")
            to_id = item.get("to_id")
            if not isinstance(to_id, str) or not _ENTRY_ID_RE.match(to_id):
                raise EntryValidationError(f"invalid link to_id: {to_id!r}")
            if to_id == entry_id:
                raise EntryValidationError("self-referential entry links are forbidden")
            key = (entry_id, to_id, rel_type)
            if key not in seen:
                seen.add(key)
                out.append({"from_id": entry_id, "to_id": to_id, "rel_type": rel_type})
    if supersedes is not None and supersedes != "":
        if not isinstance(supersedes, str) or not _ENTRY_ID_RE.match(supersedes):
            raise EntryValidationError(f"invalid supersedes id: {supersedes!r}")
        if supersedes == entry_id:
            raise EntryValidationError("entry cannot supersede itself")
        key = (entry_id, supersedes, "supersedes")
        if key not in seen:
            seen.add(key)
            out.append({"from_id": entry_id, "to_id": supersedes, "rel_type": "supersedes"})
    if retracts is not None and retracts != "":
        retract_items = [retracts] if isinstance(retracts, str) else retracts
        if not isinstance(retract_items, list):
            raise EntryValidationError(f"invalid retracts target: {retracts!r}")
        for target_id in retract_items:
            if not isinstance(target_id, str) or not _ENTRY_ID_RE.match(target_id):
                raise EntryValidationError(f"invalid retracts id: {target_id!r}")
            if target_id == entry_id:
                raise EntryValidationError("entry cannot retract itself")
            key = (entry_id, target_id, "retracts")
            if key not in seen:
                seen.add(key)
                out.append({"from_id": entry_id, "to_id": target_id, "rel_type": "retracts"})
    return out


def validate_entry_input(raw: object, *, via_mcp: bool = False, redact_fn=None) -> dict:
    """Validate, redact, normalize, and compute the canonical ID for an entry proposal."""
    if not isinstance(raw, dict):
        raise EntryValidationError("entry proposal must be a JSON object")

    raw_action = raw.get("action")
    action = "propose" if raw_action is None else raw_action
    if not isinstance(action, str) or action not in ENTRY_ACTIONS:
        raise EntryValidationError(f"invalid action: {action!r}")

    kind = raw.get("kind")
    if kind not in KINDS:
        raise EntryValidationError(f"invalid kind: {kind!r}")

    project = raw.get("project") if raw.get("project") is not None else ""
    if not isinstance(project, str):
        raise EntryValidationError("project must be a string")
    if any(unicodedata.category(c) in ("Cc", "Cf") for c in project):
        raise EntryValidationError("invalid project identifier")
    project = unicodedata.normalize("NFKC", project).strip()
    if len(project) > 128:
        raise EntryValidationError("invalid project identifier")

    name = raw.get("name") if raw.get("name") is not None else ""
    if not isinstance(name, str):
        raise EntryValidationError("name must be a string")
    name = name.strip()
    if kind == "state":
        if not _STATE_NAME_RE.match(name):
            raise EntryValidationError("state entries require lowercase name matching [a-z0-9][a-z0-9_-]{0,63}")
    elif kind in NAMED_OPTIONAL_KINDS:
        if name != "" and not _STATE_NAME_RE.match(name):
            raise EntryValidationError(
                f"{kind} optional slot name must match [a-z0-9][a-z0-9_-]{{0,63}}"
            )
    elif name != "":
        raise EntryValidationError(f"{kind} entries must leave name empty")

    why_raw = raw.get("why") if raw.get("why") is not None else ""
    why = _clean_stored_text(why_raw, field="why", redact_fn=redact_fn)
    if len(why) > 600:
        raise EntryValidationError("why exceeds 600 characters")

    raw_text = raw.get("text")
    if action == "retract" and (raw_text is None or (isinstance(raw_text, str) and not raw_text.strip())):
        retr_hint = raw.get("retracts")
        if isinstance(retr_hint, list) and retr_hint:
            hint_str = str(retr_hint[0])
        elif isinstance(retr_hint, str) and retr_hint.strip():
            hint_str = retr_hint.strip()
        elif name:
            hint_str = f"{kind}:{name}"
        else:
            hint_str = "target entry"
        raw_text = f"[retract] {why or hint_str}"[:600]

    text = _clean_stored_text(raw_text, field="text", redact_fn=redact_fn)
    if not text or not any(not c.isspace() for c in text):
        raise EntryValidationError("text must be non-empty")
    if len(text) > 600:
        raise EntryValidationError("text exceeds 600 characters")

    raw_origin = raw.get("origin")
    origin = "agent_inferred" if raw_origin is None else raw_origin
    if not isinstance(origin, str) or origin not in ORIGINS:
        raise EntryValidationError(f"invalid origin: {origin!r}")

    raw_payload = raw.get("payload")
    if kind == "procedure":
        payload, payload_json = _validate_procedure_payload(raw_payload, redact_fn=redact_fn)
    else:
        if raw_payload is not None:
            raise EntryValidationError(f"{kind} entries must not carry payload")
        payload, payload_json = None, None

    anchors = _validate_anchors(raw.get("anchors"))
    tags = _validate_tags(raw.get("tags"), redact_fn=redact_fn)
    ref_raw = raw.get("ref") if raw.get("ref") is not None else ""
    ref = _clean_stored_text(ref_raw, field="ref", redact_fn=redact_fn)
    if "\n" in ref or "\r" in ref:
        raise EntryValidationError("ref must be single-line")
    if len(ref) > 200:
        raise EntryValidationError("ref exceeds 200 characters")

    excerpt_raw = raw.get("excerpt") if raw.get("excerpt") is not None else ""
    excerpt = _clean_stored_text(excerpt_raw, field="excerpt", redact_fn=redact_fn)
    if len(excerpt) > MAX_EXCERPT_LEN:
        raise EntryValidationError(f"excerpt exceeds {MAX_EXCERPT_LEN} characters")

    if via_mcp:
        if origin == "user_stated":
            raise EntryValidationError("MCP callers cannot propose origin='user_stated'")
        if origin == "tool_verified" and not (anchors or ref):
            raise EntryValidationError("MCP origin='tool_verified' requires non-empty anchors or ref")

    raw_recorded = raw.get("recorded_at")
    recorded_at = now_utc() if raw_recorded is None else normalize_utc(raw_recorded)
    raw_valid_from = raw.get("valid_from")
    valid_from = recorded_at if raw_valid_from is None else normalize_utc(raw_valid_from)
    valid_until = normalize_utc(raw["valid_until"]) if raw.get("valid_until") is not None else None
    if valid_until is not None and valid_until < valid_from:
        raise EntryValidationError("valid_until must not precede valid_from")
    event_time = normalize_event_time(raw.get("event_time"), reference_ts=recorded_at)

    entry_id = compute_entry_id(kind, project, name, text, payload=payload)
    links = _validate_links(raw.get("links"), entry_id, raw.get("supersedes"), raw.get("retracts"))
    has_retract_link = any(lk["rel_type"] == "retracts" for lk in links)
    if action == "retract" and not has_retract_link and not (kind in NAMED_SLOT_KINDS and name != ""):
        raise EntryValidationError(
            "action='retract' requires retracts target id(s) or a named slot (state/fact/preference with name)"
        )

    return {
        "schema_version": SCHEMA_VERSION,
        "id": entry_id,
        "action": action,
        "kind": kind,
        "name": name,
        "text": text,
        "why": why,
        "project": project,
        "state": "draft",
        "origin": origin,
        "valid_from": valid_from,
        "valid_until": valid_until,
        "recorded_at": recorded_at,
        "event_time": event_time,
        "superseded_at": None,
        "reviewed_at": "",
        "reviewed_by": "",
        "stale_reason": "",
        "payload": payload,
        "payload_json": payload_json,
        "anchors": anchors,
        "links": links,
        "tags": tags,
        "ref": ref,
        "excerpt": excerpt,
    }
