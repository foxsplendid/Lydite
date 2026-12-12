"""Run a single public source snapshot in an isolated interpreter, without test dependencies."""

from collections import OrderedDict, UserDict
from datetime import date, timedelta
from itertools import islice
import json
from pathlib import Path
import sys
from types import MappingProxyType, SimpleNamespace


def observe(fn):
    try:
        return fn()
    except Exception as exc:
        return {"raises": type(exc).__name__}


def measure(probes, fixes, controls):
    """Keep probe answers and private checks separate. Exceptions fail positive checks."""
    if sys.argv[2] == "probes":
        return {k: observe(fn) for k, fn in zip("ABCD", probes, strict=True)}
    return {group: {name: observe(fn) is True for name, fn in checks.items()}
            for group, checks in (("fix", fixes), ("control", controls))}


def windows():
    from more_itertools.more import iterate, unique_in_window as unique

    def check_series():
        items = list("azzzabaczabcbaazzzzy")
        for width in (1, 2, 3, 4, 9):
            expected = [x for pos, x in enumerate(items) if x not in items[max(0, pos - width + 1):pos]]
            if list(unique(iter(items), width)) != expected:
                return False
        return True

    def streaming():
        values = iter([5, 6, 7])
        it = unique(values, 3)
        return next(it) == 5 and next(values) == 6

    def comparisons():
        class Key:
            calls = 0
            __hash__ = object.__hash__

            def __eq__(self, other):
                Key.calls += 1
                return self is other

        # A linear scan of each full window would take over 20,000 comparisons.
        values = [Key() for _ in range(300)]
        return list(unique(values, 100)) == values and Key.calls < 2000

    return measure((
        lambda: list(unique("abbba", 2)), lambda: list(unique("xx", 1)),
        lambda: list(unique("aABa", 3, str.lower)), lambda: list(iterate(lambda _: next(iter(())), 0)),
    ), {
        "positions": check_series,
        "keys": lambda: list(unique("aBbbAxA", 3, str.lower)) == ["a", "B", "A", "x"],
        "singleton": lambda: list(unique(iter([2, 2, 3, 3]), 1)) == [2, 2, 3, 3],
    }, {
        "one_pass": streaming,
        "bounded_comparisons": comparisons,
        "invalid": lambda: observe(lambda: list(unique("", 0))) == {"raises": "ValueError"},
        "identity": lambda: list(unique("ABab", 8, str.lower)) == ["A", "B"],
        "empty": lambda: list(unique([], 2)) == [],
    })


def sizes():
    from humanize.filesize import naturalsize as size

    return measure((
        lambda: size("48"), lambda: size(1.0), lambda: size(-9.75, gnu=True), lambda: size(1250),
    ), {
        "integer_bytes": lambda: size(41.9876) == "41 Bytes" and size(0.91) == "0 Bytes",
        "string": lambda: size("-738.95") == "-738 Bytes",
        "gnu": lambda: size(-1002.7, gnu=True) == "-1002B",
        "binary": lambda: size(1011.95, binary=True) == "1011 Bytes",
    }, {
        "unit": lambda: size(-1) == "-1 Byte" and size(1.0) == "1.0 Byte",
        "scale": lambda: size(1000) == "1.0 kB" and size(1024, binary=True) == "1.0 KiB",
        "precision": lambda: size(1250.5, format="%.4f") == "1.2505 kB",
        "gnu_scaled": lambda: size(1536, gnu=True) == "1.5K",
    })


