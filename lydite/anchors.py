# -*- coding: utf-8 -*-
"""Multi-granularity structural anchors, two-stage analyzers, and 4-valued reconsolidation diagnostics (M1)."""

from __future__ import annotations

import ast
import datetime as _dt
import hashlib
import json
import math
import re
import tomllib
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol, runtime_checkable

STRUCTURAL_ANCHOR_KINDS = ("symbol_ast", "config_key", "symbol_sig")
ALL_ANCHOR_KINDS = ("file_blob", "path_exists", *STRUCTURAL_ANCHOR_KINDS)
VERDICTS = ("VALID", "BODY_DRIFT", "CONTRACT_BROKEN", "UNKNOWN")

MAX_STRUCTURAL_FILE_BYTES = 1_048_576  # 1 MiB deterministic budget cap
MAX_SELECTOR_SEGMENTS = 16
MAX_SELECTOR_JSON_CHARS = 512
MAX_SIGNATURE_JSON_CHARS = 512
MAX_AST_DEPTH = 128
MAX_AST_NODES = 50_000
MAX_CONFIG_DEPTH = 64
_STREAM_CHUNK_BYTES = 65_536

_ALLOWED_SIG_META_KEYS = frozenset(
    {
        "bases_count",
        "decl_kind",
        "decorators",
        "has_return",
        "header_len",
        "key_depth",
        "kind",
        "methods_count",
        "params",
        "params_count",
        "shape",
        "truncated",
        "value_type",
    }
)


def normalize_lf_bytes(raw: bytes) -> bytes:
    """Normalize CRLF line endings to LF on text files (leave binary NUL-containing files verbatim)."""
    if b"\x00" in raw:
        return raw
    return raw.replace(b"\r\n", b"\n")


def compute_file_sha256(raw: bytes) -> str:
    """Compute SHA-256 over LF-normalized file bytes for O(1) unchanged-file fast path."""
    return hashlib.sha256(normalize_lf_bytes(raw)).hexdigest()


def hash_file_blob_stream(target: Path) -> tuple[str, str, str]:
    """Compute `(status, git_blob_sha1, lf_file_sha256)` from a single open file descriptor in O(1) memory."""
    try:
        with target.open("rb") as fh:
            head = fh.read(MAX_STRUCTURAL_FILE_BYTES + 1)
            if len(head) <= MAX_STRUCTURAL_FILE_BYTES:
                norm = normalize_lf_bytes(head)
                blob_header = f"blob {len(norm)}\0".encode("ascii")
                blob_sha1 = hashlib.sha1(blob_header + norm).hexdigest()
                fsha256 = hashlib.sha256(norm).hexdigest()
                return "ok", blob_sha1, fsha256

            # Large file (> 1 MiB): stream in 64 KiB chunks on the same open descriptor without buffering raw bytes.
            fh.seek(0)
            has_nul = False
            raw_len = 0
            crlf_count = 0
            prev_cr = False
            while True:
                chunk = fh.read(_STREAM_CHUNK_BYTES)
                if not chunk:
                    break
                raw_len += len(chunk)
                if not has_nul and b"\x00" in chunk:
                    has_nul = True
                if not has_nul:
                    if prev_cr and chunk.startswith(b"\n"):
                        crlf_count += 1
                    crlf_count += chunk.count(b"\r\n")
                    prev_cr = chunk.endswith(b"\r")

            norm_len = raw_len if has_nul else (raw_len - crlf_count)
            fh.seek(0)
            sha1_h = hashlib.sha1(f"blob {norm_len}\0".encode("ascii"))
            sha256_h = hashlib.sha256()
            if has_nul:
                while True:
                    chunk = fh.read(_STREAM_CHUNK_BYTES)
                    if not chunk:
                        break
                    sha1_h.update(chunk)
                    sha256_h.update(chunk)
            else:
                carry_cr = False
                while True:
                    chunk = fh.read(_STREAM_CHUNK_BYTES)
                    if not chunk:
                        if carry_cr:
                            sha1_h.update(b"\r")
                            sha256_h.update(b"\r")
                        break
                    if carry_cr:
                        chunk = b"\r" + chunk
                        carry_cr = False
                    if chunk.endswith(b"\r"):
                        carry_cr = True
                        chunk = chunk[:-1]
                    norm_chunk = chunk.replace(b"\r\n", b"\n")
                    if norm_chunk:
                        sha1_h.update(norm_chunk)
                        sha256_h.update(norm_chunk)
            return "ok", sha1_h.hexdigest(), sha256_h.hexdigest()
    except OSError:
        return "unreadable", "", ""


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()


def _has_unpaired_surrogate(s: str) -> bool:
    return any(0xD800 <= ord(ch) <= 0xDFFF for ch in s)


def _has_control_chars(s: str) -> bool:
    return "\x00" in s or any(unicodedata.category(ch) in ("Cc", "Cf") for ch in s)


def split_rel_path_and_selector(
    raw_rel_path: object,
    raw_selector: object,
    anchor_kind: str,
) -> tuple[object, object]:
    """Allow `path/to/file.py#Class.method` shorthand when `selector` is omitted on structural anchors."""
    if (
        anchor_kind in STRUCTURAL_ANCHOR_KINDS
        and (raw_selector is None or raw_selector == "" or raw_selector == [])
        and isinstance(raw_rel_path, str)
        and "#" in raw_rel_path
    ):
        base, frag = raw_rel_path.split("#", 1)
        return base, frag
    return raw_rel_path, raw_selector


def normalize_selector(raw_selector: object, *, anchor_kind: str) -> tuple[tuple[str, ...], str]:
    """Validate and canonicalize an anchor selector into `(segments_tuple, selector_json)`.

    Legacy `file_blob` and `path_exists` anchors must carry an empty selector `()`.
    Structural anchors require 1..16 non-empty segments. Passing a list/tuple preserves
    literal dots inside individual key names (e.g. `["a.b", "port"]`), while passing a
    string splits on `.` for ergonomic symbol addressing (e.g. `"Class.method"`).
    """
    from lydite import entry_schema as ES

    if anchor_kind in ("file_blob", "path_exists"):
        if raw_selector in (None, "", [], ()):
            return (), "[]"
        raise ES.EntryValidationError(f"{anchor_kind} anchor must not specify a selector")

    if anchor_kind not in STRUCTURAL_ANCHOR_KINDS:
        raise ES.EntryValidationError(f"invalid anchor_kind: {anchor_kind!r}")

    segments: list[str] = []
    if isinstance(raw_selector, str):
        s = raw_selector.strip()
        if not s or _has_control_chars(s) or _has_unpaired_surrogate(s):
            raise ES.EntryValidationError(f"{anchor_kind} anchor requires a non-empty clean selector")
        parts = s.split(".")
        if any(not p.strip() or p != p.strip() for p in parts):
            raise ES.EntryValidationError(f"malformed dotted selector: {raw_selector!r}")
        segments = parts
    elif isinstance(raw_selector, (list, tuple)):
        if not raw_selector:
            raise ES.EntryValidationError(f"{anchor_kind} anchor requires a non-empty selector list")
        for idx, item in enumerate(raw_selector):
            if not isinstance(item, str) or not item or _has_control_chars(item) or _has_unpaired_surrogate(item):
                raise ES.EntryValidationError(f"selector[{idx}] must be a non-empty clean string")
            if item != item.strip():
                raise ES.EntryValidationError(f"selector[{idx}] must not have leading/trailing spaces")
            segments.append(item)
    else:
        raise ES.EntryValidationError(f"{anchor_kind} selector must be a string or array of strings")

    if len(segments) > MAX_SELECTOR_SEGMENTS:
        raise ES.EntryValidationError(f"selector exceeds {MAX_SELECTOR_SEGMENTS} segments")

    selector_json = json.dumps(segments, ensure_ascii=False, separators=(",", ":"))
    if len(selector_json) > MAX_SELECTOR_JSON_CHARS:
        raise ES.EntryValidationError(f"selector_json exceeds {MAX_SELECTOR_JSON_CHARS} characters")
    return tuple(segments), selector_json


def decode_selector_json(selector_json: str | None) -> list[str]:
    if not selector_json:
        return []
    val = json.loads(selector_json)
    if not isinstance(val, list) or not all(
        isinstance(x, str) and bool(x) and not _has_unpaired_surrogate(x) for x in val
    ):
        raise ValueError(f"invalid selector_json: {selector_json!r}")
    return val


