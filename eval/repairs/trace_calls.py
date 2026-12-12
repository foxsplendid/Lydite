"""Record only project-local Python calls immediately adjacent to a named entry point."""

from collections import UserDict
import json
import os
from pathlib import Path
import sys


def _symbol(frame, prefix):
    if frame is None or not frame.f_code.co_filename.startswith(prefix):
        return None
    code = frame.f_code
    # A decorator's nested wrapper belongs to the enclosing definition.
    owner = code.co_qualname.split(".<locals>")[0]
    return Path(code.co_filename[len(prefix):]).as_posix(), owner


def observe(root, entry, invoke):
    neighbors = set()
    prefix = str(root) + os.sep

    def trace(frame, event, arg):
        if event != "call":
            return
        fn = _symbol(frame, prefix)
        if not fn:
            return
        caller = _symbol(frame.f_back, prefix)
        if fn == entry:
            neighbors.add(fn)
            if caller:
                neighbors.add(caller)
        elif caller == entry:
            neighbors.add(fn)

    previous = sys.getprofile()
    sys.setprofile(trace)
    try:
        value = invoke()
        result = {"value": value} if value is not NotImplemented else {"sentinel": "NotImplemented"}
    except (TypeError, AttributeError) as exc:
        result = {"raises": type(exc).__name__}
    finally:
        sys.setprofile(previous)
    return {"result": result, "symbols": sorted(neighbors)}


def examples(name):
    if name == "click":
        from click import Choice, Option

        for label, show, override in (("hidden", False, None), ("visible", True, None), ("explicit", False, "MODE")):
            option = Option(["--mode"], type=Choice(["x", "z"]), show_choices=show, metavar=override)
            yield label, ("src/click/core.py", "Parameter.make_metavar"), option.make_metavar
    elif name == "toolz":
        from toolz.curried import exceptions as api

        path = "toolz/curried/exceptions.py"
        yield "mapping", (path, "merge_with"), lambda: api.merge_with(sum, UserDict(k=1))
        yield "dict", (path, "merge_with"), lambda: api.merge_with(sum, {"k": 1})
        yield "sibling", (path, "merge"), lambda: dict(api.merge(UserDict(k=1)))
    elif name == "python-semver":
        from semver.version import Version

        class Child(Version):
            pass

        parent, child = Version(1), Child(1)
        path = "src/semver/version.py"
        yield "derived", (path, "Version.__eq__"), lambda: child.__eq__(parent)
        yield "base", (path, "Version.__eq__"), lambda: parent.__eq__(child)
        yield "compare", (path, "Version.compare"), lambda: child.compare(parent)
    else:
        raise ValueError("Unknown fixture")


if __name__ == "__main__":
    repo = Path.cwd()
    sys.path.insert(0, str(repo / "src" if (repo / "src").is_dir() else repo))
    print(json.dumps({k: {"entry": entry, **observe(repo, entry, fn)}
                      for k, entry, fn in examples(sys.argv[1])}, sort_keys=True))
