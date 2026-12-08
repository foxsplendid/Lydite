# -*- coding: utf-8 -*-
"""EvoCodeMem-Bench harness: longitudinal code-evolution & 5-way cognitive-asset evaluation."""

from __future__ import annotations

import os
import sys
from pathlib import Path

__version__ = "0.1.0"


def resolve_lydite_repo_path() -> Path:
    """Locate the companion Lydite prototype checkout without hardcoding user-specific paths."""
    env_override = os.environ.get("LYDITE_REPO_PATH", "").strip()
    candidates: list[Path] = []
    if env_override:
        candidates.append(Path(env_override).expanduser())
    bench_root = Path(__file__).resolve().parent.parent
    candidates.append(bench_root.parent.parent)
    candidates.append(bench_root.parent / "Lydite")
    for cand in candidates:
        if (cand / "lydite" / "__init__.py").is_file():
            return cand.resolve()
    raise RuntimeError(
        "Unable to locate Lydite repository; set LYDITE_REPO_PATH to the Lydite checkout root"
    )


def ensure_lydite_importable() -> Path:
    """Ensure the zero-dependency `lydite` kernel package is importable in `sys.path`."""
    try:
        import lydite  # noqa: F401

        return Path(lydite.__file__).resolve().parent.parent
    except ImportError:
        repo_path = resolve_lydite_repo_path()
        repo_str = str(repo_path)
        if repo_str not in sys.path:
            sys.path.insert(0, repo_str)
        import lydite  # noqa: F401

        return repo_path