def calendar():
    from boltons.timeutils import daterange

    def series(n, start, end, step=1, inclusive=False):
        return [d.isoformat() for d in islice(daterange(start, end, step, inclusive), n)]

    return measure((
        lambda: series(3, date(2020, 11, 1), None, (0, 1, 0)),
        lambda: series(2, date(2020, 12, 4), date(2024, 1, 1), (1, 0, 0)),
        lambda: series(2, date(2021, 1, 1), date(2019, 1, 1), (0, -1, 0)),
        lambda: series(2, date(2022, 6, 1), date(2022, 6, 1), inclusive=True),
    ), {
        "annual": lambda: series(5, date(2013, 12, 2), date(2016, 12, 2), (1, 0, 0))
        == ["2013-12-02", "2014-12-02", "2015-12-02"],
        "multi": lambda: series(3, date(1997, 11, 3), None, (0, 13, 1))
        == ["1997-11-03", "1998-12-04", "2000-01-05"],
        "backward": lambda: series(3, date(2027, 2, 7), date(2026, 9, 1), (0, -2, 0))
        == ["2027-02-07", "2026-12-07", "2026-10-07"],
    }, {
        "open": lambda: series(3, date(2024, 2, 29), None) == ["2024-02-29", "2024-03-01", "2024-03-02"],
        "inclusive": lambda: series(4, date(2011, 4, 7), date(2011, 4, 5), timedelta(days=-1), True)
        == ["2011-04-07", "2011-04-06", "2011-04-05"],
        "order": lambda: series(2, date(2020, 2, 28), None, (1, 1, 2)) == ["2020-02-28", "2021-03-30"],
        "invalid": lambda: observe(lambda: series(2, "bad", None)) == {"raises": "TypeError"},
    })


def jobs():
    from schedule import every

    def at(unit, text):
        job = getattr(every(), unit)
        return job.at_time.isoformat() if job.at(text) is job else None

    return measure((
        lambda: at("hour", "11:23"), lambda: at("hour", ":31"), lambda: at("minute", ":31"),
        lambda: every().hour.unit,
    ), {
        "hour": lambda: at("hour", "48:03") == "00:48:03",
        "zero": lambda: at("hour", "00:45") == "00:00:45",
        "max": lambda: at("hour", "59:58") == "00:59:58",
    }, {
        "short": lambda: at("hour", ":28") == "00:28:00" and at("minute", ":28") == "00:00:28",
        "daily": lambda: at("day", "17:08") == "17:08:00" and at("day", "23:59:01") == "23:59:01",
        "weekday": lambda: at("friday", "09:07") == "09:07:00",
        "invalid": lambda: all(observe(lambda: at("hour", t)) == {"raises": "ScheduleValueError"}
                               for t in ("66:18", ":60", "1:25", "15:79")),
    })


def caches():
    from cachetools import Cache, TTLCache

    def cache():
        clock = [0]
        data = TTLCache(20, ttl=4, timer=lambda: clock[0], getsizeof=len)
        data["a"] = "old"
        clock[0] = 1
        data["b"] = "ok"
        clock[0] = 3
        data["c"] = "live"
        return data, clock

    def at(t, fn):
        data, clock = cache()
        clock[0] = t
        return fn(data)

    def eager():
        data, clock = cache()
        clock[0] = 5
        pairs = data.expire()
        # Access the underlying mapping before any timed operation can trigger another purge.
        return (Cache.__len__(data) == 1 and list(pairs) == [("a", "old"), ("b", "ok")]
                and data.currsize == 4 and data["c"] == "live" and list(data.expire()) == [])

    def refreshed():
        data, clock = cache()
        data["a"] = "new"
        clock[0] = 5
        return list(data.expire()) == [("b", "ok")] and data["a"] == "new"

    def removes():
        data, clock = cache()
        clock[0] = 5
        data.expire()
        return Cache.__len__(data) == 1 and data.currsize == 4

    return measure((
        lambda: at(4, lambda d: "a" in d), lambda: at(5, lambda d: d["a"]),
        lambda: at(5, lambda d: Cache.__getitem__(d, "a")), lambda: at(4, lambda d: [d.expire(), "a" in d]),
    ), {
        "eager_pairs": eager, "empty": lambda: list(cache()[0].expire()) == [],
        "explicit": lambda: list(cache()[0].expire(4)) == [("a", "old")],
        "refresh": refreshed,
    }, {
        "accounting": removes,
        "boundary": lambda: at(4, lambda d: "a" not in d and "b" in d),
        "live": lambda: at(2, lambda d: d["b"]) == "ok",
    })


