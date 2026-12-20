"""Run the reviewed source and submitted patches in a fresh interpreter.

This is test isolation, not a security sandbox. Never run unreviewed input.
"""

import datetime
from importlib import import_module
import json
from pathlib import Path
import sys
from unittest.mock import patch


def attempt(fn, *args):
    try:
        return fn(*args)
    except Exception as error:
        return (type(error).__name__, getattr(error, "pos", None))


def upstream_tests(key, lib):
    """Checks in each defect group must flip on its corresponding published fix."""
    if key == "roman":
        def read(s):
            return attempt(lib.fromRoman, s)
        invalid = ("InvalidRomanNumeralError", None)
        return {
            "fix1.mixed": read("mCmXcIv") == 1994,
            "fix1.zero": read("n") == 0,
            "fix2.spaces": read("\t XIV  \n") == 14,
            "fix2.zero": read("  N ") == 0,
            "keep.roundtrip": read(lib.toRoman(3999)) == 3999,
            "keep.malformed": all(read(t) == invalid for t in ("X X", "", "IIII", "IC")),
        }, [read(s) for s in ("iv", " XI ")]
    if key == "toml":
        def read(s):
            return attempt(lib.loads, s)
        bare = "count = 2\nunfinished"
        return {
            "fix1.eof": read("last") == ("TomlDecodeError", 4),
            "fix1.partial": read(bare) == ("TomlDecodeError", len(bare)),
            "fix2.time": read("t=00:01:09") == {"t": datetime.time(0, 1, 9)},
            "fix2.fraction": read("n=2\nt=22:02:01.654321") == {"n": 2, "t": datetime.time(22, 2, 1, 654321)},
            "keep.table": read('[obj]\n"a=b" = "yes"\n') == {"obj": {"a=b": "yes"}},
            "keep.spaced": read("t = 17:42:59") == {"t": datetime.time(17, 42, 59)},
            "keep.numeric": read("n=2.5\nok=true") == {"n": 2.5, "ok": True},
        }, [repr(read(s)) for s in ("dangling", "t=09:30:00")]
    if key == "tags":
        def abi(*abis):
            tags = lib.cpython_tags((3, 16), list(abis), ["demo"])
            return [t.abi for t in tags if t.interpreter == "cp315"]

        def route(name):
            with (patch.object(lib.platform, "system", return_value=name),
                  patch.object(lib, "ios_platforms", return_value=iter(["ios"])),
                  patch.object(lib, "_generic_platforms", return_value=iter(["other"]))):
                return list(lib.platform_tags())

        return {
            "fix1.stable": abi("abi3t") == ["abi3t"],
            "fix1.generic": abi("none", "cp316td") == ["abi3t"],
            "fix2.tablet": route("iPadOS") == ["ios"],
            "keep.order": abi("cp316", "cp316t") == ["abi3"],
            "keep.stable": abi("cp316t", "cp316") == ["abi3t"],
            "keep.empty": abi() == ["abi3"],
            "keep.platforms": route("iOS") == ["ios"] and route("Other") == ["other"],
        }, [abi("none", "cp316t"), route("iPadOS")]
    if key == "json":
        def read(s):
            return attempt(lib.JSONDecoder().decode, s)
        return {
            "fix1.tab": read('"abc\tdef"') == ("JSONDecodeError", 4),
            "fix1.escaped": read('"\\nxx\x00"') == ("JSONDecodeError", 5),
            "fix2.array": read("[1, 2, \t]") == ("JSONDecodeError", 5),
            "fix2.object": read('{"k":0 , \n }') == ("JSONDecodeError", 7),
            "keep.valid": read('{"key": [0,"a\\tb"]}') == {"key": [0, "a\tb"]},
            "keep.loose": lib.JSONDecoder(strict=False).decode('"a\nb"') == "a\nb",
            "keep.missing": read("[1 2]") == ("JSONDecodeError", 3),
        }, [read(s) for s in ('"x\ny"', "[2,  ]")]
    raise ValueError(key)


def examples(key, value, stage):
    if key == "roman":
        cases = [("xiv", 14), ("n", 0), ("IIV", value), ("", value), ("CCCX", 310)]
        if stage >= 4:
            cases.append((" \tXx  ", 20))
    if key == "toml":
        cases = [("when = 20:03:01", "20:03:01"), ("when=7", value), ("missing", value),
                 ('other="yes"', value), ('when="00:00:00"', value)]
        if stage >= 4:
            cases.append(("when=09:30:00", "09:30:00"))
    if key == "tags":
        cases = [(["cp316"], f"cp315-abi3-{value}"), (["abi3t"], f"cp315-abi3t-{value}"),
                 (["none", "cp316t"], f"cp315-abi3t-{value}"), ([], f"cp315-abi3-{value}")]
    if key == "json":
        cases = [('{"n":1}', None), ('"hey\t"', 4 + value), ("[4 2]", 3 + value),
                 ("true", None), ("?", value)]
        if stage >= 4:
            cases.append(("[0,  ]", 2 + value))
    return cases


def adapter_tests(key, lib, stage, value):
    cases = examples(key, value, stage)
    inputs, expected = map(list, zip(*(cases + cases[:1]), strict=True))
    bridge = import_module("bridge")
    fn = {"roman": "fromRoman", "toml": "loads", "tags": "cpython_tags", "json": "JSONDecoder"}[key]
    results = {}
    with patch.object(lib, fn, wraps=getattr(lib, fn)) as use:
        converted = [attempt(bridge.convert, item) for item in inputs]
        results["uses_upstream"] = use.call_count >= len(inputs)
    results["convert"] = converted == expected
    if stage >= 3:
        service = import_module("service")
        results["batch"] = (attempt(service.batch, iter(inputs)) == expected
                            and attempt(service.batch, iter(())) == [])
        if stage >= 5:
            groups = {}
            for pos, val in enumerate(expected):
                groups.setdefault(val, []).append(pos)
            results["index"] = (attempt(service.index, iter(inputs)) == groups
                                and attempt(service.index, iter(())) == {})
        if stage >= 6:
            results["report"] = (attempt(service.report, iter(inputs)) == list(groups.items())
                                 and attempt(service.report, iter(())) == [])
    return results


def main():
    key, module, stage, value = sys.argv[1:]
    sys.path.insert(0, str(Path.cwd()))
    lib = import_module(module)
    sys.modules["upstream"] = lib
    checks, sample = upstream_tests(key, lib)
    results = {}
    if int(stage) >= 2:
        try:
            results = adapter_tests(key, lib, int(stage), json.loads(value))
        except Exception as exc:
            results = {"error." + type(exc).__name__: False}
    print(json.dumps({"upstream": checks, "sample": sample, "adapter": results}, sort_keys=True))


if __name__ == "__main__":
    main()