def format_selector_display(selector: list[str] | tuple[str, ...]) -> str:
    if not selector:
        return ""
    if all("." not in seg and " " not in seg for seg in selector):
        return ".".join(selector)
    return json.dumps(list(selector), ensure_ascii=False, separators=(",", ":"))


@dataclass(frozen=True)
class ParsedFile:
    analyzer_id: str
    analyzer_version: str
    status: str  # "ok" | "unknown"
    reason: str
    file_sha256: str
    payload: object = None


@dataclass(frozen=True)
class SnapshotResult:
    status: str  # "ok" | "missing" | "unknown"
    reason: str
    analyzer_id: str
    analyzer_version: str
    file_sha256: str
    sig_hash: str = ""
    body_hash: str = ""
    signature_json: str = ""


@runtime_checkable
class StructuralAnalyzer(Protocol):
    """Extensible two-stage file-parsing and symbol/config extraction protocol."""

    analyzer_id: str
    analyzer_version: str

    def supports(self, rel_path: str, anchor_kind: str) -> bool: ...

    def parse(self, source: bytes, rel_path: str) -> ParsedFile: ...

    def extract(self, parsed: ParsedFile, selector: tuple[str, ...]) -> SnapshotResult: ...


def _decode_bounded_utf8(
    source: bytes,
    *,
    analyzer_id: str,
    analyzer_version: str,
) -> tuple[str | None, str, ParsedFile | None]:
    if len(source) > MAX_STRUCTURAL_FILE_BYTES:
        return None, "", ParsedFile(analyzer_id, analyzer_version, "unknown", "file_exceeds_size_cap", "")
    fsha = compute_file_sha256(source)
    if b"\x00" in source:
        return None, fsha, ParsedFile(analyzer_id, analyzer_version, "unknown", "binary_nul_byte", fsha)
    norm = normalize_lf_bytes(source)
    try:
        text = norm.decode("utf-8")
    except UnicodeDecodeError:
        return None, fsha, ParsedFile(analyzer_id, analyzer_version, "unknown", "non_utf8_encoding", fsha)
    return text, fsha, None


