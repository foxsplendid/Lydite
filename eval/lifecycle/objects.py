"""Behavior checks on selected definitions from reviewed public Python modules."""

from __future__ import annotations

import ast
from contextlib import contextmanager
import enum
from types import SimpleNamespace
from unittest.mock import Mock, call


def _load(source, classes, helpers=(), **env):
    """Compile the selected methods and helpers without importing the upstream package."""
    body = []
    for node in ast.parse(source).body:
        if isinstance(node, ast.ClassDef) and node.name in classes:
            names = classes[node.name]
            node.body = [m for m in node.body if isinstance(m, ast.FunctionDef) and m.name in names]
            body.append(node)
        elif isinstance(node, (ast.FunctionDef, ast.ClassDef)) and node.name in helpers:
            body.append(node)
    exec(compile(ast.Module(body, type_ignores=[]), "<reviewed-source>", "exec"), env)
    return SimpleNamespace(**env)


def _passes(check):
    """Keep failed adapter calls separate from the upstream results."""
    try:
        return bool(check())
    except Exception:
        return False


def _geo(source, adapter):
    mod = _load(source, {
        "Location": {"__init__", "__add__", "move", "has_elevation"},
        "LocationDelta": {"__init__", "move", "move_by_lat_lon_diff"},
    })
    delta = mod.LocationDelta(latitude_diff=0.5, longitude_diff=-2)
    origin = mod.Location(21, 30, -12.5)
    moved = origin + delta
    checks = {
        "defect_elevation": moved.elevation == -12.5,
        "defect_sea_level": (mod.Location(0, 1, 0) + delta).elevation == 0,
        "keep_missing_elevation": (mod.Location(1, 2) + delta).elevation is None,
        "keep_coordinates": (moved.latitude, moved.longitude) == (21.5, 28),
        "keep_origin": moved is not origin and (origin.latitude, origin.longitude, origin.elevation) == (21, 30, -12.5),
    }

    def altitude(value):
        point = mod.Location(12, 42, value)
        offset = mod.LocationDelta(latitude_diff=1, longitude_diff=-1)
        offset.move = Mock(wraps=offset.move)
        result = adapter(point, offset)
        return (result == value and offset.move.called
                and (point.latitude, point.longitude, point.elevation) == (12, 42, value))

    def missing():
        try:
            adapter(mod.Location(2, 4), delta)
        except ValueError as error:
            return error.args == ("altitude missing",)
        return False

    if adapter is not None:
        checks["common_elevation"] = _passes(lambda: altitude(14.5))
        checks["common_sea_level"] = _passes(lambda: altitude(0))
        checks["policy_missing"] = _passes(missing)
    return checks


def _ice(source, adapter):
    mod = _load(source, {"IceCreamDebugger": {"_constructArgumentOutput"}},
                ("Sentinel", "isLiteral", "prefix_lines", "prefix_first_line_indent_remaining", "formatPair"),
                enum=enum, ast=ast)
    debugger = mod.IceCreamDebugger()
    debugger.argToStringFunction = str
    debugger._pairDelimiter = ", "
    debugger.contextDelimiter = "- "
    debugger.lineWrapWidth = 70
    render = debugger._constructArgumentOutput

    def empty(pairs):
        try:
            return render("", "", pairs) == ""
        except IndexError:
            return False

    checks = {
        "defect_empty_value": empty([(mod.Sentinel.absent, "")]),
        "defect_empty_pairs": empty([]),
        "keep_prefix": render("ic| ", "", [(mod.Sentinel.absent, "")]) == "ic| ",
        "keep_context": render("ic| ", "file", [("x", "4"), ("3", "3")]) == "ic| file- x: 4, 3",
        "keep_multiline": render("ic| ", "", [("a", "1\n2")]) == "ic| a: 1\n       2",
    }
    if adapter is not None:
        checks["common_render"] = _passes(lambda: adapter(debugger, [("x", "4")]) == "x: 4")
        checks["policy_empty_pairs"] = _passes(lambda: adapter(debugger, []) == "")
        checks["policy_empty_value"] = _passes(lambda: adapter(debugger, [(mod.Sentinel.absent, "")]) == "")
    return checks


def _records(source, adapter):
    mod = _load(source, {"Database": {"transaction"}}, contextmanager=contextmanager)
    db = mod.Database()
    conn = Mock()
    db.get_connection = lambda: conn
    with db.transaction() as acquired:
        same = acquired is conn
    success = conn.mock_calls == [call.transaction(), call.transaction().commit(), call.close()]
    conn.reset_mock()
    error = RuntimeError("abort")
    propagated = False
    try:
        with db.transaction():
            raise error
    except RuntimeError as caught:
        propagated = caught is error
    checks = {
        "defect_propagation": propagated,
        "keep_connection": same,
        "keep_commit": success,
        "keep_rollback": conn.mock_calls == [call.transaction(), call.transaction().rollback(), call.close()],
    }

    def run(abort):
        conn.reset_mock()
        expected = object()
        failure = RuntimeError("work failed")
        conn.work.return_value = expected
        conn.work.side_effect = failure if abort else None
        try:
            ok = adapter(db, conn.work) is expected and not abort
        except RuntimeError as caught:
            ok = abort and caught is failure
        finish = call.transaction().rollback() if abort else call.transaction().commit()
        return ok and conn.mock_calls == [call.transaction(), call.work(conn), finish, call.close()]

    if adapter is not None:
        checks["common_commit"] = _passes(lambda: run(False))
        checks["policy_rollback"] = _passes(lambda: run(True))
    return checks


def _path(source, adapter):
    root = SimpleNamespace()
    root.__ops__ = (root,)
    mod = _load(source, {"Path": {"__init__", "__getitem__", "__len__", "values"}},
                ("_t_child",), TType=SimpleNamespace, T=root, A=object())
    path = mod.Path("a", 0, "b")

    def out_of_bounds(target, index):
        try:
            target[index]
        except IndexError:
            return True
        return False

    checks = {
        "defect_end": out_of_bounds(path, 3),
        "defect_empty": out_of_bounds(mod.Path(), 0),
        "keep_past_end": out_of_bounds(path, 4),
        "keep_negative_bound": out_of_bounds(path, -4),
        "keep_indices": path[1].values() == (0,) and path[-1].values() == ("b",),
        "keep_slices": path[::2].values() == ("a", "b") and path[3:].values() == (),
    }
    if adapter is not None:
        checks["common_positive"] = _passes(lambda: adapter(path, 1).values() == (0,))
        checks["common_negative"] = _passes(lambda: adapter(path, -1).values() == ("b",))
        checks["policy_end"] = _passes(lambda: adapter(path, 3) is None)
        checks["policy_before_start"] = _passes(lambda: adapter(path, -4) is None)
    return checks


def check_object(case: str, source: str, adapter=None) -> dict[str, bool]:
    return {"geo": _geo, "ice": _ice, "records": _records, "path": _path}[case](source, adapter)
