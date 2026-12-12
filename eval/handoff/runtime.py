"""Exercise fixed downstream adapters against the actual vendored dependency versions."""

from __future__ import annotations

import hashlib
import importlib
import inspect
import json
import subprocess
import sys
import tempfile
from pathlib import Path


WHEELS = {
    "24.0": "ba0d021a166865d2265246961bec0152ff124de910c5cc39f1156ce3fa7c69dc",
    "26.2.2": "6c69259890176edde144023eb8a77cca6ad103456655a43784092040cc4bc5cc",
    "26.3": "f3b60b20ffaadd4415ed7957212a38ac63fa4c5fa375bd0f4a797777940fad13",
}
_FUNCTIONS = {
    "packaging.utils": {"canonicalize_name", "canonicalize_version", "parse_sdist_filename"},
    "packaging.tags": {"parse_tag"},
    "platformdirs": {"user_cache_dir", "site_cache_dir", "user_log_dir", "user_data_dir"},
    "idna.core": {"encode", "decode", "alabel", "ulabel"},
    "rich.cells": {"set_cell_size", "cell_len", "chop_cells", "get_character_cell_size"},
    "requests.utils": {"parse_dict_header", "parse_list_header", "unquote_header_value", "requote_uri"},
    "pygments.util": {"get_bool_opt", "get_int_opt", "get_list_opt", "get_choice_opt"},
}


def verify(path: Path, version: str) -> None:
    """Require exactly the pinned public wheel bytes before importing any vendored code."""
    if version not in WHEELS:
        raise ValueError(f"Unknown pip release {version!r}")
    with path.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != WHEELS[version]:
            raise ValueError(f"SHA-256 mismatch for pip {version}")


def _validate(cases: list[dict], patches: dict[str, list[str]] | None) -> None:
    ids = set()
    for case in cases:
        cid, flag = case["id"], case["flag"]
        if not isinstance(cid, str) or not cid or cid in ids:
            raise ValueError("Expected distinct nonempty case identifiers")
        ids.add(cid)
        if case["symbol"] not in _FUNCTIONS.get(case["module"], ()):
            raise ValueError(f"{cid}: function outside the allowed set")
        if not isinstance(flag, str) or not flag.isidentifier():
            raise ValueError(f"{cid}: invalid keyword")
        if flag == "ensure_exists" and case["value"] is not False:
            raise ValueError(f"{cid}: directory creation is disabled")
        groups = case["args"]
        if not isinstance(groups, list) or not all(isinstance(g, list) for g in groups) or len(groups) < 2:
            raise ValueError(f"{cid}: expected at least two argument lists")
        if all(g == groups[0] for g in groups):
            raise ValueError(f"{cid}: duplicate probes only")
        if case["module"] == "platformdirs" and any(len(g) != 1 for g in groups):
            raise ValueError(f"{cid}: only an app name may be positional for directory queries")
        if patches is not None and patches.get(cid) not in ([], [flag]):
            raise ValueError(f"{cid}: a patch must omit or forward the declared keyword")
    if patches is not None and set(patches) != ids:
        raise ValueError("Unknown patch identifiers")


def _adapter(target, args, allowed, options):
    """The only editable part of this compatibility layer is its keyword allowlist."""
    return target(*args, **{key: options[key] for key in allowed if key in options})


def _probe(target, case: dict, patch: list[str] | None) -> dict:
    signature = inspect.signature(target)
    options = {case["flag"]: case["value"]}
    supported = None
    passed = None if patch is None else True
    for args in case["args"]:
        baseline = target(*args)
        try:
            signature.bind(*args, **options)
        except TypeError:
            accepts = False
        else:
            accepts = True
        if supported is not None and supported != accepts:
            raise ValueError("Inconsistent keyword support across examples")
        supported = accepts
        try:
            expected = target(*args, **options)
        except TypeError:
            if accepts:
                raise  # A failure inside a bound function is a broken fixture.
            expected = baseline
        else:
            if not accepts:
                raise ValueError("Runtime call disagrees with signature")
        if patch is None:
            continue

        calls = []

        def observed(*positional, **kwargs):
            calls.append(kwargs)
            return target(*positional, **kwargs)

        old = _adapter(observed, args, patch, {})
        try:
            new = _adapter(observed, args, patch, options)
        except TypeError:
            if accepts or not patch:
                raise
            passed = False
        else:
            # A silent omission still violates forwarding when the option equals its default.
            if calls != [{}, options if accepts else {}] or old != baseline or new != expected:
                passed = False
    return {"supported": supported, "passed": passed, "checks": len(case["args"])}


def _offline(event, _args):
    if event.startswith("socket.") or event in {"subprocess.Popen", "os.system"}:
        raise PermissionError("This dependency oracle is offline")


def _worker() -> None:
    version, cases, patches = json.load(sys.stdin)
    wheel = Path.cwd() / "dependency.whl"
    verify(wheel, version)
    _validate(cases, patches)
    sys.addaudithook(_offline)
    sys.path.insert(0, str(wheel))
    results = {}
    for case in cases:
        cid = case["id"]
        module = importlib.import_module("pip._vendor." + case["module"])
        target = getattr(module, case["symbol"])
        try:
            results[cid] = _probe(target, case, None if patches is None else patches[cid])
        except Exception as exc:
            raise ValueError(f"{cid}: {type(exc).__name__}: {exc}") from exc
    json.dump(results, sys.stdout)


def run(path: Path, version: str, cases: list[dict],
        patches: dict[str, list[str]] | None = None) -> dict[str, dict]:
    """Run the fixed Python adapter in a fresh interpreter. No model code is executed."""
    with tempfile.TemporaryDirectory(prefix="lyd-handoff-") as work:
        # Check the private copy inside the worker to avoid reopening a mutable external path.
        (Path(work) / "dependency.whl").write_bytes(path.read_bytes())
        result = subprocess.run(
            [sys.executable, "-I", "-S", "-B", str(Path(__file__).resolve())],
            cwd=work, env={"HOME": work, "TMPDIR": work, "USERPROFILE": work},
            input=json.dumps([version, cases, patches], allow_nan=False),
            text=True, capture_output=True, timeout=30,
        )
        if result.returncode:
            detail = result.stderr.strip().splitlines()[-1:] or [f"exit {result.returncode}"]
            raise ValueError(f"pip {version} oracle failed: {detail[0]}")
        return json.loads(result.stdout)


if __name__ == "__main__":
    _worker()