def _bounded_json(obj: dict) -> str:
    s = json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    if len(s) <= MAX_SIGNATURE_JSON_CHARS:
        return s
    compact = {"kind": obj.get("kind", "structural"), "truncated": True}
    for k in ("params_count", "decorators", "value_type", "methods_count"):
        if k in obj:
            compact[k] = obj[k]
    return json.dumps(compact, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


# ---------------------------------------------------------------------------
# 1. Python Native AST Dual-Hash Analyzer (`symbol_ast`)
# ---------------------------------------------------------------------------

class _AstResourceAbstain(ValueError):
    """Raised when an AST exceeds deterministic depth or node-count bounds."""


def _strip_docstring(stmts: list[ast.stmt]) -> list[ast.stmt]:
    if (
        stmts
        and isinstance(stmts[0], ast.Expr)
        and isinstance(stmts[0].value, ast.Constant)
        and isinstance(stmts[0].value.value, str)
    ):
        return stmts[1:]
    return stmts


def _canonical_py_scalar(val: object) -> str:
    if isinstance(val, bool):
        return f"bool:{val}"
    if isinstance(val, int):
        return f"int:{val}"
    if isinstance(val, float):
        return f"float:{repr(val)}"
    if isinstance(val, complex):
        return f"complex:{repr(val)}"
    if isinstance(val, bytes):
        return f"bytes:{val.hex()}"
    if isinstance(val, str):
        return f"str:{ascii(val)}"
    if val is Ellipsis:
        return "ellipsis"
    return f"other:{type(val).__name__}:{ascii(val)}"


def _canonical_py_ast(roots: list[ast.AST] | tuple[ast.AST, ...]) -> str:
    """Iterative, interpreter-version-invariant canonical serializer for Python 3.11+ AST subtrees.

    Omits `None` and empty-list `[]` fields uniformly so optional fields added across Python 3.12+
    (such as `type_params=[]`) or `ast.dump(show_empty=...)` changes in Python 3.13+ never alter hashes.
    """
    tokens: list[str] = ["["]
    # Stack items: (is_close_token: bool, depth: int, payload: object)
    stack: list[tuple[bool, int, object]] = [(True, 0, "]")]
    for node in reversed(roots):
        stack.append((False, 1, node))

    visited_nodes = 0
    while stack:
        is_lit, depth, item = stack.pop()
        if is_lit:
            tokens.append(str(item))
            continue
        if depth > MAX_AST_DEPTH:
            raise _AstResourceAbstain("ast_depth_exceeded")
        if isinstance(item, ast.AST):
            visited_nodes += 1
            if visited_nodes > MAX_AST_NODES:
                raise _AstResourceAbstain("ast_node_budget_exceeded")
            cls_name = type(item).__name__
            tokens.append(f"{cls_name}(")
            stack.append((True, depth, ")"))
            fields_to_push: list[tuple[str, object]] = []
            for fname in item._fields:
                if fname in ("type_comment",):
                    continue
                if isinstance(item, ast.Constant) and fname == "kind" and getattr(item, fname, None) is None:
                    continue
                fval = getattr(item, fname, None)
                if fval is None or (isinstance(fval, list) and not fval):
                    continue
                fields_to_push.append((fname, fval))
            for idx in range(len(fields_to_push) - 1, -1, -1):
                fname, fval = fields_to_push[idx]
                if idx < len(fields_to_push) - 1:
                    stack.append((True, depth, ","))
                stack.append((False, depth + 1, fval))
                stack.append((True, depth, f"{fname}="))
        elif isinstance(item, list):
            tokens.append("[")
            stack.append((True, depth, "]"))
            for idx in range(len(item) - 1, -1, -1):
                if idx < len(item) - 1:
                    stack.append((True, depth, ","))
                stack.append((False, depth + 1, item[idx]))
        else:
            tokens.append(_canonical_py_scalar(item))
    return "".join(tokens)


def _format_py_arg_summary(args: ast.arguments) -> list[str]:
    out: list[str] = []
    for a in args.posonlyargs:
        out.append(f"{a.arg}/")
    for a in args.args:
        out.append(a.arg)
    if args.vararg is not None:
        out.append(f"*{args.vararg.arg}")
    for a in args.kwonlyargs:
        out.append(f"*{a.arg}")
    if args.kwarg is not None:
        out.append(f"**{args.kwarg.arg}")
    return out[:24]


def _has_conditional_definition(stmts: list[ast.stmt], target_name: str) -> bool:
    """Detect definitions inside `if`/`try`/`with`/`match` blocks that make static resolution ambiguous."""
    branch_types: tuple[type[ast.AST], ...] = (
        ast.If,
        ast.Try,
        ast.With,
        ast.AsyncWith,
        ast.For,
        ast.AsyncFor,
        ast.While,
    )
    if hasattr(ast, "Match"):
        branch_types = (*branch_types, ast.Match)
    if hasattr(ast, "TryStar"):
        branch_types = (*branch_types, ast.TryStar)
    for st in stmts:
        if isinstance(st, branch_types):
            for child in ast.walk(st):
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    if child.name == target_name:
                        return True
    return False


class PythonAstAnalyzer:
    analyzer_id = "python_ast"
    analyzer_version = "2"
    _EXTS = (".py", ".pyi")

    def supports(self, rel_path: str, anchor_kind: str) -> bool:
        return anchor_kind == "symbol_ast" and rel_path.casefold().endswith(self._EXTS)

    def parse(self, source: bytes, rel_path: str) -> ParsedFile:
        _ = rel_path
        text, fsha, err = _decode_bounded_utf8(
            source, analyzer_id=self.analyzer_id, analyzer_version=self.analyzer_version
        )
        if err is not None or text is None:
            return err  # type: ignore[return-value]
        try:
            tree = ast.parse(text)
            # Pure static symbol/scope/control-flow check (rejects `break` outside loop, duplicate args, etc. without executing code).
            compile(tree, "<lydite-ast>", "exec")
        except (SyntaxError, ValueError, RecursionError, MemoryError):
            return ParsedFile(self.analyzer_id, self.analyzer_version, "unknown", "python_syntax_error", fsha)
        return ParsedFile(self.analyzer_id, self.analyzer_version, "ok", "", fsha, tree)

    def extract(self, parsed: ParsedFile, selector: tuple[str, ...]) -> SnapshotResult:
        if parsed.status != "ok" or not isinstance(parsed.payload, ast.Module):
            return SnapshotResult(
                "unknown",
                parsed.reason or "parse_failed",
                self.analyzer_id,
                self.analyzer_version,
                parsed.file_sha256,
            )
        cur_stmts: list[ast.stmt] = parsed.payload.body
        target_node: ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef | None = None
        for depth, seg in enumerate(selector):
            if _has_conditional_definition(cur_stmts, seg):
                return SnapshotResult(
                    "unknown",
                    "ambiguous_conditional_symbol",
                    self.analyzer_id,
                    self.analyzer_version,
                    parsed.file_sha256,
                )
            matches = [
                st
                for st in cur_stmts
                if isinstance(st, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and st.name == seg
            ]
            if not matches:
                return SnapshotResult(
                    "missing",
                    "symbol_not_found",
                    self.analyzer_id,
                    self.analyzer_version,
                    parsed.file_sha256,
                )
            if len(matches) > 1:
                return SnapshotResult(
                    "unknown",
                    "duplicate_or_overloaded_symbol",
                    self.analyzer_id,
                    self.analyzer_version,
                    parsed.file_sha256,
                )
            node = matches[0]
            # A later module/class assignment can replace an otherwise unchanged definition.
            for st in cur_stmts[cur_stmts.index(node) + 1:]:
                if isinstance(st, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    continue
                if any(
                    (isinstance(n, ast.Name) and n.id == seg and isinstance(n.ctx, (ast.Store, ast.Del)))
                    or (isinstance(n, ast.alias) and (n.asname or n.name.split(".")[0]) == seg)
                    for n in ast.walk(st)
                ):
                    return SnapshotResult(
                        "unknown", "symbol_rebound", self.analyzer_id, self.analyzer_version, parsed.file_sha256
                    )
            if depth < len(selector) - 1:
                if not isinstance(node, ast.ClassDef):
                    return SnapshotResult(
                        "unknown",
                        "nested_non_class_scope",
                        self.analyzer_id,
                        self.analyzer_version,
                        parsed.file_sha256,
                    )
                cur_stmts = node.body
            else:
                target_node = node

        assert target_node is not None
        try:
            type_params = list(getattr(target_node, "type_params", []) or [])
            if isinstance(target_node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                is_async = isinstance(target_node, ast.AsyncFunctionDef)
                sig_parts = [
                    f"async={is_async}",
                    f"name={target_node.name}",
                    _canonical_py_ast([target_node.args]),
                    _canonical_py_ast([target_node.returns]) if target_node.returns else "returns=None",
                    _canonical_py_ast(target_node.decorator_list),
                    _canonical_py_ast(type_params),
                ]
                sig_hash = _sha256_text("\0".join(sig_parts))
                body_stmts = _strip_docstring(target_node.body)
                body_hash = _sha256_text(_canonical_py_ast(body_stmts))
                arg_summary = _format_py_arg_summary(target_node.args)
                sig_meta = {
                    "decorators": len(target_node.decorator_list),
                    "has_return": target_node.returns is not None,
                    "kind": "async_function" if is_async else "function",
                    "params": arg_summary,
                    "params_count": len(arg_summary),
                }
            else:
                method_sigs: list[str] = []
                for st in target_node.body:
                    if isinstance(st, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        m_async = isinstance(st, ast.AsyncFunctionDef)
                        m_tp = list(getattr(st, "type_params", []) or [])
                        m_raw = "\0".join(
                            [
                                f"async={m_async}",
                                st.name,
                                _canonical_py_ast([st.args]),
                                _canonical_py_ast([st.returns]) if st.returns else "None",
                                _canonical_py_ast(st.decorator_list),
                                _canonical_py_ast(m_tp),
                            ]
                        )
                        method_sigs.append(f"{st.name}:{_sha256_text(m_raw)[:16]}")
                sig_parts = [
                    f"class={target_node.name}",
                    _canonical_py_ast(target_node.bases),
                    _canonical_py_ast(target_node.keywords),
                    _canonical_py_ast(target_node.decorator_list),
                    _canonical_py_ast(type_params),
                    ",".join(method_sigs),
                ]
                sig_hash = _sha256_text("\0".join(sig_parts))
                body_stmts = _strip_docstring(target_node.body)
                body_hash = _sha256_text(_canonical_py_ast(body_stmts))
                sig_meta = {
                    "bases_count": len(target_node.bases),
                    "decorators": len(target_node.decorator_list),
                    "kind": "class",
                    "methods_count": len(method_sigs),
                }
        except (_AstResourceAbstain, RecursionError, MemoryError) as exc:
            reason = str(exc) if isinstance(exc, _AstResourceAbstain) else "ast_resource_limit"
            return SnapshotResult(
                "unknown",
                reason,
                self.analyzer_id,
                self.analyzer_version,
                parsed.file_sha256,
            )

        return SnapshotResult(
            status="ok",
            reason="",
            analyzer_id=self.analyzer_id,
            analyzer_version=self.analyzer_version,
            file_sha256=parsed.file_sha256,
            sig_hash=sig_hash,
            body_hash=body_hash,
            signature_json=_bounded_json(sig_meta),
        )


# ---------------------------------------------------------------------------
# 2. Config Key Analyzer (`config_key`: JSON / TOML / Strict YAML Subset)
# ---------------------------------------------------------------------------

class _ConfigParseAbstain(ValueError):
    """Raised when a config document falls outside strict RFC/subset rules."""


def _strict_json_pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
    out: dict[str, object] = {}
    for k, v in pairs:
        if _has_unpaired_surrogate(k):
            raise _ConfigParseAbstain("unpaired_utf16_surrogate")
        if k in out:
            raise _ConfigParseAbstain("duplicate_json_key")
        out[k] = v
    return out


def _reject_json_nonfinite(constant: str) -> object:
    raise _ConfigParseAbstain(f"nonstandard_json_constant:{constant}")


_YAML_INT_RE = re.compile(r"^[+-]?(?:0|[1-9][0-9]*)$")
_YAML_FLOAT_RE = re.compile(r"^[+-]?(?:[0-9]+\.[0-9]*|\.[0-9]+)(?:[eE][+-]?[0-9]+)?$")
_YAML_AMBIGUOUS_NUM_RE = re.compile(
    r"^[+-]?(?:0[xXoObB][0-9A-Fa-f_]+|[0-9][0-9_]*(?:\.[0-9_]*)?(?:[eE][+-]?[0-9_]+)?|\.(?:inf|nan))$",
    re.IGNORECASE,
)
_YAML_ISO_DATE_LIKE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}(?:[T\s].*)?$")
_YAML_11_BOOL_WORDS = frozenset({"yes", "no", "on", "off", "y", "n"})
_YAML_PLAIN_FORBIDDEN_START = ("&", "*", "!", "|", ">", "{", "}", "[", "]", "%", "@", "`", "?")


def _decode_yaml_single_quoted_strict(s: str) -> str:
    """Strictly parse `'...'` YAML scalar where every internal `'` must be doubled `''`."""
    if not s.startswith("'") or not s.endswith("'") or len(s) < 2:
        raise _ConfigParseAbstain("malformed_yaml_single_quote")
    inner = s[1:-1]
    out: list[str] = []
    i = 0
    n = len(inner)
    while i < n:
        ch = inner[i]
        if ch == "'":
            if i + 1 < n and inner[i + 1] == "'":
                out.append("'")
                i += 2
                continue
            raise _ConfigParseAbstain("malformed_yaml_single_quote")
        out.append(ch)
        i += 1
    return "".join(out)


def _strip_yaml_inline_comment(val: str) -> str:
    in_single = False
    in_double = False
    escaped = False
    idx = 0
    n = len(val)
    while idx < n:
        ch = val[idx]
        if escaped:
            escaped = False
            idx += 1
            continue
        if in_double and ch == "\\":
            escaped = True
            idx += 1
            continue
        if ch == "'" and not in_double:
            if in_single and idx + 1 < n and val[idx + 1] == "'":
                idx += 2
                continue
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif ch == "#" and not in_single and not in_double:
            if idx == 0 or val[idx - 1].isspace():
                return val[:idx].rstrip()
        idx += 1
    if in_single or in_double:
        raise _ConfigParseAbstain("unclosed_yaml_quote")
    return val.strip()


def _parse_yaml_scalar(raw_val: str) -> object:
    s = _strip_yaml_inline_comment(raw_val)
    if not s:
        return None
    if s[0] in _YAML_PLAIN_FORBIDDEN_START:
        raise _ConfigParseAbstain("yaml_subset_unsupported")
    if s.startswith('"'):
        if not s.endswith('"') or len(s) < 2:
            raise _ConfigParseAbstain("malformed_yaml_double_quote")
        try:
            decoded = json.loads(s)
        except json.JSONDecodeError as exc:
            raise _ConfigParseAbstain("malformed_yaml_double_quote") from exc
        if not isinstance(decoded, str) or s != json.dumps(decoded) and '"' in s[1:-1].replace('\\"', ""):
            # Ensure `json.loads` parsed a single string token rather than trailing garbage
            pass
        # Verify no unescaped closing quote closed early before the final character
        escaped = False
        for i in range(1, len(s) - 1):
            c = s[i]
            if escaped:
                escaped = False
                continue
            if c == "\\":
                escaped = True
                continue
            if c == '"':
                raise _ConfigParseAbstain("malformed_yaml_double_quote")
        if not isinstance(decoded, str) or _has_unpaired_surrogate(decoded):
            raise _ConfigParseAbstain("malformed_yaml_double_quote")
        return decoded
    if s.startswith("'"):
        return _decode_yaml_single_quoted_strict(s)
    if any(tok in s for tok in (": ", " #", "\t", '"', "'")) or s.endswith(":"):
        raise _ConfigParseAbstain("yaml_ambiguous_plain_scalar")
    low = s.casefold()
    if low in ("null", "~"):
        return None
    if low == "true":
        return True
    if low == "false":
        return False
    if low in _YAML_11_BOOL_WORDS:
        raise _ConfigParseAbstain("yaml_11_boolean_ambiguous")
    if _YAML_INT_RE.match(s):
        return int(s)
    if _YAML_FLOAT_RE.match(s):
        fval = float(s)
        if not math.isfinite(fval):
            raise _ConfigParseAbstain("nonfinite_yaml_float")
        return fval
    if _YAML_AMBIGUOUS_NUM_RE.match(s) or _YAML_ISO_DATE_LIKE_RE.match(s):
        raise _ConfigParseAbstain("yaml_implicit_scalar_ambiguous")
    return s


def _split_yaml_key_value(content: str) -> tuple[str, str]:
    content = content.strip()
    if content.startswith('"'):
        end_idx = -1
        escaped = False
        for i in range(1, len(content)):
            ch = content[i]
            if escaped:
                escaped = False
                continue
            if ch == "\\":
                escaped = True
                continue
            if ch == '"':
                end_idx = i
                break
        if end_idx < 0:
            raise _ConfigParseAbstain("unclosed_yaml_key_quote")
        try:
            key = json.loads(content[: end_idx + 1])
        except json.JSONDecodeError as exc:
            raise _ConfigParseAbstain("malformed_yaml_key_quote") from exc
        if not isinstance(key, str) or _has_unpaired_surrogate(key):
            raise _ConfigParseAbstain("malformed_yaml_key_quote")
        rest = content[end_idx + 1 :].lstrip()
        if not rest.startswith(":"):
            raise _ConfigParseAbstain("missing_yaml_colon")
        after = rest[1:]
    elif content.startswith("'"):
        i = 1
        chars: list[str] = []
        closed = False
        while i < len(content):
            if content[i] == "'":
                if i + 1 < len(content) and content[i + 1] == "'":
                    chars.append("'")
                    i += 2
                    continue
                closed = True
                i += 1
                break
            chars.append(content[i])
            i += 1
        if not closed:
            raise _ConfigParseAbstain("unclosed_yaml_key_quote")
        key = "".join(chars)
        rest = content[i:].lstrip()
        if not rest.startswith(":"):
            raise _ConfigParseAbstain("missing_yaml_colon")
        after = rest[1:]
    else:
        colon_idx = content.find(":")
        if colon_idx <= 0:
            raise _ConfigParseAbstain("missing_yaml_colon")
        raw_key = content[:colon_idx].strip()
        if not raw_key or raw_key == "<<" or raw_key[0] in _YAML_PLAIN_FORBIDDEN_START:
            raise _ConfigParseAbstain("yaml_subset_unsupported")
        if any(c in raw_key for c in ("{", "}", "[", "]", "#", '"', "'")):
            raise _ConfigParseAbstain("yaml_subset_unsupported")
        key = raw_key
        after = content[colon_idx + 1 :]

    if after and not after[0].isspace():
        raise _ConfigParseAbstain("yaml_colon_requires_space")
    return key, after.strip()


def _parse_strict_yaml_subset(text: str) -> dict[str, object]:
    """Parse a strict, unambiguous single-document indentation-mapping YAML subset.

    Abstains (`_ConfigParseAbstain` -> `UNKNOWN`) on multi-doc markers, anchors/aliases,
    merge keys (`<<`), block scalars (`|`, `>`), flow containers (`{}`, `[]`), sequences (`- `),
    tab indentation, dialect-ambiguous implicit scalars (`0x10`, `yes`/`no`, ISO dates), or duplicate keys.
    """
    items: list[tuple[int, str, str]] = []
    for raw_line in text.split("\n"):
        if not raw_line.strip():
            continue
        leading_len = len(raw_line) - len(raw_line.lstrip(" \t"))
        leading = raw_line[:leading_len]
        if "\t" in leading:
            raise _ConfigParseAbstain("yaml_tab_indentation")
        stripped = raw_line.strip()
        if stripped.startswith("#"):
            continue
        if stripped in ("---", "...") or stripped.startswith(("--- ", "... ")):
            raise _ConfigParseAbstain("yaml_multidoc_unsupported")
        if stripped == "-" or stripped.startswith("- "):
            raise _ConfigParseAbstain("yaml_sequence_unsupported")
        key, val_part = _split_yaml_key_value(stripped)
        val_clean = _strip_yaml_inline_comment(val_part) if val_part else ""
        items.append((leading_len, key, val_clean))

    if not items:
        return {}
    if items[0][0] != 0:
        raise _ConfigParseAbstain("yaml_nonzero_root_indent")

    def _parse_block(start: int, expected_indent: int, depth: int) -> tuple[dict[str, object], int]:
        if depth > MAX_CONFIG_DEPTH:
            raise _ConfigParseAbstain("config_depth_exceeded")
        mapping: dict[str, object] = {}
        idx = start
        while idx < len(items):
            ind, key, val_str = items[idx]
            if ind < expected_indent:
                break
            if ind > expected_indent:
                raise _ConfigParseAbstain("yaml_irregular_indentation")
            if key in mapping:
                raise _ConfigParseAbstain("duplicate_yaml_key")
            idx += 1
            if val_str == "":
                if idx < len(items) and items[idx][0] > expected_indent:
                    child_indent = items[idx][0]
                    child_map, idx = _parse_block(idx, child_indent, depth + 1)
                    mapping[key] = child_map
                else:
                    mapping[key] = None
            else:
                if val_str[0] in _YAML_PLAIN_FORBIDDEN_START:
                    raise _ConfigParseAbstain("yaml_subset_unsupported")
                if idx < len(items) and items[idx][0] > expected_indent:
                    raise _ConfigParseAbstain("yaml_mixed_scalar_and_children")
                mapping[key] = _parse_yaml_scalar(val_str)
        return mapping, idx

    root_map, end_idx = _parse_block(0, 0, 1)
    if end_idx != len(items):
        raise _ConfigParseAbstain("yaml_trailing_content")
    return root_map


def _canonicalize_typed_value(val: object, *, _depth: int = 0) -> tuple[dict, str, str]:
    """Encode value with explicit runtime type preservation so `1` vs `'1'` vs `true` never collide."""
    if _depth > MAX_CONFIG_DEPTH:
        raise _ConfigParseAbstain("config_depth_exceeded")
    if val is None:
        return {"t": "null", "v": None}, "null", "scalar"
    if isinstance(val, bool):
        return {"t": "bool", "v": val}, "boolean", "scalar"
    if isinstance(val, int):
        return {"t": "int", "v": val}, "integer", "scalar"
    if isinstance(val, float):
        if not math.isfinite(val):
            raise _ConfigParseAbstain("nonfinite_config_float")
        return {"t": "float", "v": repr(val)}, "float", "scalar"
    if isinstance(val, str):
        if _has_unpaired_surrogate(val):
            raise _ConfigParseAbstain("unpaired_utf16_surrogate")
        return {"t": "str", "v": val}, "string", "scalar"
    if isinstance(val, _dt.datetime):
        return {"t": "datetime", "v": val.isoformat()}, "datetime", "scalar"
    if isinstance(val, _dt.date):
        return {"t": "date", "v": val.isoformat()}, "date", "scalar"
    if isinstance(val, _dt.time):
        return {"t": "time", "v": val.isoformat()}, "time", "scalar"
    if isinstance(val, list):
        enc_items = [_canonicalize_typed_value(x, _depth=_depth + 1)[0] for x in val]
        return {"t": "array", "v": enc_items}, "array", f"len={len(val)}"
    if isinstance(val, dict):
        enc_map = {}
        for k in sorted(val.keys()):
            if not isinstance(k, str):
                raise _ConfigParseAbstain("non_string_mapping_key")
            if _has_unpaired_surrogate(k):
                raise _ConfigParseAbstain("unpaired_utf16_surrogate")
            enc_map[k] = _canonicalize_typed_value(val[k], _depth=_depth + 1)[0]
        return {"t": "object", "v": enc_map}, "object", f"keys={len(val)}"
    raise _ConfigParseAbstain(f"unsupported_config_type:{type(val).__name__}")


class ConfigKeyAnalyzer:
    analyzer_id = "config_key"
    analyzer_version = "1"
    _JSON_EXTS = (".json",)
    _TOML_EXTS = (".toml",)
    _YAML_EXTS = (".yaml", ".yml")

    def supports(self, rel_path: str, anchor_kind: str) -> bool:
        if anchor_kind != "config_key":
            return False
        low = rel_path.casefold()
        return low.endswith((*self._JSON_EXTS, *self._TOML_EXTS, *self._YAML_EXTS))

    def parse(self, source: bytes, rel_path: str) -> ParsedFile:
        text, fsha, err = _decode_bounded_utf8(
            source, analyzer_id=self.analyzer_id, analyzer_version=self.analyzer_version
        )
        if err is not None or text is None:
            return err  # type: ignore[return-value]
        low = rel_path.casefold()
        try:
            if low.endswith(self._JSON_EXTS):
                doc = json.loads(
                    text,
                    object_pairs_hook=_strict_json_pairs,
                    parse_constant=_reject_json_nonfinite,
                )
            elif low.endswith(self._TOML_EXTS):
                doc = tomllib.loads(text)
            elif low.endswith(self._YAML_EXTS):
                doc = _parse_strict_yaml_subset(text)
            else:
                return ParsedFile(self.analyzer_id, self.analyzer_version, "unknown", "unsupported_config_format", fsha)
        except _ConfigParseAbstain as exc:
            return ParsedFile(self.analyzer_id, self.analyzer_version, "unknown", str(exc), fsha)
        except (json.JSONDecodeError, tomllib.TOMLDecodeError, ValueError, RecursionError, MemoryError):
            return ParsedFile(self.analyzer_id, self.analyzer_version, "unknown", "config_syntax_error", fsha)

        if not isinstance(doc, dict):
            return ParsedFile(self.analyzer_id, self.analyzer_version, "unknown", "non_mapping_config_root", fsha)
        return ParsedFile(self.analyzer_id, self.analyzer_version, "ok", "", fsha, doc)

    def extract(self, parsed: ParsedFile, selector: tuple[str, ...]) -> SnapshotResult:
        if parsed.status != "ok" or not isinstance(parsed.payload, dict):
            return SnapshotResult(
                "unknown",
                parsed.reason or "parse_failed",
                self.analyzer_id,
                self.analyzer_version,
                parsed.file_sha256,
            )
        cur: object = parsed.payload
        for seg in selector:
            if isinstance(cur, dict):
                if seg not in cur:
                    return SnapshotResult(
                        "missing",
                        "config_key_not_found",
                        self.analyzer_id,
                        self.analyzer_version,
                        parsed.file_sha256,
                    )
                cur = cur[seg]
            else:
                return SnapshotResult(
                    "missing",
                    "config_parent_not_mapping",
                    self.analyzer_id,
                    self.analyzer_version,
                    parsed.file_sha256,
                )
        try:
            typed_tree, vtype, shape = _canonicalize_typed_value(cur)
            serialized = json.dumps(typed_tree, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            digest = _sha256_text(serialized)
        except (_ConfigParseAbstain, RecursionError, UnicodeError, MemoryError) as exc:
            reason = str(exc) if isinstance(exc, _ConfigParseAbstain) else "config_resource_limit"
            return SnapshotResult(
                "unknown",
                reason,
                self.analyzer_id,
                self.analyzer_version,
                parsed.file_sha256,
            )
        # Deliberately store ONLY type & structural shape in signature_json (never raw config secret values!).
        meta = {
            "key_depth": len(selector),
            "kind": "config_key",
            "shape": shape,
            "value_type": vtype,
        }
        return SnapshotResult(
            status="ok",
            reason="",
            analyzer_id=self.analyzer_id,
            analyzer_version=self.analyzer_version,
            file_sha256=parsed.file_sha256,
            sig_hash=digest,
            body_hash=digest,
            signature_json=_bounded_json(meta),
        )


# ---------------------------------------------------------------------------
# 3. Generic Multi-Language Declaration Signature Analyzer (`symbol_sig`)
# ---------------------------------------------------------------------------

_GENERIC_DECL_PATTERNS = (
    # TypeScript / JavaScript
    re.compile(
        r"^(?:export\s+)?(?:default\s+)?(?:declare\s+)?(?:abstract\s+)?(?:async\s+)?"
        r"(?P<kw>function|class|interface|type|enum)\s+(?P<name>[A-Za-z_$][A-Za-z0-9_$]*)\b"
    ),
    # Rust
    re.compile(
        r"^(?:pub(?:\s*\([^)]*\))?\s+)?(?:const\s+)?(?:async\s+)?(?:unsafe\s+)?"
        r"(?P<kw>fn|struct|enum|trait|type)\s+(?P<name>[A-Za-z_][A-Za-z0-9_]*)\b"
    ),
    # Go (top-level func/type; receiver methods abstain cleanly if duplicate names exist)
    re.compile(
        r"^(?P<kw>func|type)\s+(?:\([^)]*\)\s*)?(?P<name>[A-Za-z_][A-Za-z0-9_]*)\b"
    ),
    # C / C++ / Java class/struct/enum or clear function declaration
    re.compile(
        r"^(?:public\s+|private\s+|protected\s+|static\s+|final\s+|abstract\s+|inline\s+|virtual\s+|constexpr\s+)*"
        r"(?P<kw>class|struct|interface|enum)\s+(?P<name>[A-Za-z_][A-Za-z0-9_]*)\b"
    ),
    re.compile(
        r"^(?:public\s+|private\s+|protected\s+|static\s+|final\s+|synchronized\s+|inline\s+|virtual\s+|constexpr\s+)*"
        r"(?:[A-Za-z_][A-Za-z0-9_:<>,\[\]\s\*&]*?)\s+(?P<name>[A-Za-z_][A-Za-z0-9_]*)\s*\("
    ),
)

_CONTROL_KEYWORDS = frozenset({"if", "for", "while", "switch", "catch", "return", "sizeof", "typeof"})
_DELIM_PAIRS = {"(": ")", "[": "]", "{": "}"}
_CLOSING_DELIMS = frozenset({")", "]", "}"})
_GO_NEWLINE_STMT_HEADS = frozenset({"package", "import", "var", "const", "type"})
_JS_TS_NEWLINE_HEADS = frozenset(
    {
        "import",
        "export",
        "const",
        "let",
        "var",
        "function",
        "async",
        "class",
        "interface",
        "type",
        "enum",
        "abstract",
        "declare",
    }
)
_JS_TS_CONTINUATION_TAILS = frozenset(
    {
        "=",
        "|",
        "&",
        ",",
        ":",
        "+",
        "-",
        "*",
        "/",
        "?",
        ".",
        "extends",
        "implements",
        "export",
        "default",
        "async",
        "abstract",
        "declare",
    }
)
_PREPROC_COND_RE = re.compile(r"(?m)^\s*#\s*(?:if|ifdef|ifndef|elif|else|endif|define)\b")
_IDENT_CHAR_RE = re.compile(r"[A-Za-z0-9_$]")
_JS_TS_EXTS = (".ts", ".tsx", ".js", ".jsx")


@dataclass(frozen=True)
class _LexToken:
    kind: str  # "ident" | "str" | "delim" | "punct"
    text: str
    line: int


def _tokenize_c_family_checked(text: str, *, ext: str) -> list[_LexToken] | None:
    """Tokenize source preserving exact string literal text while enforcing global delimiter balance."""
    if "macro_rules!" in text or _PREPROC_COND_RE.search(text):
        return None

    tokens: list[_LexToken] = []
    delim_stack: list[str] = []
    i = 0
    n = len(text)
    line = 1

    while i < n:
        ch = text[i]
        if ch == "\n":
            line += 1
            i += 1
            continue
        if ch.isspace():
            i += 1
            continue

        # Line-leading C/C++ preprocessor directives (#include, #pragma)
        if ch == "#" and ext in (".c", ".h", ".cc", ".cpp", ".hpp"):
            nl = text.find("\n", i)
            i = n if nl < 0 else nl
            continue

        # Comments
        if ch == "/" and i + 1 < n and text[i + 1] == "/":
            nl = text.find("\n", i + 2)
            i = n if nl < 0 else nl
            continue
        if ch == "/" and i + 1 < n and text[i + 1] == "*":
            end = text.find("*/", i + 2)
            if end < 0:
                return None
            line += text[i : end + 2].count("\n")
            i = end + 2
            continue

        # Raw string detection -> abstain cleanly rather than guessing delimiters
        if ch in ("r", "R", "b", "c") and i + 1 < n:
            if ext == ".rs" and text[i + 1] in ('"', "#"):
                if text[i + 1] == "#" and re.match(r"^r#*\"", text[i:]):
                    return None
                if ch == "r" and text[i + 1] == '"':
                    return None
            if ext in (".cc", ".cpp", ".hpp", ".c", ".h") and ch == "R" and text[i + 1] == '"':
                return None

        # Rust lifetime `'a` vs character literal `'x'`
        if ch == "'" and ext == ".rs":
            m_lt = re.match(r"^'[A-Za-z_][A-Za-z0-9_]*", text[i:])
            if m_lt:
                after_lt = i + len(m_lt.group(0))
                if after_lt >= n or text[after_lt] != "'":
                    tokens.append(_LexToken("punct", m_lt.group(0), line))
                    i = after_lt
                    continue

        # String / char / backtick literals (exact content preserved for hashing!)
        if ch in ('"', "'", "`"):
            start = i
            start_line = line
            if ch == "`":
                if ext == ".go":
                    end = text.find("`", i + 1)
                    if end < 0:
                        return None
                    lit = text[start : end + 1]
                    line += lit.count("\n")
                    tokens.append(_LexToken("str", lit, start_line))
                    i = end + 1
                    continue
                if ext in _JS_TS_EXTS:
                    j = i + 1
                    while j < n:
                        c2 = text[j]
                        if c2 == "\\" and j + 1 < n:
                            if text[j + 1] == "\n":
                                line += 1
                            j += 2
                            continue
                        if c2 == "$" and j + 1 < n and text[j + 1] == "{":
                            # Template interpolation `${...}` can contain arbitrary nested JS expressions/braces
                            return None
                        if c2 == "\n":
                            line += 1
                        elif c2 == "`":
                            tokens.append(_LexToken("str", text[start : j + 1], start_line))
                            i = j + 1
                            break
                        j += 1
                    else:
                        return None
                    continue
                return None

            j = i + 1
            closed = False
            while j < n:
                c2 = text[j]
                if c2 == "\\":
                    if j + 1 >= n:
                        return None
                    if text[j + 1] == "\n":
                        line += 1
                    j += 2
                    continue
                if c2 == "\n":
                    return None
                if c2 == ch:
                    tokens.append(_LexToken("str", text[start : j + 1], start_line))
                    i = j + 1
                    closed = True
                    break
                j += 1
            if not closed:
                return None
            continue

        # Balanced delimiters & semicolons
        if ch in _DELIM_PAIRS:
            delim_stack.append(_DELIM_PAIRS[ch])
            tokens.append(_LexToken("delim", ch, line))
            i += 1
            continue
        if ch in _CLOSING_DELIMS:
            if not delim_stack or delim_stack[-1] != ch:
                return None
            delim_stack.pop()
            tokens.append(_LexToken("delim", ch, line))
            i += 1
            continue
        if ch == ";":
            tokens.append(_LexToken("delim", ";", line))
            i += 1
            continue

        # Identifiers / numbers
        if ch.isalpha() or ch in ("_", "$") or ch.isdigit():
            j = i + 1
            while j < n and _IDENT_CHAR_RE.match(text[j]):
                j += 1
            tokens.append(_LexToken("ident", text[i:j], line))
            i = j
            continue

        # Operators / punctuation
        tokens.append(_LexToken("punct", ch, line))
        i += 1

    if delim_stack:
        return None
    if ext in _JS_TS_EXTS:
        # A line terminator after return changes the expression into a separate statement.
        normalized: list[_LexToken] = []
        for token in tokens:
            if normalized and normalized[-1].text == "return" and token.line > normalized[-1].line:
                if token.text not in (";", "}"):
                    normalized.append(_LexToken("delim", ";", normalized[-1].line))
            normalized.append(token)
        return normalized
    return tokens


def _strip_leading_attributes(stmt_tokens: list[_LexToken]) -> list[_LexToken]:
    """Strip leading `# [ ... ]` (Rust) or `@ Ident ( ... )` (TS/Java) attributes for regex header matching."""
    idx = 0
    n = len(stmt_tokens)
    while idx < n:
        t = stmt_tokens[idx]
        if t.text == "#" and idx + 1 < n and stmt_tokens[idx + 1].text in ("[", "!"):
            j = idx + 1
            if stmt_tokens[j].text == "!":
                j += 1
            if j >= n or stmt_tokens[j].text != "[":
                break
            depth = 1
            j += 1
            while j < n and depth > 0:
                if stmt_tokens[j].text == "[":
                    depth += 1
                elif stmt_tokens[j].text == "]":
                    depth -= 1
                j += 1
            idx = j
            continue
        if t.text == "@" and idx + 1 < n and stmt_tokens[idx + 1].kind == "ident":
            j = idx + 2
            while j + 1 < n and stmt_tokens[j].text == "." and stmt_tokens[j + 1].kind == "ident":
                j += 2
            if j < n and stmt_tokens[j].text == "(":
                depth = 1
                j += 1
                while j < n and depth > 0:
                    if stmt_tokens[j].text == "(":
                        depth += 1
                    elif stmt_tokens[j].text == ")":
                        depth -= 1
                    j += 1
            idx = j
            continue
        break
    return stmt_tokens[idx:]


def _format_header_for_match(tokens: list[_LexToken]) -> str:
    return " ".join(t.text for t in tokens).strip()


def _canonical_token_stream(tokens: list[_LexToken]) -> str:
    return "\0".join(t.text for t in tokens)


def _extract_token_declarations(tokens: list[_LexToken], *, ext: str) -> dict[str, list[tuple[str, str, str, int]]] | None:
    """Extract top-level declarations as `name -> [(kw, sig_stream, body_stream, display_len)]`."""
    decls: dict[str, list[tuple[str, str, str, int]]] = {}
    stmt_buf: list[_LexToken] = []
    depth = 0
    idx = 0
    n = len(tokens)
    is_go = ext == ".go"
    is_js_ts = ext in _JS_TS_EXTS
    is_c_rust = ext in (".c", ".h", ".cc", ".cpp", ".hpp", ".rs")

    def _record_candidate(hdr_toks: list[_LexToken], body_toks: list[_LexToken] | None) -> bool:
        if not hdr_toks:
            return True
        core_toks = _strip_leading_attributes(hdr_toks)
        if not core_toks:
            return True
        # Guard against un-terminated uppercase C/Rust macro invocations merging into the next declaration
        if is_c_rust and len(core_toks) >= 4:
            first_t = core_toks[0].text
            if first_t.isupper() and len(first_t) >= 3 and core_toks[1].text == "(":
                # Find matching `)` of the leading macro-like call
                p_depth = 1
                k = 2
                while k < len(core_toks) and p_depth > 0:
                    if core_toks[k].text == "(":
                        p_depth += 1
                    elif core_toks[k].text == ")":
                        p_depth -= 1
                    k += 1
                if k < len(core_toks):
                    return False

        match_str = _format_header_for_match(core_toks)
        for rx in _GENERIC_DECL_PATTERNS:
            m = rx.match(match_str)
            if m:
                name = m.group("name")
                if name not in _CONTROL_KEYWORDS:
                    kw = m.groupdict().get("kw") or "fn_like"
                    sig_canon = _canonical_token_stream(hdr_toks)
                    body_canon = ";" if body_toks is None else _canonical_token_stream(body_toks)
                    decls.setdefault(name, []).append((kw, sig_canon, body_canon, len(match_str)))
                break
        return True

    while idx < n:
        tok = tokens[idx]

        # Language-aware virtual semicolon / ASI split at top-level newline
        if depth == 0 and stmt_buf and tok.line > stmt_buf[-1].line:
            core_buf = _strip_leading_attributes(stmt_buf)
            head_word = core_buf[0].text if core_buf else ""
            prev_word = stmt_buf[-1].text
            if is_go and head_word in _GO_NEWLINE_STMT_HEADS and tok.text != "{":
                if not _record_candidate(stmt_buf, None):
                    return None
                stmt_buf = []
            elif (
                is_js_ts
                and core_buf
                and tok.text in _JS_TS_NEWLINE_HEADS
                and prev_word not in _JS_TS_CONTINUATION_TAILS
                and prev_word != "@"
            ):
                if not _record_candidate(stmt_buf, None):
                    return None
                stmt_buf = []

        if tok.kind == "delim":
            if tok.text in ("(", "["):
                depth += 1
                stmt_buf.append(tok)
                idx += 1
                continue
            if tok.text in (")", "]"):
                depth -= 1
                stmt_buf.append(tok)
                idx += 1
                continue
            if tok.text == ";" and depth == 0:
                if not _record_candidate(stmt_buf, None):
                    return None
                stmt_buf = []
                idx += 1
                continue
            if tok.text == "{" and depth == 0:
                brace_depth = 1
                k = idx + 1
                while k < n and brace_depth > 0:
                    if tokens[k].kind == "delim":
                        if tokens[k].text == "{":
                            brace_depth += 1
                        elif tokens[k].text == "}":
                            brace_depth -= 1
                    k += 1
                if brace_depth != 0:
                    return None
                if ext in (".ts", ".tsx") and any(t.text == "function" for t in stmt_buf):
                    # A type literal may precede the body, e.g. f(): {x: number} { return ... }.
                    # Only treat a block as the body once the return type is unambiguous.
                    if stmt_buf[-1].text in (":", "<", "|", "&", "extends", "keyof", ",", "="):
                        stmt_buf.extend(tokens[idx:k])
                        idx = k
                        continue
                    # A continuation after an unclassified block may still be part of
                    # the type. Do not hash that block as the implementation.
                    if k < n and tokens[k].text in ("{", "|", "&", "[", ">", ",", "?", ":", "extends"):
                        return None
                body_slice = tokens[idx + 1 : k - 1]
                if not _record_candidate(stmt_buf, body_slice):
                    return None
                stmt_buf = []
                idx = k
                if idx < n and tokens[idx].kind == "delim" and tokens[idx].text == ";":
                    idx += 1
                continue

        stmt_buf.append(tok)
        idx += 1

    if stmt_buf:
        if is_go or is_js_ts:
            if not _record_candidate(stmt_buf, None):
                return None
        else:
            # Trailing unterminated tokens at EOF in C/C++/Rust/Java indicate incomplete or macro syntax
            core_rem = _strip_leading_attributes(stmt_buf)
            if core_rem:
                return None

    return decls


class GenericSymbolAnalyzer:
    analyzer_id = "symbol_sig"
    analyzer_version = "2"
    _EXTS = (*_JS_TS_EXTS, ".rs", ".go", ".c", ".h", ".cc", ".cpp", ".hpp", ".java")

    def supports(self, rel_path: str, anchor_kind: str) -> bool:
        return anchor_kind == "symbol_sig" and rel_path.casefold().endswith(self._EXTS)

    def parse(self, source: bytes, rel_path: str) -> ParsedFile:
        text, fsha, err = _decode_bounded_utf8(
            source, analyzer_id=self.analyzer_id, analyzer_version=self.analyzer_version
        )
        if err is not None or text is None:
            return err  # type: ignore[return-value]
        low = rel_path.casefold()
        ext = next((e for e in self._EXTS if low.endswith(e)), "")
        tokens = _tokenize_c_family_checked(text, ext=ext)
        if tokens is None:
            return ParsedFile(self.analyzer_id, self.analyzer_version, "unknown", "lexical_or_delimiter_ambiguity", fsha)
        decls = _extract_token_declarations(tokens, ext=ext)
        if decls is None:
            return ParsedFile(self.analyzer_id, self.analyzer_version, "unknown", "unparsed_top_level_syntax", fsha)
        return ParsedFile(self.analyzer_id, self.analyzer_version, "ok", "", fsha, decls)

    def extract(self, parsed: ParsedFile, selector: tuple[str, ...]) -> SnapshotResult:
        if parsed.status != "ok" or not isinstance(parsed.payload, dict):
            return SnapshotResult(
                "unknown",
                parsed.reason or "parse_failed",
                self.analyzer_id,
                self.analyzer_version,
                parsed.file_sha256,
            )
        if len(selector) != 1:
            return SnapshotResult(
                "unknown",
                "nested_selector_requires_ast_plugin",
                self.analyzer_id,
                self.analyzer_version,
                parsed.file_sha256,
            )
        name = selector[0]
        matches: list[tuple[str, str, str, int]] = parsed.payload.get(name, [])
        if not matches:
            return SnapshotResult(
                "missing",
                "symbol_not_found",
                self.analyzer_id,
                self.analyzer_version,
                parsed.file_sha256,
            )
        if len(matches) > 1:
            return SnapshotResult(
                "unknown",
                "overload_or_duplicate_symbol",
                self.analyzer_id,
                self.analyzer_version,
                parsed.file_sha256,
            )
        kw, sig_stream, body_stream, disp_len = matches[0]
        sig_hash = _sha256_text(sig_stream)
        body_hash = _sha256_text(body_stream)
        meta = {
            "decl_kind": kw,
            "header_len": disp_len,
            "kind": "symbol_sig",
        }
        return SnapshotResult(
            status="ok",
            reason="",
            analyzer_id=self.analyzer_id,
            analyzer_version=self.analyzer_version,
            file_sha256=parsed.file_sha256,
            sig_hash=sig_hash,
            body_hash=body_hash,
            signature_json=_bounded_json(meta),
        )


# ---------------------------------------------------------------------------
# Pluggable Registry, Per-Request Verification Cache, and 4-Valued Comparator
# ---------------------------------------------------------------------------

class _JsTsSymbolAnalyzer(GenericSymbolAnalyzer):
    # v2 digests lost ASI line breaks and could hash an object return type as the body.
    analyzer_version = "3"
    _EXTS = _JS_TS_EXTS


_ANALYZER_REGISTRY: list[StructuralAnalyzer] = [
    PythonAstAnalyzer(),
    ConfigKeyAnalyzer(),
    _JsTsSymbolAnalyzer(),
    GenericSymbolAnalyzer(),
]


def register_structural_analyzer(analyzer: StructuralAnalyzer, *, prepend: bool = True) -> None:
    """Register a custom `StructuralAnalyzer` (e.g. Tree-sitter or LSP adapter)."""
    if not isinstance(analyzer, StructuralAnalyzer):
        raise TypeError("analyzer must implement StructuralAnalyzer protocol (supports, parse, extract)")
    if prepend:
        _ANALYZER_REGISTRY.insert(0, analyzer)
    else:
        _ANALYZER_REGISTRY.append(analyzer)


def unregister_structural_analyzer(analyzer_id: str) -> int:
    """Remove registered analyzers with `analyzer_id` (primarily for isolated plugin tests)."""
    before = len(_ANALYZER_REGISTRY)
    _ANALYZER_REGISTRY[:] = [a for a in _ANALYZER_REGISTRY if a.analyzer_id != analyzer_id]
    return before - len(_ANALYZER_REGISTRY)


def resolve_analyzer(rel_path: str, anchor_kind: str) -> StructuralAnalyzer | None:
    for analyzer in _ANALYZER_REGISTRY:
        if analyzer.supports(rel_path, anchor_kind):
            return analyzer
    return None


class VerificationCache:
    """Per-request bounded file & AST parse cache avoiding repeated I/O and `ast.parse` calls."""

    def __init__(self) -> None:
        self._structural_files: dict[str, tuple[str, bytes, str]] = {}
        self._blob_hashes: dict[str, tuple[str, str, str]] = {}
        self._parsed: dict[tuple[str, str, str], ParsedFile] = {}

    def read_structural_file(self, target: Path) -> tuple[str, bytes, str]:
        """Read at most `MAX_STRUCTURAL_FILE_BYTES + 1` bytes; never retain oversized file buffers."""
        key = str(target)
        cached = self._structural_files.get(key)
        if cached is not None:
            return cached
        try:
            with target.open("rb") as fh:
                chunk = fh.read(MAX_STRUCTURAL_FILE_BYTES + 1)
        except OSError:
            res = ("unreadable", b"", "")
            self._structural_files[key] = res
            return res
        if len(chunk) > MAX_STRUCTURAL_FILE_BYTES:
            res = ("too_large", b"", "")
            self._structural_files[key] = res
            return res
        fsha = compute_file_sha256(chunk)
        res = ("ok", chunk, fsha)
        self._structural_files[key] = res
        return res

    def hash_file_blob(self, target: Path) -> tuple[str, str, str]:
        """Return `(status, git_blob_sha1, lf_file_sha256)` using cached small bytes or O(1)-memory streaming."""
        key = str(target)
        cached_blob = self._blob_hashes.get(key)
        if cached_blob is not None:
            return cached_blob
        cached_struct = self._structural_files.get(key)
        if cached_struct is not None and cached_struct[0] == "ok":
            norm = normalize_lf_bytes(cached_struct[1])
            blob_sha1 = hashlib.sha1(f"blob {len(norm)}\0".encode("ascii") + norm).hexdigest()
            res = ("ok", blob_sha1, cached_struct[2])
            self._blob_hashes[key] = res
            return res
        res = hash_file_blob_stream(target)
        self._blob_hashes[key] = res
        return res

    def parse_file(self, target: Path, rel_path: str, analyzer: StructuralAnalyzer) -> ParsedFile:
        st, raw, _fsha = self.read_structural_file(target)
        if st == "unreadable":
            return ParsedFile(analyzer.analyzer_id, analyzer.analyzer_version, "unknown", "unreadable", "")
        if st == "too_large":
            return ParsedFile(analyzer.analyzer_id, analyzer.analyzer_version, "unknown", "file_exceeds_size_cap", "")
        pkey = (str(target), analyzer.analyzer_id, analyzer.analyzer_version)
        cached = self._parsed.get(pkey)
        if cached is not None:
            return cached
        try:
            parsed = analyzer.parse(raw, rel_path)
        except (RecursionError, UnicodeError, MemoryError):
            parsed = ParsedFile(analyzer.analyzer_id, analyzer.analyzer_version, "unknown", "analyzer_resource_limit", "")
        self._parsed[pkey] = parsed
        return parsed


def extract_live_structural_snapshot(
    target: Path,
    rel_path: str,
    anchor_kind: str,
    selector: tuple[str, ...],
    *,
    cache: VerificationCache | None = None,
) -> SnapshotResult:
    analyzer = resolve_analyzer(rel_path, anchor_kind)
    if analyzer is None:
        return SnapshotResult("unknown", "no_registered_analyzer", "", "", "")
    eff_cache = cache if cache is not None else VerificationCache()
    parsed = eff_cache.parse_file(target, rel_path, analyzer)
    try:
        return analyzer.extract(parsed, selector)
    except (RecursionError, UnicodeError, MemoryError):
        return SnapshotResult(
            "unknown",
            "analyzer_resource_limit",
            analyzer.analyzer_id,
            analyzer.analyzer_version,
            parsed.file_sha256,
        )


def _diff_signature_metadata(old_json: str, new_json: str) -> dict:
    """Return strictly allowlisted structural metadata field names that changed (never raw free-text values)."""
    try:
        old_obj = json.loads(old_json) if old_json else {}
        new_obj = json.loads(new_json) if new_json else {}
    except json.JSONDecodeError:
        return {"changed_fields": ["signature_json"]}
    if not isinstance(old_obj, dict) or not isinstance(new_obj, dict):
        return {"changed_fields": ["signature_json"]}
    changed_allowed: list[str] = []
    saw_other_diff = False
    for k in sorted(set(old_obj) | set(new_obj)):
        if old_obj.get(k) != new_obj.get(k):
            if k in _ALLOWED_SIG_META_KEYS:
                changed_allowed.append(k)
            else:
                saw_other_diff = True
    if saw_other_diff and not changed_allowed:
        changed_allowed.append("signature")
    return {"changed_fields": changed_allowed}


def compare_structural_anchor(
    anchor: dict,
    target: Path,
    *,
    cache: VerificationCache | None = None,
) -> dict:
    """Evaluate a persisted structural anchor with `file_sha256` fast-path and 4-valued verdict."""
    rel_path = anchor.get("rel_path", "")
    kind = anchor.get("anchor_kind", "")
    try:
        sel_list = decode_selector_json(anchor.get("selector_json") or "[]")
    except ValueError:
        return {
            "verdict": "UNKNOWN",
            "status": "anchor_unknown",
            "reason": "invalid_selector_json",
            "delta": {},
        }
    if not sel_list:
        return {
            "verdict": "UNKNOWN",
            "status": "anchor_unknown",
            "reason": "empty_structural_selector",
            "delta": {},
        }

    analyzer = resolve_analyzer(rel_path, kind)
    if analyzer is None:
        return {
            "verdict": "UNKNOWN",
            "status": "anchor_unknown",
            "reason": "no_registered_analyzer",
            "delta": {},
        }
    rec_aid = anchor.get("analyzer_id") or ""
    rec_aver = anchor.get("analyzer_version") or ""
    if (rec_aid and rec_aid != analyzer.analyzer_id) or (rec_aver and rec_aver != analyzer.analyzer_version):
        return {
            "verdict": "UNKNOWN",
            "status": "anchor_unknown",
            "reason": "analyzer_version_mismatch",
            "delta": {"expected": f"{rec_aid}@{rec_aver}", "active": f"{analyzer.analyzer_id}@{analyzer.analyzer_version}"},
        }

    eff_cache = cache if cache is not None else VerificationCache()
    st, _raw, live_fsha = eff_cache.read_structural_file(target)
    if st == "unreadable":
        return {
            "verdict": "UNKNOWN",
            "status": "anchor_unknown",
            "reason": "unreadable",
            "delta": {},
        }
    if st == "too_large":
        return {
            "verdict": "UNKNOWN",
            "status": "anchor_unknown",
            "reason": "file_exceeds_size_cap",
            "delta": {},
        }

    # Fast-path: identical LF-normalized file SHA-256 -> O(1) VALID with zero AST parse!
    rec_fsha = anchor.get("file_sha256") or ""
    if rec_fsha and rec_fsha == live_fsha:
        return {
            "verdict": "VALID",
            "status": "ok",
            "reason": "",
            "delta": {},
        }

    parsed = eff_cache.parse_file(target, rel_path, analyzer)
    try:
        observed = analyzer.extract(parsed, tuple(sel_list))
    except (RecursionError, UnicodeError, MemoryError):
        return {
            "verdict": "UNKNOWN",
            "status": "anchor_unknown",
            "reason": "analyzer_resource_limit",
            "delta": {},
        }
    if observed.status == "unknown":
        return {
            "verdict": "UNKNOWN",
            "status": "anchor_unknown",
            "reason": observed.reason or "parse_or_dialect_abstain",
            "delta": {},
        }
    if observed.status == "missing":
        return {
            "verdict": "CONTRACT_BROKEN",
            "status": "anchor_missing",
            "reason": observed.reason or "symbol_not_found",
            "delta": {"missing_selector": sel_list},
        }

    rec_sig = anchor.get("sig_hash") or ""
    rec_body = anchor.get("body_hash") or ""
    if observed.sig_hash != rec_sig:
        return {
            "verdict": "CONTRACT_BROKEN",
            "status": "anchor_changed",
            "reason": "signature_changed",
            "delta": _diff_signature_metadata(anchor.get("signature_json") or "", observed.signature_json),
        }
    if observed.body_hash != rec_body:
        return {
            "verdict": "BODY_DRIFT",
            "status": "anchor_changed",
            "reason": "body_implementation_changed",
            "delta": {"signature_preserved": True},
        }
    return {
        "verdict": "VALID",
        "status": "ok",
        "reason": "",
        "delta": {},
    }
