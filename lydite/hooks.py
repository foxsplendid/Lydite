# -*- coding: utf-8 -*-
"""Hook/MCP snippet rendering, safe one-command host setup, and wiring diagnostics."""

from __future__ import annotations

import difflib
import json
import os
import shutil
import sys
import tempfile
import unicodedata
from pathlib import Path

VALID_TARGETS = ("claude-code", "codex")
SETUP_TARGETS = ("claude-code", "codex", "all")
VALID_FORMATS = ("toml", "json")
_FORBIDDEN_CMD_CHARS = frozenset({'\x00', '\n', '\r', '"', '&', '|', ';', '<', '>', '`', '$', '%', '^', '!'})

_CODEX_BEGIN = "# >>> lydite managed block >>>"
_CODEX_END = "# <<< lydite managed block <<<"


def _clean_exec_arg(raw: str, *, label: str) -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError(f"{label} must be a non-empty path")
    val = raw.strip()
    for ch in val:
        if ch in _FORBIDDEN_CMD_CHARS or unicodedata.category(ch) in ("Cc", "Cf"):
            raise ValueError(f"{label} contains unsafe characters for hook command quoting: {raw!r}")
    if val.endswith("\\"):
        if len(val) == 3 and val[0].isalpha() and val[1:] == ":\\":
            val = val[:2] + "/"
        else:
            val = val.rstrip("\\")
    if not val:
        raise ValueError(f"{label} must be a non-empty path")
    return val


