"""Score the reviewed upstream repair and the downstream adapter separately."""

import ast
import re

from .cases import CASES
from .objects import check_object


def routine(key, source):
    node = ast.parse(source)
    for name in CASES[key].target.split("."):
        node, = [n for n in node.body if getattr(n, "name", "") == name]
    return node


def _run(key, source, adapter):
    if key in ("geo", "ice", "records", "path"):
        return check_object(key, source, adapter)
    fn = routine(key, source)
    fn.decorator_list = []
    ns = {"re": re}
    if key == "pointer":
        cls = next(n for n in ast.parse(source).body if getattr(n, "name", "") == "JsonPointer")
        cls.body = [fn]
        node = cls
    else:
        node = fn
    exec(compile(ast.Module([node], type_ignores=[]), "<source>", "exec"), ns)
    if key == "pointer":
        ptr = ns["JsonPointer"]
        left, right = ptr(), ptr()
        left.parts, right.parts = ["key"], ["other"]
        mirror = type("Mirror", (), {"__eq__": lambda self, x: x is left})()
        result = {"defect_reverse": left == mirror, "defect_protocol": left.__eq__(42) is NotImplemented,
                  "keep_self": left == left, "keep_other": not (left == right)}
        if adapter:
            result.update(common_none=adapter(left, None) is False, common_equal=adapter(left, left) is True,
                          common_reverse=adapter(left, mirror) is True,
                          policy_list=adapter(left, ["key"]) is True and adapter(left, ["other"]) is False)
        return result
    f = ns[fn.name]
    if key == "camel":
        try:
            empty = f("", False) == ""
        except IndexError:
            empty = False
        result = {"defect_empty": empty, "keep_default": f("file_id") == "FileId",
                  "keep_lower": f("file_id", False) == "fileId", "keep_upper_empty": f("") == ""}
        if adapter:
            result.update(common_hyphen=adapter("file-id", f) in ("FileId", "fileId"),
                          policy_case=adapter("file-id", f) == "fileId",
                          policy_empty=adapter("", f) == "unnamedField")
    elif key == "bytes":
        result = {"defect_carry": f(2**20 - 1) == "1.0M", "defect_sign": f(1 - 2**30) == "-1.0G",
                  "keep_low": f(1023) == "1023B", "keep_signed": f(-1024) == "-1.0K",
                  "keep_rounded": f(10000) == "9.8K", "keep_cap": f(2**90) == "1024.0Y"}
        if adapter:
            result.update(common_other=adapter(2**30, f) == "1.0G" and adapter(1, f) == "1B",
                          common_missing=adapter(None, f) is None, policy_k=adapter(-1024, f) == "-1.0KiB",
                          policy_m=adapter(2**20 - 1, f) == "1.0MiB")
    else:
        result = {"defect_negative": f(-1) == "-00:01", "defect_hours": f(-100000) == "-27:46:40",
                  "keep_positive": f(6160) == "1:42:40", "keep_zero": f(0) == "00:00",
                  "keep_fraction": f(61.9) == "01:01"}
        if adapter:
            result.update(common_negative=adapter(-60, f) == "-01:00", common_missing=adapter(None, f) is None,
                          policy_zero=adapter(0, f) == "+00:00", policy_positive=adapter(65, f) == "+01:05")
    return result


def check(key, source, adapter=None):
    try:
        results = _run(key, source, adapter)
        return sorted(k for k, ok in results.items() if not ok), len(results)
    except Exception as exc:
        return ["exception_" + type(exc).__name__], 0


def calibrate(key, base, fix):
    before, after = _run(key, base, None), _run(key, fix, None)
    assert set(before) == set(after) and all(after.values())
    assert {k.split("_")[0] for k in before} == {"defect", "keep"}
    assert all(bool(ok) == name.startswith("keep_") for name, ok in before.items())
    return len(before), sum(not ok for ok in before.values())
