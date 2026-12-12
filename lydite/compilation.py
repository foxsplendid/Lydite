# -*- coding: utf-8 -*-
"""Source-level IFC taint gate & slow multi-episode runner-attested skill compilation (M3)."""

from __future__ import annotations

from collections import deque
import hashlib
import hmac
import json
import os
import re
import secrets
import shlex
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unicodedata
from pathlib import Path, PurePosixPath
from typing import Mapping, NamedTuple, Sequence

from lydite import anchors as ANC
from lydite import entry_schema as ES
from lydite import invalidation, redact, review, skills_export, store, transcripts

DEFAULT_MIN_CORROBORATED_EPISODES = 2
VALID_VERIFIER_KINDS = ("cli_runner", "harness_attested")
CONTENT_BINDING_ANCHOR_KINDS = frozenset({"file_blob", "symbol_ast", "config_key", "symbol_sig"})
RUNNER_KEY_FILENAME = "runner_attestation.key"

_RECEIPT_ID_RE = re.compile(r"^rcpt_[0-9a-f]{16}\Z")
_SLOT_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{0,31}\Z")
_SHA256_LC_RE = re.compile(r"^[0-9a-f]{64}\Z")
_PY_BIN_RE = re.compile(r"(?i)^python(?:3(?:\.\d+)?)?(?:\.exe)?\Z")
_VERIFICATION_PREFIX_RE = re.compile(r"(?i)^(?:run|execute)\s+")

_FORBIDDEN_SHELL_WRAPPERS = frozenset({
    "sh",
    "bash",
    "zsh",
    "dash",
    "ksh",
    "fish",
    "csh",
    "tcsh",
    "cmd",
    "powershell",
    "pwsh",
    "eval",
    "env",
    "sudo",
    "timeout",
    "xargs",
})
_FORBIDDEN_TRIVIAL_BINARIES = frozenset({
    "true",
    "false",
    "echo",
    "printf",
    "cat",
    "head",
    "tail",
    "pwd",
    "ls",
    "dir",
    "whoami",
    "id",
    "date",
    "sleep",
    "yes",
    "noop",
    ":",
})
_ALLOWED_EXTERNAL_VERIFIER_STEMS = frozenset({
    "python",
    "python3",
    "pytest",
    "ruff",
    "mypy",
    "flake8",
    "cargo",
    "go",
    "npm",
    "pnpm",
    "yarn",
    "node",
    "tsc",
    "deno",
    "bun",
})
_INLINE_EVAL_FLAGS: dict[str, frozenset[str]] = {
    "node": frozenset({"-e", "--eval"}),
    "perl": frozenset({"-e", "-E"}),
    "ruby": frozenset({"-e"}),
    "php": frozenset({"-r"}),
    "lua": frozenset({"-e"}),
}
_EPHEMERAL_WORKSPACE_DIRS = frozenset({
    ".git",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".venv",
    "venv",
    "node_modules",
})
_EPHEMERAL_SUFFIXES = (".pyc", ".pyo")
_MAX_VERIFY_CMD_JSON_LEN = 2048


class SkillCompilationError(skills_export.SkillExportError):
    """Raised when IFC taint, runner attestation, or corroboration gates block skill compilation."""


def _clean_meta_identifier(
    val: object,
    *,
    field: str,
    max_len: int = 128,
    err_cls: type[Exception] = SkillCompilationError,
) -> str:
    if not isinstance(val, str):
        raise err_cls(f"{field} must be a string")
    if "\x00" in val or any(unicodedata.category(c) in ("Cc", "Cf") for c in val):
        raise err_cls(f"{field} contains disallowed control characters")
    norm = unicodedata.normalize("NFKC", val).strip()
    if not norm or len(norm) > max_len:
        raise err_cls(f"{field} must be 1..{max_len} non-whitespace characters")
    if redact.redact(norm) != norm:
        raise err_cls(f"{field} contains secret or host-path material")
    return norm


def compute_procedure_artifact_sha256(entry_or_row: Mapping[str, object]) -> str:
    """Versioned SHA-256 over all instruction-bearing fields (`text`, `why`, `payload_json`) of a procedure."""
    text = str(entry_or_row.get("text") or "")
    why = str(entry_or_row.get("why") or "")
    pjson = entry_or_row.get("payload_json")
    if pjson is None:
        payload = entry_or_row.get("payload")
        pjson_str = (
            json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            if payload is not None
            else ""
        )
    else:
        pjson_str = str(pjson or "")
    raw = f"proc-artifact-v1\0{text}\0{why}\0{pjson_str}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def runner_key_path(root: Path | str | None) -> Path:
    return Path(root or store.default_data_root()) / RUNNER_KEY_FILENAME


def load_runner_key_ro(root: Path | str | None) -> bytes | None:
    """Load the local 32-byte runner HMAC key if present (never exported in JSONL)."""
    kpath = runner_key_path(root)
    if store._is_reparse_or_symlink(kpath) or not kpath.is_file():
        return None
    try:
        raw_hex = kpath.read_text(encoding="ascii").strip()
    except (OSError, UnicodeDecodeError):
        return None
    if not _SHA256_LC_RE.match(raw_hex):
        return None
    return bytes.fromhex(raw_hex)


def install_trusted_runner_key(root: Path | str | None, key: bytes) -> None:
    """Atomically install a 32-byte runner HMAC key under `<data_root>/runner_attestation.key` (`0o600`)."""
    if not isinstance(key, (bytes, bytearray)) or len(key) != 32:
        raise SkillCompilationError("trusted_runner_key must be 32 raw bytes")
    data_root = Path(root or store.default_data_root())
    if store._is_reparse_or_symlink(data_root):
        raise SkillCompilationError(f"refusing symlinked data_root: {data_root}")
    data_root.mkdir(parents=True, exist_ok=True)
    kpath = runner_key_path(data_root)
    if os.path.lexists(kpath) and store._is_reparse_or_symlink(kpath):
        raise SkillCompilationError(f"refusing symlinked runner key file: {kpath}")
    hex_str = bytes(key).hex() + "\n"
    tmp_path: Path | None = None
    try:
        fd, tmp_name = tempfile.mkstemp(prefix=".runner-key-", suffix=".tmp", dir=str(data_root))
        tmp_path = Path(tmp_name)
        try:
            os.chmod(fd, 0o600)
        except OSError:
            pass
        with os.fdopen(fd, "w", encoding="ascii", newline="\n") as fh:
            fh.write(hex_str)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(str(tmp_path), str(kpath))
        tmp_path = None
        try:
            os.chmod(kpath, 0o600)
        except OSError:
            pass
    finally:
        if tmp_path is not None and tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def get_or_create_runner_key(root: Path | str | None) -> bytes:
    """Load or atomically initialize the store's local 32-byte runner HMAC key."""
    existing = load_runner_key_ro(root)
    if existing is not None:
        return existing
    new_key = secrets.token_bytes(32)
    install_trusted_runner_key(root, new_key)
    return new_key