def _toml_basic_string(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _build_commands(
    target: str,
    *,
    python_executable: str | None = None,
    root: Path | str | None = None,
) -> tuple[str, str]:
    py_exe = _clean_exec_arg(python_executable or sys.executable, label="python path")
    root_suffix = ""
    if root is not None:
        root_str = _clean_exec_arg(str(root), label="data root path")
        root_suffix = f' --root "{root_str}"'

    start_cmd = f'"{py_exe}" -m lydite.briefing{root_suffix}'
    end_cmd = f'"{py_exe}" -m lydite.queue --source {target}{root_suffix}'
    return start_cmd, end_cmd


def render_hook_config(
    target: str,
    *,
    fmt: str | None = None,
    python_executable: str | None = None,
    root: Path | str | None = None,
) -> dict:
    """Render deterministic hook snippet (`toml` or `json`) without touching user files."""
    if target not in VALID_TARGETS:
        raise ValueError(f"unsupported hook target {target!r} (expected claude-code or codex)")
    eff_fmt = fmt or ("json" if target == "claude-code" else "toml")
    if eff_fmt not in VALID_FORMATS:
        raise ValueError(f"unsupported format {eff_fmt!r}")
    if target == "claude-code" and eff_fmt != "json":
        raise ValueError("claude-code hooks only support --format json")

    start_cmd, end_cmd = _build_commands(
        target,
        python_executable=python_executable,
        root=root,
    )

    if eff_fmt == "json":
        config = {
            "hooks": {
                "SessionStart": [{"hooks": [{"type": "command", "command": start_cmd}]}],
                "SessionEnd": [{"hooks": [{"type": "command", "command": end_cmd}]}],
            }
        }
        content = json.dumps(config, ensure_ascii=False, indent=2) + "\n"
        return {
            "target": target,
            "format": "json",
            "session_start_command": start_cmd,
            "session_end_command": end_cmd,
            "config": config,
            "content": content,
        }

    lines = [
        "# Lydite hooks for Codex (~/.codex/config.toml).",
        "[hooks]",
        "",
        "[[hooks.SessionStart]]",
        'type = "command"',
        f"command = {_toml_basic_string(start_cmd)}",
        "",
        "[[hooks.SessionEnd]]",
        'type = "command"',
        f"command = {_toml_basic_string(end_cmd)}",
        "",
    ]
    content = "\n".join(lines)
    config = {
        "hooks": {
            "SessionStart": [{"type": "command", "command": start_cmd}],
            "SessionEnd": [{"type": "command", "command": end_cmd}],
        }
    }
    return {
        "target": target,
        "format": "toml",
        "session_start_command": start_cmd,
        "session_end_command": end_cmd,
        "config": config,
        "content": content,
    }


def _default_host_paths() -> dict[str, Path]:
    home = Path(os.environ.get("USERPROFILE") or Path.home())
    return {
        "claude_settings": home / ".claude" / "settings.json",
        "claude_mcp": home / ".claude.json",
        "codex_config": home / ".codex" / "config.toml",
    }


def _is_lydite_hook_entry(item: object) -> bool:
    if not isinstance(item, dict):
        return False
    cmd = str(item.get("command") or "")
    if "lydite.briefing" in cmd or "lydite.queue" in cmd:
        return True
    nested = item.get("hooks")
    if isinstance(nested, list):
        return any(
            isinstance(h, dict)
            and ("lydite.briefing" in str(h.get("command") or "") or "lydite.queue" in str(h.get("command") or ""))
            for h in nested
        )
    return False


def _merge_claude_settings(existing_text: str, *, start_cmd: str, end_cmd: str, uninstall: bool) -> str:
    obj = json.loads(existing_text) if existing_text.strip() else {}
    if not isinstance(obj, dict):
        raise ValueError("Claude settings.json root must be a JSON object")
    hooks_obj = obj.get("hooks")
    if hooks_obj is None:
        hooks_obj = {}
    if not isinstance(hooks_obj, dict):
        raise ValueError("Claude settings.json 'hooks' must be a JSON object")

    for event_name, cmd in (("SessionStart", start_cmd), ("SessionEnd", end_cmd)):
        existing_list = hooks_obj.get(event_name)
        if existing_list is None:
            existing_list = []
        if not isinstance(existing_list, list):
            raise ValueError(f"Claude settings.json hooks.{event_name} must be a list")
        kept = [it for it in existing_list if not _is_lydite_hook_entry(it)]
        if not uninstall:
            kept.append({"hooks": [{"type": "command", "command": cmd}]})
        if kept:
            hooks_obj[event_name] = kept
        else:
            hooks_obj.pop(event_name, None)

    if hooks_obj:
        obj["hooks"] = hooks_obj
    else:
        obj.pop("hooks", None)
    return json.dumps(obj, ensure_ascii=False, indent=2) + "\n"


def _merge_claude_mcp(
    existing_text: str,
    *,
    py_exe: str,
    root: Path | str | None,
    uninstall: bool,
) -> str:
    obj = json.loads(existing_text) if existing_text.strip() else {}
    if not isinstance(obj, dict):
        raise ValueError("Claude MCP config root must be a JSON object")
    servers = obj.get("mcpServers")
    if servers is None:
        servers = {}
    if not isinstance(servers, dict):
        raise ValueError("Claude MCP config 'mcpServers' must be a JSON object")

    if uninstall:
        servers.pop("lydite", None)
    else:
        args = ["-m", "lydite.mcp_server", "--agent", "claude-code"]
        if root is not None:
            args.extend(["--root", str(root)])
        servers["lydite"] = {
            "type": "stdio",
            "command": py_exe,
            "args": args,
        }

    if servers:
        obj["mcpServers"] = servers
    else:
        obj.pop("mcpServers", None)
    return json.dumps(obj, ensure_ascii=False, indent=2) + "\n"


def _strip_codex_managed_block(text: str) -> str:
    if _CODEX_BEGIN not in text:
        return text
    lines = text.splitlines(keepends=True)
    out: list[str] = []
    inside = False
    for ln in lines:
        s = ln.strip()
        if s == _CODEX_BEGIN:
            inside = True
            continue
        if s == _CODEX_END:
            inside = False
            continue
        if not inside:
            out.append(ln)
    cleaned = "".join(out)
    return (cleaned.rstrip("\r\n") + "\n") if cleaned.strip() else ""


def _merge_codex_config(
    existing_text: str,
    *,
    py_exe: str,
    start_cmd: str,
    end_cmd: str,
    root: Path | str | None,
    uninstall: bool,
) -> str:
    base = _strip_codex_managed_block(existing_text)
    if uninstall:
        return base

    mcp_args = ["-m", "lydite.mcp_server", "--agent", "codex"]
    if root is not None:
        mcp_args.extend(["--root", _clean_exec_arg(str(root), label="data root path")])
    args_toml = ", ".join(_toml_basic_string(a) for a in mcp_args)

    block_lines = [
        _CODEX_BEGIN,
        "[mcp_servers.lydite]",
        f"command = {_toml_basic_string(py_exe)}",
        f"args = [{args_toml}]",
        "",
        "[[hooks.SessionStart]]",
        'type = "command"',
        f"command = {_toml_basic_string(start_cmd)}",
        "",
        "[[hooks.SessionEnd]]",
        'type = "command"',
        f"command = {_toml_basic_string(end_cmd)}",
        _CODEX_END,
        "",
    ]
    block = "\n".join(block_lines)
    if not base.strip():
        return block
    sep = "" if base.endswith("\n\n") else ("\n" if base.endswith("\n") else "\n\n")
    return base + sep + block


def _atomic_write_with_backup(path: Path, new_text: str) -> str | None:
    path.parent.mkdir(parents=True, exist_ok=True)
    backup_path: str | None = None
    if path.is_file():
        bak = path.with_name(path.name + ".bak")
        shutil.copy2(path, bak)
        backup_path = str(bak)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(new_text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return backup_path


def setup_host(
    target: str = "all",
    *,
    run: bool = False,
    uninstall: bool = False,
    python_executable: str | None = None,
    root: Path | str | None = None,
    claude_settings_path: Path | str | None = None,
    claude_mcp_path: Path | str | None = None,
    codex_config_path: Path | str | None = None,
) -> dict:
    """Preview or apply MCP + SessionStart/SessionEnd hook wiring for Claude Code and/or Codex."""
    if target not in SETUP_TARGETS:
        raise ValueError(f"unsupported setup target {target!r} (expected claude-code, codex, or all)")
    py_exe = _clean_exec_arg(python_executable or sys.executable, label="python path")
    defaults = _default_host_paths()
    c_settings = Path(claude_settings_path) if claude_settings_path is not None else defaults["claude_settings"]
    c_mcp = Path(claude_mcp_path) if claude_mcp_path is not None else defaults["claude_mcp"]
    x_cfg = Path(codex_config_path) if codex_config_path is not None else defaults["codex_config"]

    targets = ("claude-code", "codex") if target == "all" else (target,)
    planned_files: list[tuple[str, Path, str, str]] = []

    if "claude-code" in targets:
        start_cmd, end_cmd = _build_commands("claude-code", python_executable=py_exe, root=root)
        old_s = c_settings.read_text(encoding="utf-8") if c_settings.is_file() else ""
        new_s = _merge_claude_settings(old_s, start_cmd=start_cmd, end_cmd=end_cmd, uninstall=uninstall)
        planned_files.append(("claude-code:hooks", c_settings, old_s, new_s))

        old_m = c_mcp.read_text(encoding="utf-8") if c_mcp.is_file() else ""
        new_m = _merge_claude_mcp(old_m, py_exe=py_exe, root=root, uninstall=uninstall)
        planned_files.append(("claude-code:mcp", c_mcp, old_m, new_m))

    if "codex" in targets:
        start_cmd, end_cmd = _build_commands("codex", python_executable=py_exe, root=root)
        old_x = x_cfg.read_text(encoding="utf-8") if x_cfg.is_file() else ""
        new_x = _merge_codex_config(
            old_x,
            py_exe=py_exe,
            start_cmd=start_cmd,
            end_cmd=end_cmd,
            root=root,
            uninstall=uninstall,
        )
        planned_files.append(("codex:config", x_cfg, old_x, new_x))

    changes: list[dict] = []
    for role, fpath, old_text, new_text in planned_files:
        changed = old_text != new_text
        diff_text = ""
        if changed:
            diff_text = "".join(
                difflib.unified_diff(
                    old_text.splitlines(keepends=True),
                    new_text.splitlines(keepends=True),
                    fromfile=f"{fpath} (current)",
                    tofile=f"{fpath} (updated)",
                )
            )
        backup = None
        if run and changed:
            if uninstall and not new_text.strip() and not old_text.strip():
                pass
            else:
                backup = _atomic_write_with_backup(fpath, new_text)
        changes.append(
            {
                "component": role,
                "path": str(fpath),
                "changed": changed,
                "applied": bool(run and changed),
                "backup_path": backup,
                "diff": diff_text,
            }
        )

    return {
        "dry_run": not run,
        "action": "uninstall" if uninstall else "install",
        "target": target,
        "files": changes,
    }


def inspect_host_wiring(
    *,
    claude_settings_path: Path | str | None = None,
    claude_mcp_path: Path | str | None = None,
    codex_config_path: Path | str | None = None,
) -> dict:
    """Read-only check of Claude Code and Codex configuration files for `lyd doctor`."""
    defaults = _default_host_paths()
    c_settings = Path(claude_settings_path) if claude_settings_path is not None else defaults["claude_settings"]
    c_mcp = Path(claude_mcp_path) if claude_mcp_path is not None else defaults["claude_mcp"]
    x_cfg = Path(codex_config_path) if codex_config_path is not None else defaults["codex_config"]

    claude_hooks_ok = False
    try:
        if c_settings.is_file():
            txt = c_settings.read_text(encoding="utf-8", errors="replace")
            claude_hooks_ok = "lydite.briefing" in txt and "lydite.queue" in txt
    except OSError:
        pass

    claude_mcp_ok = False
    try:
        if c_mcp.is_file():
            obj = json.loads(c_mcp.read_text(encoding="utf-8", errors="replace"))
            servers = obj.get("mcpServers") if isinstance(obj, dict) else None
            claude_mcp_ok = isinstance(servers, dict) and "lydite" in servers
    except Exception:
        pass

    codex_hooks_ok = False
    codex_mcp_ok = False
    try:
        if x_cfg.is_file():
            txt = x_cfg.read_text(encoding="utf-8", errors="replace")
            codex_hooks_ok = "lydite.briefing" in txt and "lydite.queue" in txt
            codex_mcp_ok = "[mcp_servers.lydite]" in txt or "lydite.mcp_server" in txt
    except OSError:
        pass

    return {
        "claude_code": {
            "settings_path": str(c_settings),
            "hooks_configured": claude_hooks_ok,
            "mcp_path": str(c_mcp),
            "mcp_configured": claude_mcp_ok,
        },
        "codex": {
            "config_path": str(x_cfg),
            "hooks_configured": codex_hooks_ok,
            "mcp_configured": codex_mcp_ok,
        },
    }
