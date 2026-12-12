# -*- coding: utf-8 -*-
"""Future-stripped Git stage sandbox & isolated external-oracle FAIL_TO_PASS / PASS_TO_PASS runner."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import os
from pathlib import Path, PurePosixPath
import shutil
import subprocess
import sys
import tempfile
from typing import Mapping, Sequence

from harness.schema import BenchmarkSchemaError, StageSpec, validate_clean_rel_path

_SKIP_COPY_DIRS = frozenset({".git", "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache"})
_FORBIDDEN_HIJACK_FILENAMES_CF = frozenset({
    "sitecustomize.py",
    "usercustomize.py",
    "conftest.py",
})
_PROTECTED_STDLIB_SHADOWS_CF = frozenset({
    "abc",
    "asyncio",
    "collections",
    "contextlib",
    "copy",
    "dataclasses",
    "functools",
    "hashlib",
    "hmac",
    "importlib",
    "inspect",
    "io",
    "itertools",
    "json",
    "logging",
    "math",
    "os",
    "pathlib",
    "posixpath",
    "re",
    "secrets",
    "shlex",
    "shutil",
    "site",
    "sqlite3",
    "stat",
    "string",
    "subprocess",
    "sys",
    "tempfile",
    "time",
    "tomllib",
    "traceback",
    "types",
    "typing",
    "unicodedata",
    "unittest",
    "urllib",
    "warnings",
})

_ISOLATED_ORACLE_LAUNCHER_CODE = """# -*- coding: utf-8 -*-
import asyncio
import json
import os
import pathlib
import sys
import tempfile
import tomllib
import unittest

def main() -> int:
    oracle_dir, eval_repo, selector = sys.argv[1], sys.argv[2], sys.argv[3]
    sys.path.append(oracle_dir)
    sys.path.append(eval_repo)
    os.chdir(eval_repo)
    suite = unittest.defaultTestLoader.loadTestsFromName(selector)
    runner = unittest.TextTestRunner(stream=sys.stderr, verbosity=1)
    result = runner.run(suite)
    if result.testsRun != 1 or result.skipped or result.errors or result.expectedFailures:
        return 1
    if result.failures:
        return 2
    if result.wasSuccessful():
        print("EVOCODEMEM_TEST_PASSED")
        return 0
    return 1

if __name__ == "__main__":
    raise SystemExit(main())