def compute_witness_sha256(source: Mapping[str, object]) -> str:
    """Bind the exact source and role-separated text, independent of public content checksums."""
    fields = ["project", "agent", "session_id"]
    if "episode_id" in source:
        kind = "episode"
        fields.extend(["episode_id", "task_id", "boundary_kind", "summary", "raw_body"])
    else:
        kind = "session"
        fields.extend(["title", "user_body", "assistant_body"])
    material = ["lyd-witness-v1", kind, *(source[field] for field in fields)]
    payload = json.dumps(material, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def compute_receipt_mac(key: bytes, rcpt: Mapping[str, object]) -> str:
    """Compute collision-free HMAC-SHA256 attestation over canonical `skill_receipt` fields."""
    if not isinstance(key, (bytes, bytearray)) or len(key) != 32:
        raise SkillCompilationError("runner HMAC key must be 32 bytes")
    witness_sha = rcpt.get("witness_sha256")
    if not isinstance(witness_sha, str) or not _SHA256_LC_RE.fullmatch(witness_sha):
        raise SkillCompilationError("runner receipt requires a signed source witness")
    canonical_tuple = [
        "lyd-rcpt-mac-v2",
        witness_sha,
        str(rcpt["receipt_id"]),
        str(rcpt["entry_id"]),
        str(rcpt["project"]),
        str(rcpt["candidate_sha256"]),
        str(rcpt["task_id"]),
        str(rcpt["episode_root"]),
        int(rcpt["grounding_rev"]),
        str(rcpt["workspace_tree_hash"]),
        str(rcpt["verify_cmd_json"]),
        int(rcpt["exit_code"]),
        int(rcpt["taint_mask"]),
        str(rcpt["verifier_kind"]),
    ]
    payload = json.dumps(canonical_tuple, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hmac.new(bytes(key), payload, hashlib.sha256).hexdigest()


def verify_receipt_mac_with_key(key: bytes | None, rcpt: Mapping[str, object]) -> bool:
    """Constant-time verification of `skill_receipt.attestation_mac` against `key`."""
    if key is None or not isinstance(key, (bytes, bytearray)) or len(key) != 32:
        return False
    mac = rcpt.get("attestation_mac")
    if not isinstance(mac, str) or not _SHA256_LC_RE.match(mac):
        return False
    try:
        expected = compute_receipt_mac(bytes(key), rcpt)
    except (KeyError, TypeError, ValueError, SkillCompilationError):
        return False
    return hmac.compare_digest(mac, expected)


def compute_receipt_id(
    entry_id: str,
    candidate_sha256: str,
    task_id: str,
    episode_root: str,
) -> str:
    """Deterministic content-addressed receipt identifier for `(entry_id, candidate_sha256, task_id, episode_root)`."""
    raw = f"{entry_id}\0{candidate_sha256}\0{task_id}\0{episode_root}"
    return "rcpt_" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _binary_stem_key(arg0: str) -> str:
    name = PurePosixPath(arg0.replace("\\", "/")).name.casefold()
    for ext in (".exe", ".cmd", ".bat"):
        if name.endswith(ext) and len(name) > len(ext):
            name = name[: -len(ext)]
            break
    return name


def _check_no_inline_eval(argv: Sequence[str], *, err_cls: type[Exception]) -> None:
    stem = _binary_stem_key(argv[0])
    if stem in _FORBIDDEN_SHELL_WRAPPERS:
        raise err_cls(
            f"shell wrapper or eval binary {stem!r} is forbidden in verify-skill; "
            "invoke the target test/check binary directly with shell=False"
        )
    if stem in _FORBIDDEN_TRIVIAL_BINARIES:
        raise err_cls(
            f"trivial or non-verifying binary {stem!r} is forbidden in verify-skill"
        )
    if _PY_BIN_RE.match(PurePosixPath(argv[0].replace("\\", "/")).name):
        for tok in argv[1:]:
            if tok == "-c" or tok.startswith("-c"):
                raise err_cls(
                    "inline 'python -c' evaluation is forbidden in verify-skill; run a module (-m) or repo script"
                )
    bad_flags = _INLINE_EVAL_FLAGS.get(stem)
    if bad_flags is not None:
        for tok in argv[1:]:
            if tok in bad_flags:
                raise err_cls(f"inline '{stem} {tok}' evaluation is forbidden in verify-skill")


def validate_portable_verify_argv(
    argv: object,
    *,
    err_cls: type[Exception] = SkillCompilationError,
) -> list[str]:
    """Validate an already-normalized host-path-free `verify_cmd` argv list."""
    if not isinstance(argv, list) or not (1 <= len(argv) <= 32):
        raise err_cls("verify_cmd must be a list of 1..32 arguments")
    cleaned: list[str] = []
    for idx, raw_tok in enumerate(argv):
        if not isinstance(raw_tok, str) or not raw_tok.strip():
            raise err_cls(f"verify_cmd[{idx}] must be a non-empty string")
        if len(raw_tok) > 512 or "\x00" in raw_tok or any(
            unicodedata.category(c) in ("Cc", "Cf") for c in raw_tok
        ):
            raise err_cls(f"verify_cmd[{idx}] contains invalid control characters or exceeds 512 chars")
        if skills_export._has_secret_material(raw_tok) or redact.redact(raw_tok) != raw_tok:
            raise err_cls(f"verify_cmd[{idx}] contains secret or raw host user-path material")
        for rx in skills_export._RAW_HOST_PATH_PATTERNS:
            if rx.search(raw_tok):
                raise err_cls(f"verify_cmd[{idx}] leaks raw host user path")
        norm_slash = raw_tok.replace("\\", "/")
        if norm_slash.startswith("/") or re.match(r"^[A-Za-z]:/", norm_slash):
            raise err_cls(f"verify_cmd[{idx}] must be portable and relative, not an absolute path")
        if ".." in PurePosixPath(norm_slash).parts:
            raise err_cls(f"verify_cmd[{idx}] must not contain '..' path traversal")
        cleaned.append(raw_tok)
    _check_no_inline_eval(cleaned, err_cls=err_cls)
    arg0_slash = cleaned[0].replace("\\", "/")
    if "/" not in arg0_slash:
        stem0 = _binary_stem_key(cleaned[0])
        if not _PY_BIN_RE.match(cleaned[0]) and stem0 not in _ALLOWED_EXTERNAL_VERIFIER_STEMS:
            raise err_cls(
                f"external verifier binary {cleaned[0]!r} is not in allowlisted test runners"
            )
    canonical_json = json.dumps(cleaned, ensure_ascii=False, separators=(",", ":"))
    if len(canonical_json) > _MAX_VERIFY_CMD_JSON_LEN:
        raise err_cls(f"serialized verify_cmd_json exceeds {_MAX_VERIFY_CMD_JSON_LEN} characters")
    return cleaned


def _resolve_external_executable(raw_arg0: str) -> tuple[str, str]:
    """Verify external `argv[0]` identity against `sys.executable` or canonical `PATH` allowlist."""
    cand = Path(raw_arg0)
    bname = PurePosixPath(raw_arg0.replace("\\", "/")).name
    stem = _binary_stem_key(bname)
    is_py = bool(_PY_BIN_RE.match(bname))
    if not is_py and stem not in _ALLOWED_EXTERNAL_VERIFIER_STEMS:
        raise SkillCompilationError(
            f"external binary {bname!r} is not an allowlisted test/verification runner; "
            "use an allowlisted runner or a repository-relative script"
        )

    if cand.is_absolute():
        try:
            resolved_cand = cand.resolve(strict=True)
        except OSError as exc:
            raise SkillCompilationError(f"executable {raw_arg0!r} does not exist: {exc}") from exc
        allowed_resolved: set[Path] = set()
        if is_py:
            try:
                allowed_resolved.add(Path(sys.executable).resolve(strict=True))
            except OSError:
                pass
            for py_alias in (bname, "python3", "python"):
                w = shutil.which(py_alias)
                if w:
                    try:
                        allowed_resolved.add(Path(w).resolve(strict=True))
                    except OSError:
                        pass
        else:
            w = shutil.which(bname) or shutil.which(stem)
            if w:
                try:
                    allowed_resolved.add(Path(w).resolve(strict=True))
                except OSError:
                    pass
        if resolved_cand not in allowed_resolved:
            raise SkillCompilationError(
                f"external executable {raw_arg0!r} does not match active Python interpreter or canonical PATH binary"
            )
        return str(resolved_cand), ("python3" if is_py else stem)

    # Bare binary name without directory separators
    if is_py:
        w = shutil.which(raw_arg0)
        exec_bin = str(Path(w).resolve()) if w else sys.executable
        return exec_bin, "python3"
    w = shutil.which(raw_arg0) or shutil.which(stem)
    if not w:
        raise SkillCompilationError(f"verifier binary {raw_arg0!r} not found on PATH")
    return str(Path(w).resolve()), stem


def parse_and_normalize_check_cmd(
    check_cmd: str | Sequence[str],
    *,
    repo_dir: Path,
) -> tuple[list[str], list[str], str]:
    """Parse `check_cmd` for `shell=False` execution and produce portable host-path-free `verify_cmd_json`."""
    if isinstance(check_cmd, str):
        raw_str = check_cmd.strip()
        if not raw_str:
            raise SkillCompilationError("check_cmd cannot be empty")
        if "\x00" in raw_str or "\n" in raw_str or "\r" in raw_str:
            raise SkillCompilationError("check_cmd must be a single-line command without NUL bytes")
        tokens = (
            review._split_windows_cmd(raw_str)
            if os.name == "nt"
            else shlex.split(raw_str, posix=True)
        )
        if not tokens:
            raise SkillCompilationError("check_cmd cannot be empty")
        raw_argv: list[str] = []
        for idx, t in enumerate(tokens):
            if not isinstance(t, str) or not t.strip():
                raise SkillCompilationError(f"check_cmd[{idx}] cannot be empty or whitespace-only")
            raw_argv.append(t)
    elif isinstance(check_cmd, (list, tuple)):
        raw_argv = []
        for idx, item in enumerate(check_cmd):
            if not isinstance(item, str) or not item.strip():
                raise SkillCompilationError(f"check_cmd[{idx}] must be a non-empty string")
            raw_argv.append(item)
    else:
        raise SkillCompilationError("check_cmd must be a command string or argv list")

    if not (1 <= len(raw_argv) <= 32):
        raise SkillCompilationError("check_cmd must resolve to 1..32 arguments")

    for idx, tok in enumerate(raw_argv):
        if len(tok) > 1024 or "\x00" in tok or any(
            unicodedata.category(c) in ("Cc", "Cf") for c in tok
        ):
            raise SkillCompilationError(f"check_cmd[{idx}] contains control characters or exceeds length limit")
        if skills_export._has_secret_material(tok):
            raise SkillCompilationError(f"check_cmd[{idx}] contains secret material")

    _check_no_inline_eval(raw_argv, err_cls=SkillCompilationError)

    resolved_repo = repo_dir.resolve()
    repo_roots = [str(repo_dir), str(resolved_repo)]
    exec_argv: list[str] = []
    portable_argv: list[str] = []
    for idx, tok in enumerate(raw_argv):
        cand_path = Path(tok)
        matched = store._match_root_prefix(cand_path, repo_roots) if cand_path.is_absolute() else None
        if matched is not None:
            _, rem = matched
            if not rem:
                raise SkillCompilationError(f"check_cmd[{idx}] cannot be the repository directory itself")
            rel_posix = "/".join(rem)
            if idx == 0:
                in_repo = resolved_repo / rel_posix
                if store._is_reparse_or_symlink(in_repo) or not in_repo.is_file():
                    raise SkillCompilationError(f"in-repository executable {rel_posix!r} must be a real file")
            exec_argv.append(str(resolved_repo / rel_posix))
            # Keep repository executables distinct from same-named external runners.
            portable_argv.append(f"./{rel_posix}" if idx == 0 and "/" not in rel_posix else rel_posix)
        elif idx == 0:
            if not cand_path.is_absolute() and ("/" in tok or "\\" in tok):
                norm_rel = tok.replace("\\", "/")
                pp = PurePosixPath(norm_rel)
                if ".." in pp.parts:
                    raise SkillCompilationError("check_cmd[0] must not contain '..' traversal")
                rel_posix = pp.as_posix()
                if not rel_posix:
                    raise SkillCompilationError("check_cmd[0] relative script path is invalid")
                in_repo = resolved_repo / rel_posix
                if store._is_reparse_or_symlink(in_repo) or not in_repo.is_file():
                    raise SkillCompilationError(f"in-repository executable {rel_posix!r} must be a real file")
                exec_argv.append(str(in_repo))
                portable_argv.append(f"./{rel_posix}" if "/" not in rel_posix else rel_posix)
            else:
                ext_exec, ext_port = _resolve_external_executable(tok)
                exec_argv.append(ext_exec)
                portable_argv.append(ext_port)
        else:
            if cand_path.is_absolute():
                raise SkillCompilationError(
                    f"check_cmd[{idx}] points outside repository root; verification arguments must be repo-relative"
                )
            norm_arg = tok.replace("\\", "/")
            if ".." in PurePosixPath(norm_arg).parts:
                raise SkillCompilationError(f"check_cmd[{idx}] must not contain '..' path traversal")
            exec_argv.append(tok)
            portable_argv.append(tok)

    portable_argv = validate_portable_verify_argv(portable_argv, err_cls=SkillCompilationError)
    canonical_json = json.dumps(portable_argv, ensure_ascii=False, separators=(",", ":"))
    return exec_argv, portable_argv, canonical_json


def _resolve_and_bind_check_cmd(
    check_cmd: str | Sequence[str] | None,
    *,
    entry: Mapping[str, object],
    repo_dir: Path,
) -> tuple[list[str], list[str], str]:
    payload = entry.get("payload") if isinstance(entry.get("payload"), Mapping) else {}
    verif_spec = str((payload or {}).get("verification") or "").strip()
    if not verif_spec:
        raise SkillCompilationError("procedure is missing payload.verification specification")

    declared = _VERIFICATION_PREFIX_RE.sub("", verif_spec).strip()
    exec_argv, expected, canonical = parse_and_normalize_check_cmd(declared, repo_dir=repo_dir)
    if expected[0] == "python3" and not any(not arg.startswith("-") for arg in expected[1:]):
        raise SkillCompilationError("check_cmd lacks a concrete Python verification target")
    if check_cmd is None:
        return exec_argv, expected, canonical

    exec_argv, actual, canonical = parse_and_normalize_check_cmd(check_cmd, repo_dir=repo_dir)
    if actual != expected:
        raise SkillCompilationError(
            "check_cmd must match the complete normalized procedure payload.verification command"
        )
    return exec_argv, actual, canonical


def validate_imported_skill_receipt(rec: dict) -> dict:
    """Validate one `skill_receipt` JSONL record during `store.import_store`."""
    rid = rec.get("receipt_id")
    if not isinstance(rid, str) or not _RECEIPT_ID_RE.match(rid):
        raise ES.EntryValidationError(f"invalid skill_receipt.receipt_id: {rid!r}")
    eid = rec.get("entry_id")
    if not isinstance(eid, str) or not ES._ENTRY_ID_RE.match(eid):
        raise ES.EntryValidationError(f"invalid skill_receipt.entry_id: {eid!r}")
    proj = _clean_meta_identifier(
        rec.get("project"),
        field="skill_receipt.project",
        max_len=128,
        err_cls=ES.EntryValidationError,
    )
    cand_sha = rec.get("candidate_sha256")
    if not isinstance(cand_sha, str) or not _SHA256_LC_RE.match(cand_sha):
        raise ES.EntryValidationError("invalid skill_receipt.candidate_sha256")
    task_id = _clean_meta_identifier(
        rec.get("task_id"),
        field="skill_receipt.task_id",
        max_len=128,
        err_cls=ES.EntryValidationError,
    )
    episode_root = _clean_meta_identifier(
        rec.get("episode_root"),
        field="skill_receipt.episode_root",
        max_len=128,
        err_cls=ES.EntryValidationError,
    )
    expected_rid = compute_receipt_id(eid, cand_sha, task_id, episode_root)
    if rid != expected_rid:
        raise ES.EntryValidationError(
            f"skill_receipt.receipt_id mismatch for {rid!r}: expected {expected_rid!r}"
        )

    raw_rev = rec.get("grounding_rev")
    if (
        isinstance(raw_rev, bool)
        or not isinstance(raw_rev, int)
        or raw_rev < 1
        or raw_rev > store._SQLITE_MAX_INT64
    ):
        raise ES.EntryValidationError(f"invalid skill_receipt.grounding_rev: {raw_rev!r}")

    ws_hash = rec.get("workspace_tree_hash")
    if not isinstance(ws_hash, str) or not _SHA256_LC_RE.match(ws_hash):
        raise ES.EntryValidationError("invalid skill_receipt.workspace_tree_hash")

    # Earlier exports remain readable, but an unbound receipt cannot verify under MAC v2.
    witness_sha = rec.get("witness_sha256", "")
    if not isinstance(witness_sha, str) or (witness_sha and not _SHA256_LC_RE.fullmatch(witness_sha)):
        raise ES.EntryValidationError("invalid skill_receipt.witness_sha256")

    raw_cmd_json = rec.get("verify_cmd_json")
    if not isinstance(raw_cmd_json, str) or len(raw_cmd_json) > _MAX_VERIFY_CMD_JSON_LEN:
        raise ES.EntryValidationError("invalid skill_receipt.verify_cmd_json")
    try:
        decoded_cmd = json.loads(raw_cmd_json)
    except json.JSONDecodeError as exc:
        raise ES.EntryValidationError("malformed skill_receipt.verify_cmd_json") from exc
    valid_argv = validate_portable_verify_argv(decoded_cmd, err_cls=ES.EntryValidationError)
    canonical_cmd_json = json.dumps(valid_argv, ensure_ascii=False, separators=(",", ":"))
    if raw_cmd_json != canonical_cmd_json:
        raise ES.EntryValidationError("non-canonical skill_receipt.verify_cmd_json")

    raw_exit = rec.get("exit_code")
    if isinstance(raw_exit, bool) or not isinstance(raw_exit, int) or not (-255 <= raw_exit <= 255):
        raise ES.EntryValidationError(f"invalid skill_receipt.exit_code: {raw_exit!r}")

    raw_tm = rec.get("taint_mask", 0)
    if isinstance(raw_tm, bool) or not isinstance(raw_tm, int) or raw_tm < 0 or raw_tm > store.ALL_TAINT_BITS:
        raise ES.EntryValidationError(f"invalid skill_receipt.taint_mask: {raw_tm!r}")

    vkind = rec.get("verifier_kind", "cli_runner")
    if vkind not in VALID_VERIFIER_KINDS:
        raise ES.EntryValidationError(f"invalid skill_receipt.verifier_kind: {vkind!r}")

    raw_mac = rec.get("attestation_mac", "")
    if raw_mac is None:
        raw_mac = ""
    if not isinstance(raw_mac, str) or (raw_mac != "" and not _SHA256_LC_RE.match(raw_mac)):
        raise ES.EntryValidationError("invalid skill_receipt.attestation_mac")

    recorded_at = ES.normalize_utc(rec.get("recorded_at", ""))
    return {
        "receipt_id": rid,
        "entry_id": eid,
        "project": proj,
        "candidate_sha256": cand_sha,
        "task_id": task_id,
        "episode_root": episode_root,
        "grounding_rev": raw_rev,
        "workspace_tree_hash": ws_hash,
        "witness_sha256": witness_sha,
        "verify_cmd_json": canonical_cmd_json,
        "exit_code": raw_exit,
        "taint_mask": raw_tm,
        "verifier_kind": vkind,
        "recorded_at": recorded_at,
        "attestation_mac": raw_mac,
    }


def _hash_symlink_target(path: Path) -> str:
    try:
        link_target = os.readlink(path)
    except OSError:
        link_target = ""
    return hashlib.sha256(link_target.encode("utf-8", errors="surrogateescape")).hexdigest()


def compute_workspace_tree_hash(repo_dir: Path, anchors: Sequence[dict] = ()) -> str:
    """Compute a full-tree deterministic streaming SHA-256 over anchored targets + all non-ephemeral files/symlinks."""
    h = hashlib.sha256()
    seen_rels: set[str] = set()
    for anc in sorted(anchors, key=lambda a: (a.get("rel_path") or "", a.get("anchor_kind") or "")):
        rel = str(anc.get("rel_path") or "").strip()
        if not rel or rel in seen_rels:
            continue
        seen_rels.add(rel)
        target = repo_dir / rel
        if store._is_reparse_or_symlink(target):
            h.update(f"A:SYMLINK:{rel}:{_hash_symlink_target(target)}\n".encode("utf-8"))
        elif target.is_file():
            st, blob_sha, file_sha = ANC.hash_file_blob_stream(target)
            h.update(f"A:{st}:{rel}:{blob_sha}:{file_sha}\n".encode("utf-8"))
        elif target.exists():
            h.update(f"A:DIR:{rel}\n".encode("utf-8"))
        else:
            h.update(f"A:MISSING:{rel}\n".encode("utf-8"))

    tree_records: list[tuple[str, str, str]] = []
    for cur_root, dirnames, filenames in os.walk(repo_dir, followlinks=False):
        cur_path = Path(cur_root)
        next_dirs: list[str] = []
        for d in sorted(dirnames):
            if d in _EPHEMERAL_WORKSPACE_DIRS:
                continue
            dpath = cur_path / d
            if store._is_reparse_or_symlink(dpath):
                try:
                    rel_d = dpath.relative_to(repo_dir).as_posix()
                    tree_records.append((rel_d, "SYMLINK_DIR", _hash_symlink_target(dpath)))
                except OSError:
                    pass
                continue
            next_dirs.append(d)
        dirnames[:] = next_dirs

        for fname in sorted(filenames):
            if fname.endswith(_EPHEMERAL_SUFFIXES):
                continue
            fpath = cur_path / fname
            try:
                rel_posix = fpath.relative_to(repo_dir).as_posix()
            except OSError:
                continue
            if store._is_reparse_or_symlink(fpath):
                tree_records.append((rel_posix, "SYMLINK_FILE", _hash_symlink_target(fpath)))
                continue
            st_code, _, f_sha = ANC.hash_file_blob_stream(fpath)
            if st_code == "ok":
                tree_records.append((rel_posix, "FILE", f_sha))
            else:
                tree_records.append((rel_posix, f"ERR:{st_code}", ""))

    tree_records.sort(key=lambda item: (item[0], item[1]))
    for rel_p, kind_tag, digest in tree_records:
        h.update(f"T:{kind_tag}:{rel_p}:{digest}\n".encode("utf-8"))
    return h.hexdigest()


class _Witness(NamedTuple):
    project: str
    task: str
    session: str
    body_sha: str
    witness_sha256: str

    def matches(self, project: str, task_id: str) -> bool:
        return bool(project and self.project == project and (not self.task or self.task == task_id))


def _load_transcript_witnesses_ro(
    data_root: Path | None,
    roots: set[str],
) -> dict[str, _Witness]:
    """Resolve only requested roots. A receipt cannot identify an ambiguous session or episode."""
    if data_root is None or not roots or not store.db_path(data_root).is_file():
        return {}
    tdb = transcripts.transcripts_db_path(data_root)
    if not tdb.is_file():
        return {}

    witnesses: dict[str, _Witness] = {}
    seen: set[str] = set()
    con = None
    try:
        blocked = {sid for _, sid in transcripts.quarantined_sessions_ro(data_root)}
        con = store._connect_ro(tdb)
        with store._ro_snapshot(con):
            queries = []
            if store._has_table_ro(con, "episodes"):
                queries.append(
                    "SELECT episode_id, agent, session_id, project, task_id, boundary_kind, summary, raw_body "
                    "FROM episodes WHERE episode_id IN "
                )
            if store._has_table_ro(con, "sessions"):
                queries.append(
                    "SELECT agent, session_id, project, title, user_body, assistant_body "
                    "FROM sessions WHERE session_id IN "
                )
            keys = sorted(roots)
            for off in range(0, len(keys), 450):
                batch = keys[off : off + 450]
                placeholders = "(" + ",".join("?" for _ in batch) + ")"
                for query in queries:
                    for row in con.execute(query + placeholders, batch):
                        source = dict(row)
                        sid = source["session_id"]
                        root = source.get("episode_id", sid)
                        if root in seen:
                            witnesses.pop(root, None)
                            continue
                        seen.add(root)
                        if not sid or sid.startswith("fold:") or sid in blocked or root in blocked:
                            continue
                        # Stored episode hashes include the task id, and transcript hashes include
                        # the title. Neither label establishes independent evidence.
                        text = source.get("raw_body")
                        if text is None:
                            text = source["user_body"] + " " + source["assistant_body"]
                        body = " ".join(text.split())
                        if not body:
                            continue
                        witnesses[root] = _Witness(
                            source["project"],
                            source.get("task_id", ""),
                            sid,
                            hashlib.sha256(body.encode("utf-8")).hexdigest(),
                            compute_witness_sha256(source),
                        )
    except sqlite3.DatabaseError:
        return {}
    finally:
        if con is not None:
            con.close()
    return witnesses


def _hopcroft_karp_matching(
    tasks: Sequence[str],
    witnesses: Sequence[str],
    adj_idx: Sequence[Sequence[int]],
) -> list[int]:
    """Iterative (zero-recursion) Hopcroft-Karp maximum bipartite matching returning `pair_u` (`len(tasks)`)."""
    n_left = len(tasks)
    n_right = len(witnesses)
    pair_u = [-1] * n_left
    pair_v = [-1] * n_right
    dist = [-1] * n_left

    while True:
        q: deque[int] = deque()
        found_augmenting_level = False
        for u in range(n_left):
            if pair_u[u] == -1:
                dist[u] = 0
                q.append(u)
            else:
                dist[u] = -1

        while q:
            u = q.popleft()
            for v in adj_idx[u]:
                pu = pair_v[v]
                if pu == -1:
                    found_augmenting_level = True
                elif dist[pu] == -1:
                    dist[pu] = dist[u] + 1
                    q.append(pu)

        if not found_augmenting_level:
            break

        ptr = [0] * n_left
        for start_u in range(n_left):
            if pair_u[start_u] != -1:
                continue
            stack_u: list[int] = [start_u]
            stack_v: list[int] = []
            while stack_u:
                u = stack_u[-1]
                neighbors = adj_idx[u]
                augmented = False
                advanced = False
                while ptr[u] < len(neighbors):
                    v = neighbors[ptr[u]]
                    ptr[u] += 1
                    pu = pair_v[v]
                    if pu == -1:
                        stack_v.append(v)
                        for k in range(len(stack_u)):
                            lu = stack_u[k]
                            rv = stack_v[k]
                            pair_u[lu] = rv
                            pair_v[rv] = lu
                            dist[lu] = -1
                        stack_u.clear()
                        stack_v.clear()
                        augmented = True
                        break
                    if dist[pu] == dist[u] + 1:
                        stack_v.append(v)
                        stack_u.append(pu)
                        advanced = True
                        break
                if not augmented and not advanced:
                    dist[u] = -1
                    stack_u.pop()
                    if stack_v:
                        stack_v.pop()

    return pair_u


def max_disjoint_corroborations(
    receipts: Sequence[dict],
    *,
    candidate_sha256: str,
    grounding_rev: int,
    runner_key: bytes | None = None,
    require_attestation: bool = False,
    data_root: Path | str | None = None,
    preferred_ws_hash: str | None = None,
    expected_cmd_json: str | None = None,
) -> dict:
    """Exact iterative Hopcroft-Karp matching over disjoint `(task_id, verified_witness)` attested clean receipts."""
    resolved_root = Path(data_root) if data_root is not None else None

    raw_eligible: list[dict] = []
    for r in receipts:
        if (
            int(r.get("exit_code", -1)) != 0
            or int(r.get("taint_mask", 1)) != store.TAINT_CLEAN
            or r.get("candidate_sha256") != candidate_sha256
            or (expected_cmd_json is not None and r.get("verify_cmd_json") != expected_cmd_json)
            or int(r.get("grounding_rev") or 0) != int(grounding_rev)
        ):
            continue
        if require_attestation and not verify_receipt_mac_with_key(runner_key, r):
            continue
        raw_eligible.append(dict(r))

    raw_eligible.sort(key=lambda r: (r.get("recorded_at") or "", r.get("receipt_id") or ""))

    # Distinct tasks also need independent source material. Group both aliases of
    # one session and duplicate content across sessions before matching.
    witnesses = _load_transcript_witnesses_ro(resolved_root, {r["episode_root"] for r in raw_eligible})
    groups: dict[str, str] = {}

    def group(key: str) -> str:
        groups.setdefault(key, key)
        while key != groups[key]:
            groups[key] = groups[groups[key]]
            key = groups[key]
        return key

    eligible: list[tuple[dict, str]] = []
    for r in raw_eligible:
        witness = witnesses.get(r["episode_root"])
        if witness is None or not witness.matches(r.get("project", ""), r["task_id"]):
            continue
        if witness.witness_sha256 != r.get("witness_sha256"):
            continue
        session_key = "session:" + witness.session
        groups[group("body:" + witness.body_sha)] = group(session_key)
        eligible.append((r, session_key))

    edge_receipt: dict[tuple[str, str], dict] = {}
    adj_names: dict[str, list[str]] = {}
    witness_has_preferred: set[str] = set()
    for r, session_key in eligible:
        w_key = group(session_key)
        t_id = str(r["task_id"])
        is_pref = bool(preferred_ws_hash and r.get("workspace_tree_hash") == preferred_ws_hash)
        if is_pref:
            witness_has_preferred.add(w_key)
        existing = edge_receipt.get((t_id, w_key))
        if existing is None:
            edge_receipt[(t_id, w_key)] = r
            adj_names.setdefault(t_id, []).append(w_key)
        elif is_pref and existing.get("workspace_tree_hash") != preferred_ws_hash:
            edge_receipt[(t_id, w_key)] = r

    tasks = sorted(
        adj_names.keys(),
        key=lambda t: (
            0
            if any(
                preferred_ws_hash
                and edge_receipt[(t, w)].get("workspace_tree_hash") == preferred_ws_hash
                for w in adj_names[t]
            )
            else 1,
            t,
        ),
    )
    all_witnesses = sorted(
        {w for w_list in adj_names.values() for w in w_list},
        key=lambda w: (0 if w in witness_has_preferred else 1, w),
    )
    w_to_idx = {w: idx for idx, w in enumerate(all_witnesses)}
    adj_idx: list[list[int]] = []
    for t_id in tasks:
        uniq_ws = list(dict.fromkeys(adj_names[t_id]))
        uniq_ws.sort(
            key=lambda w: (
                0
                if (
                    preferred_ws_hash
                    and edge_receipt[(t_id, w)].get("workspace_tree_hash") == preferred_ws_hash
                )
                else 1,
                w_to_idx[w],
            )
        )
        adj_idx.append([w_to_idx[w] for w in uniq_ws])

    pair_u = _hopcroft_karp_matching(tasks, all_witnesses, adj_idx)
    matched_receipts = [
        edge_receipt[(tasks[u_idx], all_witnesses[v_idx])]
        for u_idx, v_idx in enumerate(pair_u)
        if v_idx != -1
    ]
    matched_receipts.sort(key=lambda r: (r.get("recorded_at") or "", r.get("receipt_id") or ""))
    return {
        "count": len(matched_receipts),
        "eligible_total": len(eligible),
        "matched_receipts": matched_receipts,
    }


def evaluate_entry_ifc(root: Path | str | None, entry_id: str) -> dict:
    """Read-only evaluation of an entry's intrinsic, lineage, and effective IFC taint."""
    if not isinstance(entry_id, str) or not ES._ENTRY_ID_RE.match(entry_id.strip()):
        raise SkillCompilationError(f"invalid entry id: {entry_id!r}")
    eid = entry_id.strip()
    data_root = Path(root or store.default_data_root())
    db = store.db_path(data_root)
    if not db.is_file():
        raise SkillCompilationError(f"entries.db not found under {data_root}")
    con = store._connect_ro(db)
    try:
        with store._ro_snapshot(con):
            return store.evaluate_entry_ifc_ro(con, eid)
    finally:
        con.close()


def _fetch_receipts_in_tx_ro(con, entry_id: str) -> list[dict]:
    if not store._has_table_ro(con, "skill_receipts"):
        return []
    attestation_cols = store._receipt_attestation_columns(con)
    rows = con.execute(
        "SELECT receipt_id, entry_id, project, candidate_sha256, task_id, episode_root, "
        "grounding_rev, workspace_tree_hash, verify_cmd_json, exit_code, taint_mask, "
        f"verifier_kind, recorded_at{attestation_cols} FROM skill_receipts "
        "WHERE entry_id = ? ORDER BY recorded_at ASC, receipt_id ASC",
        (entry_id,),
    ).fetchall()
    return [dict(r) for r in rows]


def list_skill_receipts_ro(root: Path | str | None, entry_id: str) -> list[dict]:
    """Read-only listing of runner-attested `skill_receipts` for `entry_id`."""
    if not isinstance(entry_id, str) or not ES._ENTRY_ID_RE.match(entry_id.strip()):
        raise SkillCompilationError(f"invalid entry id: {entry_id!r}")
    eid = entry_id.strip()
    data_root = Path(root or store.default_data_root())
    db = store.db_path(data_root)
    if not db.is_file():
        return []
    con = store._connect_ro(db)
    try:
        with store._ro_snapshot(con):
            return _fetch_receipts_in_tx_ro(con, eid)
    finally:
        con.close()


def _require_content_binding_anchors(anchors: Sequence[dict], entry_id: str) -> None:
    if not anchors:
        raise SkillCompilationError(f"procedure {entry_id} has no active structural/file anchors")
    if not any(a.get("anchor_kind") in CONTENT_BINDING_ANCHOR_KINDS for a in anchors):
        raise SkillCompilationError(
            f"procedure {entry_id} requires >= 1 content-binding anchor "
            "(symbol_ast, config_key, symbol_sig, or file_blob; path_exists alone is insufficient)"
        )


def _resolve_verified_repo_dir(proj_roots: Sequence[str], anchors: Sequence[dict], project: str) -> Path:
    if not proj_roots:
        raise SkillCompilationError(f"project {project!r} has no registered repository root")
    raw_repo = (anchors[0].get("repo_root") if anchors else "") or proj_roots[0]
    cand = Path(raw_repo)
    if not cand.is_absolute() or store._is_unc_or_traversal_path(str(cand)):
        raise SkillCompilationError(f"invalid repository root for project {project!r}")
    if store._match_root_prefix(cand, list(proj_roots)) is None:
        raise SkillCompilationError(f"anchor repository root does not belong to project {project!r}")
    if store._is_reparse_or_symlink(cand) or not cand.is_dir():
        raise SkillCompilationError(f"project repository root must be a real non-symlink directory: {cand}")
    resolved = cand.resolve(strict=True)
    if store._is_reparse_or_symlink(resolved) or not resolved.is_dir():
        raise SkillCompilationError(f"resolved repository root is invalid: {resolved}")
    return resolved


def _copy_readonly_workspace_snapshot(repo_dir: Path, snap_repo: Path) -> None:
    snap_repo.mkdir(parents=True, exist_ok=True)
    for cur_root, dirnames, filenames in os.walk(repo_dir, followlinks=False):
        cur_path = Path(cur_root)
        rel_dir = cur_path.relative_to(repo_dir)
        dst_dir = snap_repo / rel_dir
        dst_dir.mkdir(parents=True, exist_ok=True)

        next_dirs: list[str] = []
        for d in sorted(dirnames):
            if d in _EPHEMERAL_WORKSPACE_DIRS:
                continue
            dpath = cur_path / d
            if store._is_reparse_or_symlink(dpath):
                link_target = os.readlink(dpath)
                if not Path(link_target).is_absolute() and ".." not in PurePosixPath(link_target.replace("\\", "/")).parts:
                    os.symlink(link_target, dst_dir / d)
                continue
            next_dirs.append(d)
        dirnames[:] = next_dirs

        for fname in sorted(filenames):
            if fname.endswith(_EPHEMERAL_SUFFIXES):
                continue
            src_file = cur_path / fname
            dst_file = dst_dir / fname
            if store._is_reparse_or_symlink(src_file):
                link_target = os.readlink(src_file)
                if not Path(link_target).is_absolute() and ".." not in PurePosixPath(link_target.replace("\\", "/")).parts:
                    os.symlink(link_target, dst_file)
                continue
            if src_file.is_file():
                shutil.copy2(src_file, dst_file)


def _set_tree_readonly(snap_repo: Path) -> None:
    if os.name == "nt":
        return
    # Bottom-up so child files/dirs are locked before their parent directory becomes 0o555.
    for cur_root, dirnames, filenames in os.walk(snap_repo, topdown=False, followlinks=False):
        cur_path = Path(cur_root)
        for fname in filenames:
            fpath = cur_path / fname
            if store._is_reparse_or_symlink(fpath):
                continue
            try:
                mode = fpath.stat().st_mode
                ro_mode = 0o555 if (mode & 0o111) else 0o444
                os.chmod(fpath, ro_mode)
            except OSError:
                pass
        for d in dirnames:
            dpath = cur_path / d
            if not store._is_reparse_or_symlink(dpath):
                try:
                    os.chmod(dpath, 0o555)
                except OSError:
                    pass
    try:
        os.chmod(snap_repo, 0o555)
    except OSError:
        pass


def _restore_tree_writable_for_cleanup(snap_repo: Path) -> None:
    if os.name == "nt" or not snap_repo.exists():
        return
    try:
        os.chmod(snap_repo, 0o700)
    except OSError:
        pass
    for cur_root, dirnames, filenames in os.walk(snap_repo, topdown=True, followlinks=False):
        cur_path = Path(cur_root)
        for d in dirnames:
            dpath = cur_path / d
            if not store._is_reparse_or_symlink(dpath):
                try:
                    os.chmod(dpath, 0o700)
                except OSError:
                    pass
        for fname in filenames:
            fpath = cur_path / fname
            if not store._is_reparse_or_symlink(fpath):
                try:
                    os.chmod(fpath, 0o600)
                except OSError:
                    pass


def _build_scrubbed_verifier_env(scratch_dir: Path) -> dict[str, str]:
    sdir = str(scratch_dir)
    clean_env: dict[str, str] = {
        "PATH": os.environ.get("PATH", os.defpath),
        "HOME": sdir,
        "USERPROFILE": sdir,
        "XDG_CACHE_HOME": sdir,
        "XDG_CONFIG_HOME": sdir,
        "XDG_DATA_HOME": sdir,
        "TMPDIR": sdir,
        "TEMP": sdir,
        "TMP": sdir,
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONNOUSERSITE": "1",
        "PYTHONIOENCODING": "utf-8",
    }
    if os.name == "nt":
        for win_key in ("SYSTEMROOT", "COMSPEC", "PATHEXT", "WINDIR"):
            val = os.environ.get(win_key)
            if val:
                clean_env[win_key] = val
    return clean_env


def _run_in_isolated_readonly_snapshot(
    exec_argv: Sequence[str],
    *,
    portable_argv: Sequence[str],
    repo_dir: Path,
    anchors: Sequence[dict],
    pre_ws_hash: str,
    timeout_sec: int,
) -> tuple[int, bool, str, str, str]:
    """Execute `exec_argv` inside an isolated read-only snapshot copy with scrubbed `env`."""
    resolved_repo = repo_dir.resolve()
    repo_roots = [str(repo_dir), str(resolved_repo)]
    with tempfile.TemporaryDirectory(prefix="lyd-verify-snap-") as tmp_base:
        base_path = Path(tmp_base)
        snap_repo = base_path / "repo"
        scratch_dir = base_path / "scratch"
        scratch_dir.mkdir(parents=True, exist_ok=True)
        try:
            _copy_readonly_workspace_snapshot(resolved_repo, snap_repo)
            snap_pre_hash = compute_workspace_tree_hash(snap_repo, anchors)

            snap_argv: list[str] = []
            for tok in exec_argv:
                cpath = Path(tok)
                matched = store._match_root_prefix(cpath, repo_roots) if cpath.is_absolute() else None
                if matched is not None:
                    _, rem = matched
                    snap_argv.append(str(snap_repo / "/".join(rem)) if rem else str(snap_repo))
                else:
                    snap_argv.append(tok)

            _set_tree_readonly(snap_repo)
            clean_env = _build_scrubbed_verifier_env(scratch_dir)

            timed_out = False
            try:
                proc = subprocess.run(
                    snap_argv,
                    cwd=str(snap_repo),
                    env=clean_env,
                    shell=False,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=timeout_sec,
                )
                exit_code = max(-255, min(255, int(proc.returncode)))
                stdout_tail = (proc.stdout or "").strip()[-400:]
                stderr_tail = (proc.stderr or "").strip()[-400:]
            except subprocess.TimeoutExpired as exc:
                timed_out = True
                exit_code = 124
                stdout_tail = ""
                stderr_tail = f"verification command timed out after {timeout_sec}s: {exc}"
            except OSError as exc:
                raise SkillCompilationError(f"failed to execute check_cmd {list(portable_argv)!r}: {exc}") from exc

            snap_post_hash = compute_workspace_tree_hash(snap_repo, anchors)
            live_post_hash = compute_workspace_tree_hash(resolved_repo, anchors)
            if snap_post_hash != snap_pre_hash or live_post_hash != pre_ws_hash:
                raise SkillCompilationError(
                    "verification command mutated workspace source/config files during execution; refusing to mint receipt"
                )
            if exit_code != 0 and ("PermissionError" in stderr_tail or "Read-only file system" in stderr_tail):
                raise SkillCompilationError(
                    "verification command attempted to mutate read-only workspace snapshot; refusing to mint receipt"
                )
            return exit_code, timed_out, stdout_tail, stderr_tail, pre_ws_hash
        finally:
            _restore_tree_writable_for_cleanup(snap_repo)


def verify_procedure_execution(
    root: Path | str | None,
    entry_id: str,
    *,
    task_id: str,
    episode_root: str,
    check_cmd: str | Sequence[str] | None = None,
    timeout_sec: int = 60,
    verifier_kind: str = "cli_runner",
    now: str | None = None,
) -> dict:
    """Runner/CLI-only (`shell=False`) isolated read-only snapshot verifier that mints an HMAC-attested `skill_receipt`."""
    if not isinstance(entry_id, str) or not ES._ENTRY_ID_RE.match(entry_id.strip()):
        raise SkillCompilationError(f"invalid entry id: {entry_id!r}")
    eid = entry_id.strip()
    clean_task_id = _clean_meta_identifier(task_id, field="task_id", max_len=128)
    clean_ep_root = _clean_meta_identifier(episode_root, field="episode_root", max_len=128)
    if verifier_kind not in VALID_VERIFIER_KINDS:
        raise SkillCompilationError(f"invalid verifier_kind: {verifier_kind!r}")
    if isinstance(timeout_sec, bool) or not isinstance(timeout_sec, int) or not (1 <= timeout_sec <= 600):
        raise SkillCompilationError("timeout_sec must be an integer between 1 and 600")
    ts_check = ES.normalize_utc(now) if now is not None else None

    data_root = Path(root or store.default_data_root())
    db = store.db_path(data_root)
    if not db.is_file():
        raise SkillCompilationError(f"entries.db not found under {data_root}")

    con_ro = store._connect_ro(db)
    try:
        with store._ro_snapshot(con_ro):
            row = con_ro.execute("SELECT * FROM entries WHERE id = ?", (eid,)).fetchone()
            if row is None:
                raise SkillCompilationError(f"entry not found: {eid!r}")
            entry = store._row_to_entry(con_ro, row)
            if entry["kind"] != "procedure":
                raise SkillCompilationError(f"verify-skill requires kind='procedure' (got {entry['kind']!r})")
            if entry["state"] != "confirmed":
                raise SkillCompilationError(f"verify-skill requires state='confirmed' (got {entry['state']!r})")
            if not entry["project"]:
                raise SkillCompilationError("verify-skill requires a project-scoped anchored procedure")
            if int(entry.get("grounding_rev") or 0) < 1:
                raise SkillCompilationError(f"procedure {eid} has no active structural/file anchors")
            _require_content_binding_anchors(entry["anchors"], eid)

            ifc = store.evaluate_entry_ifc_ro(con_ro, eid)
            if ifc["effective_taint_mask"] != store.TAINT_CLEAN or not ifc["has_clean_witness"]:
                raise SkillCompilationError(
                    f"IFC gate blocked verify-skill on {eid}: taint={','.join(ifc['taint_labels'])}"
                )

            eval_res = invalidation.evaluate_active_entries_ro(
                con_ro,
                project=entry["project"],
                include_global_preferences=False,
                now=ts_check,
            )
            if eid not in eval_res["valid_ids"]:
                reason = eval_res["suppressed"].get(eid) or "drifted"
                raise SkillCompilationError(f"procedure {eid} is currently invalid/drifted ({reason})")

            prow = con_ro.execute(
                "SELECT repo_roots_json FROM projects WHERE project_id = ?",
                (entry["project"],),
            ).fetchone()
            if prow is None:
                raise SkillCompilationError(f"unknown project {entry['project']!r}")
            proj_roots = json.loads(prow["repo_roots_json"])
    finally:
        con_ro.close()

    repo_dir = _resolve_verified_repo_dir(proj_roots, entry["anchors"], entry["project"])
    exec_argv, portable_argv, verify_cmd_json = _resolve_and_bind_check_cmd(
        check_cmd,
        entry=entry,
        repo_dir=repo_dir,
    )
    witness = _load_transcript_witnesses_ro(data_root, {clean_ep_root}).get(clean_ep_root)
    if witness is None or not witness.matches(entry["project"], clean_task_id):
        raise SkillCompilationError(
            "episode_root must resolve to an unambiguous, non-quarantined session or a fold with an explicit session "
            "for the same project and, for folded episodes, the same task"
        )
    pre_cand_sha = compute_procedure_artifact_sha256(entry)
    pre_rev = int(entry["grounding_rev"])
    pre_ws_hash = compute_workspace_tree_hash(repo_dir, entry["anchors"])

    exit_code, timed_out, stdout_tail, stderr_tail, post_ws_hash = _run_in_isolated_readonly_snapshot(
        exec_argv,
        portable_argv=portable_argv,
        repo_dir=repo_dir,
        anchors=entry["anchors"],
        pre_ws_hash=pre_ws_hash,
        timeout_sec=timeout_sec,
    )

    ts_rec = ts_check if ts_check is not None else ES.now_utc()
    receipt_id = compute_receipt_id(eid, pre_cand_sha, clean_task_id, clean_ep_root)

    with store.write_lock(data_root):
        if _load_transcript_witnesses_ro(data_root, {clean_ep_root}).get(clean_ep_root) != witness:
            raise SkillCompilationError("episode witness changed or was quarantined during verification")
        runner_key = get_or_create_runner_key(data_root)
        rcpt_for_mac = {
            "receipt_id": receipt_id,
            "entry_id": eid,
            "project": entry["project"],
            "candidate_sha256": pre_cand_sha,
            "task_id": clean_task_id,
            "episode_root": clean_ep_root,
            "grounding_rev": pre_rev,
            "workspace_tree_hash": post_ws_hash,
            "witness_sha256": witness.witness_sha256,
            "verify_cmd_json": verify_cmd_json,
            "exit_code": exit_code,
            "taint_mask": store.TAINT_CLEAN,
            "verifier_kind": verifier_kind,
        }
        attestation_mac = compute_receipt_mac(runner_key, rcpt_for_mac)

        con = store._connect_rw(db)
        try:
            store._ensure_schema(con)
            con.execute("BEGIN IMMEDIATE")
            live_row = con.execute("SELECT * FROM entries WHERE id = ?", (eid,)).fetchone()
            if live_row is None or live_row["state"] != "confirmed":
                raise SkillCompilationError(f"entry {eid} changed state during verification")
            live_sha = compute_procedure_artifact_sha256(dict(live_row))
            _, live_anchors, live_rev = store._fetch_entry_anchors_ro(con, eid)
            if live_sha != pre_cand_sha or int(live_rev) != pre_rev:
                raise SkillCompilationError(f"entry {eid} content or grounding_rev changed during verification")
            _require_content_binding_anchors(live_anchors, eid)

            live_ifc = store.evaluate_entry_ifc_ro(con, eid)
            if live_ifc["effective_taint_mask"] != store.TAINT_CLEAN or not live_ifc["has_clean_witness"]:
                raise SkillCompilationError(
                    f"entry {eid} became IFC-tainted ({','.join(live_ifc['taint_labels'])}) during verification"
                )
            live_eval = invalidation.evaluate_active_entries_ro(
                con,
                project=live_row["project"],
                include_global_preferences=False,
                now=ts_rec,
            )
            if eid not in live_eval["valid_ids"]:
                reason = live_eval["suppressed"].get(eid) or "drifted"
                raise SkillCompilationError(f"entry {eid} anchors drifted during verification ({reason})")

            existing_rcpt = con.execute(
                "SELECT * FROM skill_receipts WHERE receipt_id = ?",
                (receipt_id,),
            ).fetchone()
            if (
                existing_rcpt is not None
                and int(existing_rcpt["grounding_rev"]) == pre_rev
                and existing_rcpt["workspace_tree_hash"] == post_ws_hash
                and existing_rcpt["witness_sha256"] == witness.witness_sha256
                and existing_rcpt["verify_cmd_json"] == verify_cmd_json
                and int(existing_rcpt["exit_code"]) == exit_code
                and (existing_rcpt["attestation_mac"] or "") == attestation_mac
            ):
                status = "idempotent_replay"
                rec_ts_out = existing_rcpt["recorded_at"]
            else:
                con.execute(
                    "INSERT INTO skill_receipts("
                    "receipt_id, entry_id, project, candidate_sha256, task_id, episode_root, "
                    "grounding_rev, workspace_tree_hash, verify_cmd_json, exit_code, taint_mask, "
                    "verifier_kind, recorded_at, attestation_mac, witness_sha256"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT(entry_id, candidate_sha256, task_id, episode_root) DO UPDATE SET "
                    "grounding_rev = excluded.grounding_rev, "
                    "workspace_tree_hash = excluded.workspace_tree_hash, "
                    "verify_cmd_json = excluded.verify_cmd_json, "
                    "exit_code = excluded.exit_code, "
                    "taint_mask = excluded.taint_mask, "
                    "verifier_kind = excluded.verifier_kind, "
                    "recorded_at = excluded.recorded_at, "
                    "attestation_mac = excluded.attestation_mac, "
                    "witness_sha256 = excluded.witness_sha256",
                    (
                        receipt_id,
                        eid,
                        entry["project"],
                        pre_cand_sha,
                        clean_task_id,
                        clean_ep_root,
                        pre_rev,
                        post_ws_hash,
                        verify_cmd_json,
                        exit_code,
                        store.TAINT_CLEAN,
                        verifier_kind,
                        ts_rec,
                        attestation_mac,
                        witness.witness_sha256,
                    ),
                )
                status = "updated" if existing_rcpt is not None else "recorded"
                rec_ts_out = ts_rec

            all_rcpts = _fetch_receipts_in_tx_ro(con, eid)
            corrob = max_disjoint_corroborations(
                all_rcpts,
                candidate_sha256=pre_cand_sha,
                grounding_rev=pre_rev,
                runner_key=runner_key,
                require_attestation=True,
                data_root=data_root,
                preferred_ws_hash=post_ws_hash,
                expected_cmd_json=verify_cmd_json,
            )
            con.execute("COMMIT")
        except Exception:
            try:
                con.execute("ROLLBACK")
            except Exception:
                pass
            raise
        finally:
            con.close()

    return {
        "status": status,
        "receipt_id": receipt_id,
        "entry_id": eid,
        "project": entry["project"],
        "candidate_sha256": pre_cand_sha,
        "task_id": clean_task_id,
        "episode_root": clean_ep_root,
        "grounding_rev": pre_rev,
        "workspace_tree_hash": post_ws_hash,
        "witness_sha256": witness.witness_sha256,
        "verify_cmd": portable_argv,
        "exit_code": exit_code,
        "passed": exit_code == 0 and not timed_out,
        "timed_out": timed_out,
        "taint_mask": store.TAINT_CLEAN,
        "verifier_kind": verifier_kind,
        "recorded_at": rec_ts_out,
        "attestation_mac": attestation_mac,
        "corroborated_episodes": corrob["count"],
        "stdout_tail": redact.redact(stdout_tail),
        "stderr_tail": redact.redact(stderr_tail),
    }


def _validate_and_apply_slots(entry: dict, slots: Mapping[str, str] | None) -> tuple[dict, list[str]]:
    if not slots:
        return entry, []
    if not isinstance(slots, Mapping):
        raise SkillCompilationError("slots must be a mapping of {slot_name: literal_value}")

    normalized_pairs: list[tuple[str, str]] = []
    seen_literals: set[str] = set()
    for raw_name, raw_val in slots.items():
        if not isinstance(raw_name, str) or not _SLOT_NAME_RE.match(raw_name.strip()):
            raise SkillCompilationError(
                f"invalid slot name {raw_name!r} (expected ^[a-z][a-z0-9_]{{0,31}}$)"
            )
        sname = raw_name.strip()
        if not isinstance(raw_val, str):
            raise SkillCompilationError(f"slot {sname!r} literal value must be a string")
        if "\x00" in raw_val or "\n" in raw_val or "\r" in raw_val or any(
            unicodedata.category(c) in ("Cc", "Cf") for c in raw_val
        ):
            raise SkillCompilationError(f"slot {sname!r} literal value contains control or newline characters")
        lit = raw_val.strip()
        if len(lit) < 2 or len(lit) > 200:
            raise SkillCompilationError(f"slot {sname!r} literal value must be 2..200 characters")
        if skills_export._has_secret_material(lit) or redact.redact(lit) != lit:
            raise SkillCompilationError(f"slot {sname!r} literal value contains secret or host-path material")
        if lit in seen_literals:
            raise SkillCompilationError(f"duplicate slot literal value {lit!r}")
        seen_literals.add(lit)
        normalized_pairs.append((sname, lit))

    payload = dict(entry.get("payload") or {})
    corpus_parts = [
        str(entry.get("text") or ""),
        str(entry.get("why") or ""),
        str(payload.get("trigger") or ""),
        *(str(s) for s in (payload.get("steps") or ())),
        *(str(p) for p in (payload.get("pitfalls") or ())),
        str(payload.get("verification") or ""),
    ]
    combined = "\n".join(corpus_parts)
    for sname, lit in normalized_pairs:
        if lit not in combined:
            raise SkillCompilationError(
                f"slot {sname!r} literal {lit!r} does not appear in procedure text or payload"
            )

    # Replace longest literals first using single-pass regex alternation so `{slot}` tokens never re-substitute.
    ordered = sorted(normalized_pairs, key=lambda kv: (-len(kv[1]), kv[0]))
    repl_by_lit = {lit: "{" + sname + "}" for sname, lit in ordered}
    sname_by_lit = {lit: sname for sname, lit in ordered}
    hit_counts: dict[str, int] = {sname: 0 for sname, _ in normalized_pairs}
    pattern = re.compile("|".join(re.escape(lit) for _, lit in ordered))

    def _sub(text: str) -> str:
        def _repl(m: re.Match[str]) -> str:
            lit = m.group(0)
            hit_counts[sname_by_lit[lit]] += 1
            return repl_by_lit[lit]

        return pattern.sub(_repl, text)

    templated = dict(entry)
    templated["text"] = _sub(str(entry.get("text") or ""))
    templated["why"] = _sub(str(entry.get("why") or ""))
    new_payload = dict(payload)
    new_payload["trigger"] = _sub(str(payload.get("trigger") or ""))
    new_payload["steps"] = [_sub(str(s)) for s in (payload.get("steps") or ())]
    new_payload["pitfalls"] = [_sub(str(p)) for p in (payload.get("pitfalls") or ())]
    new_payload["verification"] = _sub(str(payload.get("verification") or ""))
    templated["payload"] = new_payload

    shadowed = sorted(sname for sname, cnt in hit_counts.items() if cnt == 0)
    if shadowed:
        raise SkillCompilationError(
            f"slot(s) {shadowed!r} produced zero placeholders after longest-first substitution"
        )

    slot_names = sorted(sname for sname, _ in normalized_pairs)
    return templated, slot_names


def _safe_backtick_json(obj: object) -> str:
    return json.dumps(obj, ensure_ascii=False).replace("`", "\\u0060")


def render_compiled_skill_markdown(
    entry: dict,
    *,
    skill_name: str,
    matched_receipts: Sequence[dict],
    min_episodes: int,
    slot_names: Sequence[str],
) -> tuple[str, dict]:
    """Render validated `SKILL.md` enriched with a deterministic M3 Capability Envelope."""
    base_md = skills_export.render_skill_markdown(entry, skill_name=skill_name).rstrip("\n")
    anchors = entry.get("anchors") or []
    allowed_paths = sorted({str(a["rel_path"]) for a in anchors if a.get("rel_path")})
    allowed_cmds: list[list[str]] = []
    seen_cmd_json: set[str] = set()
    for rcpt in matched_receipts:
        cjson = str(rcpt["verify_cmd_json"])
        if cjson not in seen_cmd_json:
            seen_cmd_json.add(cjson)
            allowed_cmds.append(json.loads(cjson))

    receipt_ids = [str(r["receipt_id"]) for r in matched_receipts]
    envelope = {
        "compiled_mode": "slow_corroborated_v1",
        "ifc_taint": "CLEAN",
        "corroborated_episodes": len(matched_receipts),
        "min_episodes_required": int(min_episodes),
        "grounding_rev": int(entry.get("grounding_rev") or 1),
        "allowed_paths": allowed_paths,
        "allowed_verify_cmds": allowed_cmds,
        "template_slots": list(slot_names),
        "receipt_ids": receipt_ids,
    }
    envelope_lines = [
        base_md,
        "- compiled_mode: `slow_corroborated_v1`",
        "- ifc_taint: `CLEAN`",
        f"- corroborated_episodes: `{len(matched_receipts)}` (min_required=`{int(min_episodes)}`)",
        f"- receipt_ids: `{', '.join(receipt_ids)}`",
        f"- capability_allowed_paths: `{_safe_backtick_json(allowed_paths)}`",
        f"- capability_allowed_verify_cmds: `{_safe_backtick_json(allowed_cmds)}`",
        f"- template_slots: `{_safe_backtick_json(list(slot_names))}`",
        "",
    ]
    return "\n".join(envelope_lines), envelope


def _evaluate_compile_snapshot_ro(
    db: Path,
    data_root: Path,
    eid: str,
    *,
    min_episodes: int,
    now: str | None,
) -> tuple[dict, str, int, Path, str, dict, list[str]]:
    runner_key = load_runner_key_ro(data_root)
    con = store._connect_ro(db)
    try:
        with store._ro_snapshot(con):
            row = con.execute("SELECT * FROM entries WHERE id = ?", (eid,)).fetchone()
            if row is None:
                raise SkillCompilationError(f"entry not found: {eid!r}")
            entry = store._row_to_entry(con, row)
            if entry["kind"] != "procedure":
                raise SkillCompilationError(f"compile-skill requires kind='procedure' (got {entry['kind']!r})")
            if entry["state"] != "confirmed":
                raise SkillCompilationError(f"compile-skill requires state='confirmed' (got {entry['state']!r})")
            if not entry["project"]:
                raise SkillCompilationError("compile-skill requires a project-scoped anchored procedure")

            ifc = store.evaluate_entry_ifc_ro(con, eid)
            if ifc["effective_taint_mask"] != store.TAINT_CLEAN or not ifc["has_clean_witness"]:
                raise SkillCompilationError(
                    f"IFC gate blocked skill compilation for {eid}: taint={','.join(ifc['taint_labels'])}"
                )

            if int(entry.get("grounding_rev") or 0) < 1:
                raise SkillCompilationError(
                    f"compile-skill requires >= 1 active verified structural/file anchor on {eid}"
                )
            _require_content_binding_anchors(entry["anchors"], eid)

            eval_res = invalidation.evaluate_active_entries_ro(
                con,
                project=entry["project"],
                include_global_preferences=False,
                now=now,
            )
            if eid not in eval_res["valid_ids"]:
                reason = eval_res["suppressed"].get(eid) or "drifted"
                raise SkillCompilationError(f"entry {eid} is currently invalid/drifted ({reason})")

            target_prow = con.execute(
                "SELECT repo_roots_json FROM projects WHERE project_id = ?",
                (entry["project"],),
            ).fetchone()
            if target_prow is None:
                raise SkillCompilationError(f"unknown project {entry['project']!r}")
            target_proj_roots = json.loads(target_prow["repo_roots_json"])

            all_proj_roots: list[str] = []
            for prow in con.execute("SELECT repo_roots_json FROM projects").fetchall():
                all_proj_roots.extend(json.loads(prow["repo_roots_json"]))

            cand_sha = compute_procedure_artifact_sha256(entry)
            active_rev = int(entry["grounding_rev"])
            receipts = _fetch_receipts_in_tx_ro(con, eid)
    finally:
        con.close()

    repo_dir = _resolve_verified_repo_dir(target_proj_roots, entry["anchors"], entry["project"])
    _, _, expected_cmd_json = _resolve_and_bind_check_cmd(None, entry=entry, repo_dir=repo_dir)
    live_ws_hash = compute_workspace_tree_hash(repo_dir, entry["anchors"])

    corrob = max_disjoint_corroborations(
        receipts,
        candidate_sha256=cand_sha,
        grounding_rev=active_rev,
        runner_key=runner_key,
        require_attestation=True,
        data_root=data_root,
        preferred_ws_hash=live_ws_hash,
        expected_cmd_json=expected_cmd_json,
    )
    if corrob["count"] < min_episodes:
        raise SkillCompilationError(
            f"insufficient independent corroborated episodes for {eid}: "
            f"have {corrob['count']}, require >= {min_episodes}"
        )
    if not any(r.get("workspace_tree_hash") == live_ws_hash for r in corrob["matched_receipts"]):
        raise SkillCompilationError(
            f"no corroborated attested receipt for {eid} matches current workspace snapshot; "
            "re-run verify-skill on current workspace"
        )
    return entry, cand_sha, active_rev, repo_dir, live_ws_hash, corrob, all_proj_roots


def compile_verified_skill(
    root: Path | str | None,
    entry_id: str,
    out_dir: Path | str,
    *,
    min_episodes: int = DEFAULT_MIN_CORROBORATED_EPISODES,
    slots: Mapping[str, str] | None = None,
    name: str | None = None,
    force: bool = False,
    now: str | None = None,
) -> dict:
    """Compile a confirmed, IFC-CLEAN, structurally-VALID, multi-episode-corroborated procedure to `SKILL.md`."""
    if not isinstance(entry_id, str) or not ES._ENTRY_ID_RE.match(entry_id.strip()):
        raise SkillCompilationError(f"invalid entry id: {entry_id!r}")
    if out_dir is None or not str(out_dir).strip():
        raise SkillCompilationError("out_dir must be a non-empty directory path")
    if isinstance(min_episodes, bool) or not isinstance(min_episodes, int) or not (1 <= min_episodes <= 100):
        raise SkillCompilationError("min_episodes must be an integer between 1 and 100")

    eid = entry_id.strip()
    data_root = Path(root or store.default_data_root())
    db = store.db_path(data_root)
    if not db.is_file():
        raise SkillCompilationError(f"entries.db not found under {data_root}")

    entry, cand_sha, active_rev, _repo_dir, live_ws_hash, corrob, proj_roots = _evaluate_compile_snapshot_ro(
        db,
        data_root,
        eid,
        min_episodes=min_episodes,
        now=now,
    )

    templated_entry, slot_names = _validate_and_apply_slots(entry, slots)
    if name is not None:
        if not isinstance(name, str) or not skills_export._SKILL_NAME_RE.match(name):
            raise SkillCompilationError(f"invalid skill name {name!r} (expected lowercase [a-z0-9-])")
        skill_name = name
    else:
        skill_name = skills_export.derive_skill_name(entry["text"])

    content, envelope = render_compiled_skill_markdown(
        templated_entry,
        skill_name=skill_name,
        matched_receipts=corrob["matched_receipts"],
        min_episodes=min_episodes,
        slot_names=slot_names,
    )
    errors = skills_export.validate_skill_markdown(
        content,
        forbidden_paths=proj_roots,
        require_compiled_envelope=True,
    )
    if errors:
        raise SkillCompilationError("compiled SKILL.md validation failed: " + "; ".join(errors))

    dest_dir = Path(out_dir)
    if store._is_reparse_or_symlink(dest_dir):
        raise SkillCompilationError(f"refusing symlinked destination directory: {dest_dir}")
    if dest_dir.exists() and not dest_dir.is_dir():
        raise SkillCompilationError(f"destination path is not a directory: {dest_dir}")
    dest_file = dest_dir / "SKILL.md"
    if os.path.lexists(dest_file):
        if not force:
            raise SkillCompilationError(f"destination already exists: {dest_file} (pass --force to overwrite)")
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
            prefix=".skill-compile-",
            suffix=".tmp",
            delete=False,
        ) as fh:
            tmp_path = Path(fh.name)
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())

        # Final pre-publish consistency check (H-06): ensure DB state, candidate digest, anchors,
        # receipts, and live workspace tree hash did not drift while rendering/writing the temp file.
        _ent2, cand_sha2, active_rev2, _repo2, live_ws_hash2, corrob2, _roots2 = _evaluate_compile_snapshot_ro(
            db,
            data_root,
            eid,
            min_episodes=min_episodes,
            now=now,
        )
        rids2 = [str(r["receipt_id"]) for r in corrob2["matched_receipts"]]
        if (
            cand_sha2 != cand_sha
            or active_rev2 != active_rev
            or live_ws_hash2 != live_ws_hash
            or rids2 != envelope["receipt_ids"]
        ):
            raise SkillCompilationError(
                f"entry {eid} or workspace snapshot drifted during skill compilation; aborting publish"
            )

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
        "validated": True,
        "capability_envelope": envelope,
    }
