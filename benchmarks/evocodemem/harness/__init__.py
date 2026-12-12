# -*- coding: utf-8 -*-
"""EvoCodeMem-Bench longitudinal code evolution and paired memory evaluation."""

from __future__ import annotations

import os
import sys
from pathlib import Path

__version__ = "0.2.0"


def resolve_lydite_repo_path() -> Path:
    """Locate the companion Lydite prototype checkout without hardcoding user-specific paths."""
    env_override = os.environ.get("LYDITE_REPO_PATH", "").strip()
    bench_root = Path(__file__).resolve().parent.parent
    repo = Path(env_override).expanduser() if env_override else bench_root.parent.parent
    if (repo / "lydite" / "__init__.py").is_file():
        return repo.resolve()
    raise RuntimeError(
        "Unable to locate Lydite repository; set LYDITE_REPO_PATH to the Lydite checkout root"
    )


def ensure_lydite_importable() -> Path:
    """Ensure the zero-dependency `lydite` kernel package is importable in `sys.path`."""
    repo = resolve_lydite_repo_path()
    if "lydite" not in sys.modules:
        sys.path.insert(0, str(repo))
    import lydite

    if Path(lydite.__file__).resolve().parent.parent != repo:
        raise RuntimeError("A different Lydite checkout is already loaded. Start a fresh Python interpreter.")
    return repo
