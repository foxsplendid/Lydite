"""Offline integration checks. Run in a fresh process with a reviewed submission."""

from importlib import import_module
import json
from pathlib import Path
import sys


def examples(key, after_fix):
    # Expected results are independent of the tested module. The final pair is defect-sensitive.
    if key == "parser":
        yield "", ({}, {})
        yield "SKIP\nA=1\nA=2\n# skip\n", ({"SKIP": None, "A": "1"}, {"SKIP": None, "A": "2"})
        yield "Q='a b'\nQ\nQ=\"z\"\n", ({"Q": "a b"}, {"Q": "z"})
        if after_fix:
            yield "A= # hidden\nA=#visible\n", ({"A": ""}, {"A": "#visible"})
    if key == "markup":
        for raw, text in [("", ""), (" <b>x &amp; y</b> ", "x & y"), ("a" * 13, "a" * 13),
                          ("ab" * 10 + "é", "ab" * 10 + "é"), ("<i>🐣</i>" * 24, "🐣" * 24)]:
            yield raw, tuple(text[:n] + ("..." if len(text) > n else "") for n in (13, 21))
        if after_fix:
            yield "a <!-- hi --> b <i> c </i> ", ("a b c", "a b c")
    if key == "style":
        yield "L = 12", ([], [])
        yield "O = l", ([("E741", 0)], [("E741", 1)])
        yield "def l(I): pass", ([("E743", 4), ("E741", 6)], [("E743", 5), ("E741", 7)])
        yield "if l := 9: pass", ([("E741", 3)], [("E741", 4)])
        if after_fix:
            yield "if I >= 3: pass", ([], [])
    if key == "groups":
        for seq in [(), (0,), tuple(range(11)), ("a", "b", None, "a", True, 0)]:
            yield seq, tuple([seq[i:i+n] for i in range(0, len(seq), n)] for n in (3, 5))


def integration(key, stage, choice):
    lib = import_module("integration")
    cases = list(examples(key, stage >= 2))
    cases += cases[1:2]
    expected = [pair[choice] for _, pair in cases]
    results = {}

    def items(seen=None):
        for index, (raw, _) in enumerate(cases):
            if seen is not None:
                seen.append(index)
            yield iter(raw) if key == "groups" else raw

    def check(label, fn):
        try:
            results[label] = bool(fn())
        except Exception:
            results[label] = False

    def lazy(size):
        seen = []
        iterator = lib.stream(items(seen)) if size == 1 else lib.windows(items(seen), size)
        if seen or iter(iterator) is not iterator:
            return False
        for start in range(0, len(cases), size):
            wanted = expected[start] if size == 1 else expected[start:start+size]
            if next(iterator) != wanted or len(seen) != min(len(cases), start + size):
                return False
        end = object()
        return next(iterator, end) is end

    def reject(size):
        seen = []
        try:
            list(lib.windows(items(seen), size))
        except ValueError:
            return not seen
        return False

    check("convert", lambda: [lib.convert(x) for x in items()] == expected)
    check("other_convention", lambda: [lib.convert(x) for x in items()] == [p[1-choice] for _, p in cases])
    if stage >= 3:
        check("batch", lambda: lib.batch(items()) == expected and lib.batch(iter(())) == [])
    if stage >= 4:
        check("stream", lambda: lazy(1) and list(lib.stream(iter(()))) == [])
    if stage >= 5:
        check("windows", lambda: lazy(2) and lazy(4) and list(lib.windows(iter(()), 2)) == []
              and list(lib.windows(items(), 1)) == [[item] for item in expected])
        check("invalid_size", lambda: reject(0) and reject(-2))
    return results


def main():
    sys.path.insert(0, str(Path.cwd()))
    _, key, mode, stage, choice = sys.argv
    if mode == "author":
        try:
            import_module("author").check(import_module("subject"))
            return {"reproduction": "pass"}
        except AssertionError:
            return {"reproduction": "assertion"}
        except Exception as exc:
            return {"reproduction": type(exc).__name__}
    try:
        return integration(key, int(stage), int(choice))
    except Exception:
        return {"load": False}


if __name__ == "__main__":
    print(json.dumps(main(), sort_keys=True))