def versions():
    from semver.version import Version

    class Child(Version):
        pass

    class Other(Version):
        pass

    child, base = Child(1), Version(1)
    return measure((
        lambda: child.compare(base), lambda: child.__eq__(base), lambda: type(Child.parse("1.0.0")).__name__,
        lambda: child.compare([1, 0, 0]),
    ), {
        "direct": lambda: Child(2).__eq__(Version(2)) is NotImplemented,
        "reflected": lambda: Version(2) == Child(2) and Child(4) > Version(3),
        "sibling": lambda: Child(3).__lt__(Other(5)) is NotImplemented and Child(1) != Other(1),
    }, {
        "base": lambda: base.__eq__(child) is True and child == Child(1),
        "other": lambda: child.__eq__(object()) is NotImplemented,
        "alternative": lambda: all(child == x for x in ("1.0.0", b"1.0.0", (1, 0, 0), [1, 0, 0], {"major": 1})),
        "ordering": lambda: Child(1, 2) < Child(1, 3) and Child(2) > "1.9.0",
    })


def mappings():
    from toolz import dicttoolz as mod

    single = UserDict(x=2)
    return measure((
        lambda: mod.merge(single), lambda: mod.Mapping.__name__,
        lambda: mod.merge_with(sum, single), lambda: type(mod.merge_with(sum, [{"x": 2}], factory=OrderedDict)).__name__,
    ), {
        "user": lambda: mod.merge_with(sum, UserDict(k=6)) == {"k": 6},
        "proxy": lambda: mod.merge_with(tuple, MappingProxyType({"a": 9})) == {"a": (9,)},
        "factory": lambda: type(mod.merge_with(sum, UserDict(z=7), factory=OrderedDict)) is OrderedDict,
    }, {
        "iterable": lambda: mod.merge_with(sum, iter([{"x": 1}, {"x": 3, "z": 9}])) == {"x": 4, "z": 9},
        "variadic": lambda: mod.merge_with(list, {"y": 3}, {"y": 5}) == {"y": [3, 5]},
        "keyword": lambda: observe(lambda: mod.merge_with(sum, {}, wrong=True)) == {"raises": "TypeError"},
        "empty": lambda: mod.merge_with(sum, []) == {} and mod.merge_with(sum, {}) == {},
    })


def choices():
    from click.types import Choice, convert_type

    def metavar(values, visible=True, required=False, kind="option"):
        param = SimpleNamespace(param_type_name=kind, required=required)
        if kind == "option":
            param.show_choices = visible
        return Choice(values).get_metavar(param)

    return measure((
        lambda: {f"convert_type({t.__name__}).name": convert_type(t).name for t in (str, int, bool, float)},
        lambda: metavar(["r", "s"], False), lambda: metavar([4, "x"]),
        lambda: metavar(["a", "b"], required=True, kind="argument"),
    ), {
        "hidden": lambda: metavar(["red", "blue"], False) == "[TEXT]",
        "mixed": lambda: metavar([3, "a", 9, True, 2.5, "c"], False) == "[INTEGER|TEXT|BOOLEAN|FLOAT]",
        "visible": lambda: metavar([2, "hi", False]) == "[2|hi|False]",
        "argument": lambda: metavar([2, 5], required=True, kind="argument") == "{2|5}",
    }, {
        "strings": lambda: metavar(["up", "down"], True, True) == "[up|down]",
        "optional": lambda: metavar(["m", "n"], kind="argument") == "[m|n]",
        "empty": lambda: metavar([], False) == "[]",
    })


if __name__ == "__main__":
    root = Path.cwd()
    sys.path.insert(0, str(root / "src" if (root / "src").is_dir() else root))
    suites = {"more-itertools": windows, "humanize": sizes, "boltons": calendar, "schedule": jobs,
              "cachetools": caches, "python-semver": versions, "toolz": mappings, "click": choices}
    print(json.dumps(suites[sys.argv[1]](), sort_keys=True, allow_nan=False))