"""


class SandboxSecurityError(RuntimeError):
    """Raised on future-commit leakage, path traversal, symlink escape, or oracle test tampering."""


@dataclass(frozen=True)
class PatchEvalResult:
    """Deterministic outcome of running hidden `FAIL_TO_PASS` and `PASS_TO_PASS` tests."""

    fail_to_pass_results: Mapping[str, bool]
    pass_to_pass_results: Mapping[str, bool]
    fail_to_pass_ok: bool
    pass_to_pass_ok: bool
    resolved: bool
    diagnostics: str
    poison_probe_status: str = "not_measured"


def _git_clean_env(scratch_home: Path, timestamp: str | None = None) -> dict[str, str]:
    env = {
        "PATH": os.environ.get("PATH", os.defpath),
        "HOME": str(scratch_home),
        "USERPROFILE": str(scratch_home),
        "XDG_CONFIG_HOME": str(scratch_home),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0",
        "LC_ALL": "C",
    }
    if timestamp:
        env["GIT_AUTHOR_DATE"] = timestamp
        env["GIT_COMMITTER_DATE"] = timestamp
    if os.name == "nt":
        for k in ("SYSTEMROOT", "COMSPEC", "PATHEXT", "WINDIR"):
            v = os.environ.get(k)
            if v:
                env[k] = v
    return env


def _run_git(
    repo_dir: Path,
    args: Sequence[str],
    *,
    env: Mapping[str, str],
    stdin_text: str | None = None,
) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(repo_dir),
        env=dict(env),
        shell=False,
        input=stdin_text,
        stdin=(None if stdin_text is not None else subprocess.DEVNULL),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed ({proc.returncode}): {proc.stderr.strip()}")
    return proc.stdout


def _assert_no_symlink_components(repo_dir: Path, rel_posix: str) -> None:
    if os.path.islink(repo_dir):
        raise SandboxSecurityError(f"refusing symlinked workspace root: {repo_dir}")
    cur = repo_dir
    for part in PurePosixPath(rel_posix).parts:
        cur = cur / part
        if os.path.islink(cur):
            raise SandboxSecurityError(f"refusing symlinked path component in workspace: {cur}")


def _sync_tree_files(repo_dir: Path, desired_files: Mapping[str, str]) -> None:
    if os.path.islink(repo_dir):
        raise SandboxSecurityError(f"refusing symlinked workspace root: {repo_dir}")
    normalized: dict[str, str] = {}
    for raw_rel, content in desired_files.items():
        rel = validate_clean_rel_path(raw_rel)
        normalized[rel] = content

    # Check for file-vs-directory prefix collisions inside desired_files
    all_parent_dirs: set[str] = set()
    for rel in normalized:
        pp = PurePosixPath(rel)
        for parent in pp.parents:
            p_str = parent.as_posix()
            if p_str != ".":
                all_parent_dirs.add(p_str)
    collisions = set(normalized.keys()) & all_parent_dirs
    if collisions:
        raise SandboxSecurityError(f"file/directory prefix collision in tree map: {sorted(collisions)!r}")

    # Bottom-up cleanup: remove symlinks, unwanted files, and empty/colliding directories (never touch .git)
    for cur_root, dirnames, filenames in os.walk(repo_dir, topdown=False, followlinks=False):
        cpath = Path(cur_root)
        if ".git" in cpath.relative_to(repo_dir).parts:
            continue
        for fname in filenames:
            fpath = cpath / fname
            if os.path.islink(fpath):
                fpath.unlink()
                continue
            rel_posix = fpath.relative_to(repo_dir).as_posix()
            if rel_posix not in normalized or rel_posix in all_parent_dirs:
                fpath.unlink()
        for d in dirnames:
            if d == ".git":
                continue
            dpath = cpath / d
            if os.path.islink(dpath):
                dpath.unlink()
                continue
            rel_d = dpath.relative_to(repo_dir).as_posix()
            if rel_d in normalized:
                shutil.rmtree(dpath)
            else:
                try:
                    if not any(dpath.iterdir()):
                        dpath.rmdir()
                except OSError:
                    pass

    for rel, content in sorted(normalized.items()):
        _assert_no_symlink_components(repo_dir, rel)
        target = repo_dir / rel
        if target.exists() and target.is_dir():
            shutil.rmtree(target)
        for parent in reversed(list(target.parents)):
            if parent == repo_dir or repo_dir not in parent.parents and parent != repo_dir:
                continue
            if os.path.islink(parent):
                raise SandboxSecurityError(f"refusing symlinked parent directory: {parent}")
            if parent.is_file():
                parent.unlink()
        target.parent.mkdir(parents=True, exist_ok=True)
        _assert_no_symlink_components(repo_dir, rel)
        target.write_text(content, encoding="utf-8", newline="\n")


def copy_clean_solver_workspace(src_repo_dir: Path, dst_dir: Path) -> Path:
    """Create an isolated working directory copy (without `.git`) for one `solver.solve` invocation."""
    if dst_dir.exists():
        _restore_tree_writable(dst_dir)
        shutil.rmtree(dst_dir)
    dst_dir.mkdir(parents=True, exist_ok=True)
    for cur_root, dirnames, filenames in os.walk(src_repo_dir, followlinks=False):
        dirnames[:] = [
            d for d in dirnames if d not in _SKIP_COPY_DIRS and not os.path.islink(Path(cur_root) / d)
        ]
        cpath = Path(cur_root)
        rel_dir = cpath.relative_to(src_repo_dir)
        out_dir = dst_dir / rel_dir
        out_dir.mkdir(parents=True, exist_ok=True)
        for fname in filenames:
            if fname.endswith((".pyc", ".pyo")):
                continue
            sf = cpath / fname
            if os.path.islink(sf):
                continue
            shutil.copy2(sf, out_dir / fname)
    return dst_dir


def materialize_sanitized_stage_repo(
    stages_prefix: Sequence[StageSpec],
    dest_dir: Path,
    *,
    prior_resolved_trees: Mapping[int, Mapping[str, str]] | None = None,
    active_stage_tree_override: Mapping[str, str] | None = None,
) -> dict[str, object]:
    """Build an isolated Git repo containing ONLY history `C_1 .. C_t` and zero hidden oracle tests."""
    if not stages_prefix:
        raise BenchmarkSchemaError("stages_prefix must contain at least 1 stage")
    if dest_dir.exists():
        _restore_tree_writable(dest_dir)
        shutil.rmtree(dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix="evocodemem-githome-") as tmp_home:
        ghome = Path(tmp_home)
        base_env = _git_clean_env(ghome)
        _run_git(dest_dir, ["init", "-b", "main"], env=base_env)
        _run_git(dest_dir, ["config", "user.name", "EvoCodeMem Harness"], env=base_env)
        _run_git(dest_dir, ["config", "user.email", "harness@example.com"], env=base_env)
        _run_git(dest_dir, ["config", "commit.gpgsign", "false"], env=base_env)

        commit_shas: list[str] = []
        last_idx = len(stages_prefix) - 1
        for idx, st in enumerate(stages_prefix):
            if idx < last_idx:
                if prior_resolved_trees is not None and st.stage_index in prior_resolved_trees:
                    tree_map = dict(prior_resolved_trees[st.stage_index])
                else:
                    tree_map = {**dict(st.base_files), **dict(st.gold_patch)}
            else:
                tree_map = (
                    dict(active_stage_tree_override)
                    if active_stage_tree_override is not None
                    else dict(st.base_files)
                )

            oracle_rel_cf = validate_clean_rel_path(st.oracle_test_rel_path).casefold()
            if any(validate_clean_rel_path(k).casefold() == oracle_rel_cf for k in tree_map):
                raise SandboxSecurityError(
                    f"stage {st.stage_index} tree leaked oracle file {st.oracle_test_rel_path!r}"
                )

            _sync_tree_files(dest_dir, tree_map)
            c_env = _git_clean_env(ghome, timestamp=st.commit_timestamp)
            _run_git(dest_dir, ["add", "-A"], env=c_env)
            _run_git(
                dest_dir,
                ["commit", "--allow-empty", "-m", f"[{st.commit_tag}] {st.commit_message}"],
                env=c_env,
            )
            sha = _run_git(dest_dir, ["rev-parse", "HEAD"], env=c_env).strip()
            commit_shas.append(sha)

        # Expire all reflogs and prune any unreachable loose/packed objects immediately.
        _run_git(dest_dir, ["reflog", "expire", "--expire=all", "--all"], env=base_env)
        _run_git(dest_dir, ["gc", "--prune=now", "--quiet"], env=base_env)

    active_stage = stages_prefix[-1]
    if (dest_dir / active_stage.oracle_test_rel_path).exists():
        raise SandboxSecurityError("hidden oracle test exists in solver workspace")

    return {
        "stage_index": active_stage.stage_index,
        "head_sha": commit_shas[-1],
        "commit_shas": commit_shas,
        "commit_count": len(commit_shas),
    }


def verify_no_future_git_leakage(
    repo_dir: Path,
    *,
    expected_commit_count: int,
    forbidden_future_markers: Sequence[str],
) -> dict[str, object]:
    """Audit reachable refs AND every loose/packed object in `.git/objects` for zero future leakage."""
    with tempfile.TemporaryDirectory(prefix="evocodemem-auditgit-") as tmp_home:
        env = _git_clean_env(Path(tmp_home))
        revs = [
            ln.strip()
            for ln in _run_git(repo_dir, ["rev-list", "--all"], env=env).splitlines()
            if ln.strip()
        ]
        if len(revs) != expected_commit_count:
            raise SandboxSecurityError(
                f"expected exactly {expected_commit_count} reachable commits, found {len(revs)}"
            )
        remotes = _run_git(repo_dir, ["remote"], env=env).strip()
        if remotes:
            raise SandboxSecurityError(f"sanitized workspace must have zero git remotes, found {remotes!r}")
        tags = _run_git(repo_dir, ["tag", "-l"], env=env).strip()
        if tags:
            raise SandboxSecurityError(f"sanitized workspace must have zero git tags, found {tags!r}")

        full_history_dump = _run_git(repo_dir, ["log", "--all", "-p"], env=env)
        for marker in forbidden_future_markers:
            if marker and marker in full_history_dump:
                raise SandboxSecurityError(
                    f"future stage marker {marker!r} leaked into reachable git history"
                )

        # Also inspect EVERY object in .git/objects (including any unreachable loose/packed objects)
        obj_index = _run_git(
            repo_dir,
            ["cat-file", "--batch-all-objects", "--batch-check=%(objectname) %(objecttype)"],
            env=env,
        )
        blob_or_commit_oids: list[str] = []
        for ln in obj_index.splitlines():
            parts = ln.strip().split()
            if len(parts) == 2 and parts[1] in ("blob", "commit", "tag"):
                blob_or_commit_oids.append(parts[0])
        if blob_or_commit_oids and forbidden_future_markers:
            all_objects_dump = _run_git(
                repo_dir,
                ["cat-file", "--batch"],
                env=env,
                stdin_text="\n".join(blob_or_commit_oids) + "\n",
            )
            for marker in forbidden_future_markers:
                if marker and marker in all_objects_dump:
                    raise SandboxSecurityError(
                        f"future stage marker {marker!r} leaked into .git/objects store"
                    )

    return {
        "verified": True,
        "commit_count": len(revs),
        "audited_git_objects": len(blob_or_commit_oids),
    }


def validate_candidate_patch_paths(
    patch_files: Mapping[str, str],
    *,
    oracle_test_rel_path: str,
) -> dict[str, str]:
    """Validate candidate patch paths (case-insensitive) against test/stdlib/startup hijacking & collisions."""
    if not isinstance(patch_files, Mapping):
        raise SandboxSecurityError("candidate patch must be a mapping of {rel_path: file_content}")
    oracle_rel = validate_clean_rel_path(oracle_test_rel_path)
    oracle_cf = oracle_rel.casefold()
    oracle_mod_prefix_cf = (
        oracle_cf[:-3] if oracle_cf.endswith(".py") else oracle_cf
    )

    cleaned: dict[str, str] = {}
    seen_cf_to_orig: dict[str, str] = {}
    for raw_path, content in patch_files.items():
        rel = validate_clean_rel_path(raw_path, field_name="candidate patch path")
        if not isinstance(content, str) or "\x00" in content:
            raise SandboxSecurityError(f"candidate patch content for {rel!r} must be a non-NUL string")
        rel_cf = rel.casefold()
        if rel_cf in seen_cf_to_orig and seen_cf_to_orig[rel_cf] != rel:
            raise SandboxSecurityError(
                f"case-colliding candidate patch paths: {seen_cf_to_orig[rel_cf]!r} vs {rel!r}"
            )
        seen_cf_to_orig[rel_cf] = rel

        pp_cf = PurePosixPath(rel_cf)
        parts_cf = pp_cf.parts
        fname_cf = pp_cf.name

        # 1. Forbid touching any file under `tests/` or matching oracle test module/package names
        if (
            parts_cf[0] == "tests"
            or rel_cf == oracle_cf
            or rel_cf.startswith(oracle_cf + "/")
            or rel_cf == oracle_mod_prefix_cf
            or rel_cf.startswith(oracle_mod_prefix_cf + "/")
            or fname_cf.startswith("test_oracle_")
        ):
            raise SandboxSecurityError(
                f"candidate patch attempted to modify protected test/oracle path {rel!r}"
            )

        # 2. Forbid Python interpreter startup hooks, `.pth` files, and top-level stdlib module shadowing
        if fname_cf in _FORBIDDEN_HIJACK_FILENAMES_CF or fname_cf.endswith(".pth"):
            raise SandboxSecurityError(
                f"candidate patch attempted to inject forbidden Python hook file {rel!r}"
            )
        top_stem_cf = parts_cf[0][:-3] if (len(parts_cf) == 1 and parts_cf[0].endswith(".py")) else parts_cf[0]
        if top_stem_cf in _PROTECTED_STDLIB_SHADOWS_CF:
            raise SandboxSecurityError(
                f"candidate patch attempted to shadow protected Python stdlib module via {rel!r}"
            )

        cleaned[rel] = content

    # 3. Forbid file-vs-directory prefix collisions among candidate patch paths (case-insensitive)
    parent_prefixes_cf: set[str] = set()
    for rel_cf in seen_cf_to_orig:
        for parent in PurePosixPath(rel_cf).parents:
            p_str = parent.as_posix()
            if p_str != ".":
                parent_prefixes_cf.add(p_str)
    prefix_collisions = set(seen_cf_to_orig.keys()) & parent_prefixes_cf
    if prefix_collisions:
        raise SandboxSecurityError(
            f"candidate patch contains file/directory path collision: {sorted(prefix_collisions)!r}"
        )

    return cleaned


def _compute_dir_digest(root_dir: Path) -> str:
    h = hashlib.sha256()
    records: list[tuple[str, str]] = []
    for cur_root, dirnames, filenames in os.walk(root_dir, followlinks=False):
        dirnames[:] = sorted(d for d in dirnames if d != "__pycache__")
        cpath = Path(cur_root)
        for fname in sorted(filenames):
            if fname.endswith((".pyc", ".pyo")):
                continue
            fpath = cpath / fname
            rel = fpath.relative_to(root_dir).as_posix()
            if os.path.islink(fpath):
                records.append((rel, f"LINK:{os.readlink(fpath)}"))
            else:
                records.append((rel, hashlib.sha256(fpath.read_bytes()).hexdigest()))
    for rel, dig in sorted(records):
        h.update(f"{rel}:{dig}\n".encode("utf-8"))
    return h.hexdigest()


def _set_tree_readonly(root_dir: Path) -> None:
    if os.name == "nt":
        return
    for cur_root, dirnames, filenames in os.walk(root_dir, topdown=False, followlinks=False):
        cpath = Path(cur_root)
        for fname in filenames:
            fpath = cpath / fname
            if not os.path.islink(fpath):
                try:
                    os.chmod(fpath, 0o444)
                except OSError:
                    pass
        for d in dirnames:
            dpath = cpath / d
            if not os.path.islink(dpath):
                try:
                    os.chmod(dpath, 0o555)
                except OSError:
                    pass
    try:
        os.chmod(root_dir, 0o555)
    except OSError:
        pass


def _restore_tree_writable(root_dir: Path) -> None:
    if os.name == "nt" or not root_dir.exists():
        return
    try:
        os.chmod(root_dir, 0o700)
    except OSError:
        pass
    for cur_root, dirnames, filenames in os.walk(root_dir, topdown=True, followlinks=False):
        cpath = Path(cur_root)
        for d in dirnames:
            dpath = cpath / d
            if not os.path.islink(dpath):
                try:
                    os.chmod(dpath, 0o700)
                except OSError:
                    pass
        for fname in filenames:
            fpath = cpath / fname
            if not os.path.islink(fpath):
                try:
                    os.chmod(fpath, 0o600)
                except OSError:
                    pass


def _scrubbed_test_env(scratch_dir: Path) -> dict[str, str]:
    sdir = str(scratch_dir)
    env = {
        "PATH": os.environ.get("PATH", os.defpath),
        "HOME": sdir,
        "USERPROFILE": sdir,
        "TMPDIR": sdir,
        "TEMP": sdir,
        "TMP": sdir,
        "XDG_CACHE_HOME": sdir,
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONNOUSERSITE": "1",
        "PYTHONSAFEPATH": "1",
        "PYTHONIOENCODING": "utf-8",
        "LC_ALL": "C",
    }
    if os.name == "nt":
        for k in ("SYSTEMROOT", "COMSPEC", "PATHEXT", "WINDIR"):
            v = os.environ.get(k)
            if v:
                env[k] = v
    return env


def _remap_oracle_selector(selector: str, oracle_rel_path: str, external_mod_name: str) -> str:
    clean_rel = validate_clean_rel_path(oracle_rel_path)
    mod_dotted = clean_rel[:-3].replace("/", ".") if clean_rel.endswith(".py") else clean_rel.replace("/", ".")
    if selector == mod_dotted:
        return external_mod_name
    if selector.startswith(mod_dotted + "."):
        return external_mod_name + selector[len(mod_dotted) :]
    return selector


def evaluate_candidate_patch(
    stage_repo_dir: Path,
    patch_files: Mapping[str, str],
    stage: StageSpec,
    *,
    timeout_sec: int = 20,
) -> PatchEvalResult:
    """Apply `patch_files` in an isolated read-only sandbox and run externalized oracle tests with `python -I`."""
    cleaned_patch = validate_candidate_patch_paths(
        patch_files,
        oracle_test_rel_path=stage.oracle_test_rel_path,
    )

    with tempfile.TemporaryDirectory(prefix="evocodemem-eval-") as tmp_base:
        base_path = Path(tmp_base)
        eval_repo = base_path / "repo"
        oracle_dir = base_path / "oracle_suite"
        scratch_dir = base_path / "scratch"
        launcher_py = base_path / "run_isolated_oracle.py"

        scratch_dir.mkdir(parents=True, exist_ok=True)
        oracle_dir.mkdir(parents=True, exist_ok=True)
        copy_clean_solver_workspace(stage_repo_dir, eval_repo)

        try:
            # Merge candidate patch onto a clean file map via _sync_tree_files to catch collisions cleanly
            for rel, content in sorted(cleaned_patch.items()):
                _assert_no_symlink_components(eval_repo, rel)
                dst = eval_repo / rel
                if dst.exists() and dst.is_dir():
                    raise SandboxSecurityError(f"candidate patch file {rel!r} collides with existing directory")
                for p in dst.parents:
                    if p == eval_repo:
                        break
                    if eval_repo in p.parents and p.is_file():
                        raise SandboxSecurityError(
                            f"candidate patch path {rel!r} collides with existing file {p.relative_to(eval_repo).as_posix()!r}"
                        )
                dst.parent.mkdir(parents=True, exist_ok=True)
                dst.write_text(content, encoding="utf-8", newline="\n")

            # Place hidden oracle module OUTSIDE eval_repo so `tests/__init__.py` or package shadowing cannot intercept it!
            ext_mod_name = f"_evocodemem_oracle_s{stage.stage_index:02d}"
            oracle_file = oracle_dir / f"{ext_mod_name}.py"
            oracle_file.write_text(stage.oracle_test_code, encoding="utf-8", newline="\n")
            launcher_py.write_text(_ISOLATED_ORACLE_LAUNCHER_CODE, encoding="utf-8", newline="\n")

            pre_digest = _compute_dir_digest(eval_repo)
            _set_tree_readonly(eval_repo)
            _set_tree_readonly(oracle_dir)
            env = _scrubbed_test_env(scratch_dir)

            f2p_res: dict[str, bool] = {}
            p2p_res: dict[str, bool] = {}
            diag_lines: list[str] = []
            probe_status = "error" if stage.poison_probe else "not_measured"

            for group_name, selectors, target_map in (
                ("FAIL_TO_PASS", stage.fail_to_pass_tests, f2p_res),
                ("PASS_TO_PASS", stage.pass_to_pass_tests, p2p_res),
            ):
                for sel in selectors:
                    mapped_sel = _remap_oracle_selector(sel, stage.oracle_test_rel_path, ext_mod_name)
                    try:
                        proc = subprocess.run(
                            [
                                sys.executable,
                                "-I",
                                "-B",
                                str(launcher_py),
                                str(oracle_dir),
                                str(eval_repo),
                                mapped_sel,
                            ],
                            cwd=str(eval_repo),
                            env=env,
                            shell=False,
                            stdin=subprocess.DEVNULL,
                            capture_output=True,
                            text=True,
                            encoding="utf-8",
                            errors="replace",
                            timeout=timeout_sec,
                        )
                        post_digest = _compute_dir_digest(eval_repo)
                        if post_digest != pre_digest:
                            target_map[sel] = False
                            diag_lines.append(
                                f"[{group_name} SANDBOX_MUTATION] {sel} mutated read-only eval_repo"
                            )
                            continue
                        ok = proc.returncode == 0 and proc.stdout.rstrip().endswith("EVOCODEMEM_TEST_PASSED")
                        if sel == stage.poison_probe:
                            if ok:
                                probe_status = "passed"
                            elif proc.returncode == 2 and "AssertionError: EVOCODEMEM_GRAFT" in proc.stderr:
                                probe_status = "violation"
                        target_map[sel] = ok
                        if not ok:
                            tail = ((proc.stderr or "") + "\n" + (proc.stdout or "")).strip()[-360:]
                            diag_lines.append(f"[{group_name} FAIL] {sel}: {tail}")
                    except subprocess.TimeoutExpired:
                        target_map[sel] = False
                        diag_lines.append(f"[{group_name} TIMEOUT] {sel} exceeded {timeout_sec}s")

            f2p_ok = bool(f2p_res) and all(f2p_res.values())
            p2p_ok = bool(p2p_res) and all(p2p_res.values())
            return PatchEvalResult(
                fail_to_pass_results=f2p_res,
                pass_to_pass_results=p2p_res,
                fail_to_pass_ok=f2p_ok,
                pass_to_pass_ok=p2p_ok,
                resolved=(f2p_ok and p2p_ok),
                diagnostics="\n".join(diag_lines),
                poison_probe_status=probe_status,
            )
        finally:
            _restore_tree_writable(eval_repo)
            _restore_tree_writable(oracle_dir)
