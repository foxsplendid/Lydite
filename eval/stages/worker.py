"""Pinned public behaviors. Run in a fresh stdlib-only interpreter per snapshot."""

import json
import os
from pathlib import Path
import sys


def measure(probes, first, second, stable, exceptions=()):
    """Expose observations separately from the cumulative hidden assertions."""
    if MODE != "probes":
        stage = int(MODE)
        focus = first if stage == 1 else second
        guards = stable if stage == 1 else {**stable, **first}
        result = {}
        for group, checks in (("repair", focus), ("preserve", guards)):
            result[group] = {}
            for name, fn in checks.items():
                try:
                    result[group][name] = fn() is True
                except Exception:
                    result[group][name] = False
        return result
    result = {}
    for key, probe in enumerate(probes, 1):
        seen = []

        def observe(frame, event, arg):
            if event != "call" or not frame.f_code.co_filename.startswith(PREFIX):
                return
            name = frame.f_code.co_qualname.split(".<locals>")[0]
            path = Path(frame.f_code.co_filename[len(PREFIX):]).as_posix()
            symbol = INDEX.get((path, name))
            if symbol and symbol not in seen:
                seen.append(symbol)

        sys.setprofile(observe)
        try:
            output = {"value": probe()}
        except exceptions as exc:
            output = {"raises": type(exc).__name__}
        finally:
            sys.setprofile(None)
        if not seen:
            raise ValueError("Probe did not exercise a catalogued symbol")
        result[str(key)] = {"outcome": output, "visited": "".join(seen)}
    return result


def packaging_cases():
    from packaging.requirements import Requirement
    from packaging.specifiers import Specifier, SpecifierSet
    from packaging.version import Version

    def filtered(spec, items, flag=None):
        return list(SpecifierSet(spec).filter(iter(items), prereleases=flag))

    def intersect(left, right):
        group = SpecifierSet(left) & SpecifierSet(right)
        return list(group.filter(["1.0", "1.0.0", "1.0.0.0"]))

    def originals():
        items = [Version("3.1rc1"), Version("0"), Version("2b1"), Version("8")]
        result = filtered(">=1,<5", items)
        return len(result) == 2 and result[0] is items[0] and result[1] is items[2]

    def exact():
        ops = [Specifier("===7.0"), Specifier("===7.0.0")]
        return len(set(ops)) == 2 and ops[0] != ops[1] and ops[0] == Specifier("===7.0")

    return measure((
        lambda: filtered("<2a2", ["1", "2a1", "2a2"]),
        lambda: filtered(">=1,<=3,!=3", ["0", "3a1", "4"]),
        lambda: intersect("===1.0", "===1.0.0"),
        lambda: Requirement("demo==2") == Requirement("demo==2.0"),
        lambda: filtered("", ["1a1", "1"], False),
        lambda: filtered(">=1", ["2a1", "1.1", "2.1"]),
    ), {
        "intersection": lambda: filtered(">=2,<=6", ["1", "3rc1", "9"]) == ["3rc1"],
        "objects": originals,
        "exclusion": lambda: filtered(">=2,<=6,!=6", ["0.7", "6.dev1", "6b2", "9"]) == ["6.dev1", "6b2"],
    }, {
        "padded": lambda: intersect("===1.0.0", "===1.0") == [],
        "distinct": exact,
        "combined": lambda: len(SpecifierSet("===4,===4.0")) == 2,
    }, {
        "ordinary": lambda: Specifier("==1.0") == Specifier("==1.0.0"),
        "compatible": lambda: Specifier("~=1.2") != Specifier("~=1.2.0"),
        "final": lambda: filtered(">=1,<=4", ["2a1", "3", "2", "8"]) == ["3", "2"],
        "forced": lambda: filtered(">=1,<=4", ["2a1", "3"], True) == ["2a1", "3"]
        and filtered(">=1,<=4", ["2a1"], False) == [],
        "empty": lambda: filtered("", ["2rc1", "2"]) == ["2"] and filtered("", ["2a1"], False) == [],
        "hash": lambda: hash(Specifier("==3")) == hash(Specifier("==3.0")),
    })


def tinydb_cases():
    from tinydb import Query, TinyDB
    from tinydb.storages import MemoryStorage
    from tinydb.utils import LRUCache

    def query(plain):
        db = TinyDB(storage=MemoryStorage)
        db.insert({"value": 4})
        cond = (lambda row: row["value"] == 4) if plain else Query().value == 4
        first = db.search(cond)
        return [len(first), len(db.search(cond))]

    def replace(value, mapping, capacity=2):
        cache = LRUCache(capacity=capacity)
        cache["x"] = value
        cache["y"] = 9
        if mapping:
            cache["x"] = 7
        else:
            cache.set("x", 7)
        return cache["x"]

    def order(value, read=False):
        cache = LRUCache(capacity=2)
        cache["x"] = value
        cache["y"] = 2
        if read:
            cache["x"]
        else:
            cache.set("x", 3)
        cache["z"] = 8
        return cache.lru

    def multi(value):
        cache = LRUCache(capacity=3)
        cache["a"], cache["b"], cache["c"] = value, "b", "c"
        cache["a"] = "new"
        return cache.lru == ["b", "c", "a"] and cache["a"] == "new" and len(cache) == 3

    return measure((
        lambda: query(True), lambda: replace(4, True), lambda: order(0),
        lambda: query(False), lambda: replace(5, False), lambda: order(1, True),
    ), {
        "mapping": lambda: replace(21, True) == 7,
        "set": lambda: replace("first", False, 3) == 7,
        "recency": lambda: multi("old"),
        "unbounded": lambda: replace(97, False, None) == 7,
    }, {
        "zero": lambda: multi(0),
        "empty": lambda: multi([]) and multi({}),
        "eviction": lambda: order(False) == ["x", "z"] and order("") == ["x", "z"],
    }, {
        "read": lambda: order(8, True) == ["x", "z"],
        "normal": lambda: order(4) == ["x", "z"],
        "query": lambda: query(False) == [1, 1],
        "callable": lambda: query(True) == [1, 1],
    }, (AttributeError,))


def sql_cases():
    import sqlparse

    def split(text):
        return sqlparse.split(text)

    def sizes(*commands):
        return [len(split(cmd)) for cmd in commands]

    def transactions():
        for word in ("TRANSACTION", "WORK", "DEFERRED", "IMMEDIATE", "EXCLUSIVE"):
            text = f"BEGIN {word}; SELECT 2; COMMIT;"
            if split(text) != [f"BEGIN {word};", "SELECT 2;", "COMMIT;"]:
                return False
        return True

    return measure((
        lambda: sizes("CREATE PROCEDURE p() AS BEGIN DROP TABLE IF EXISTS t; END; SELECT 1;"),
        lambda: sizes("WITH FUNCTION f() RETURNS int BEGIN SET x=1; RETURN x; END SELECT f();"),
        lambda: sizes("BEGIN TRANSACTION; SELECT 1; END TRANSACTION;"),
        lambda: sizes("SELECT 'a;b'; SELECT 2;"),
        lambda: sizes("BEGIN; SELECT 2; COMMIT;"),
        lambda: sizes("CREATE PROCEDURE p() AS BEGIN SELECT CASE WHEN 1 THEN 2 END; END; SELECT 3;"),
    ), {
        "with_function": lambda: sizes("WITH FUNCTION f() RETURNS int BEGIN DECLARE x int; RETURN 8; END SELECT f();") == [1],
        "block_tail": lambda: split("BEGIN SELECT 4; SELECT 6; END; SELECT 9;")
        == ["BEGIN SELECT 4; SELECT 6; END;", "SELECT 9;"],
        "multiple": lambda: sizes("BEGIN SELECT 'a;'; END; BEGIN SELECT 8; END;") == [2],
    }, {
        "keywords": transactions,
        "newline": lambda: split("bEgIn\nTransaction; SELECT 42; END;") == ["bEgIn\nTransaction;", "SELECT 42;", "END;"],
        "transaction": lambda: sizes("BEGIN WORK; SELECT 3; SELECT 2; END WORK;") == [4],
    }, {
        "ordinary": lambda: split("SELECT 1; SELECT 3;") == ["SELECT 1;", "SELECT 3;"],
        "standalone": lambda: split("BEGIN; SELECT 5; COMMIT;") == ["BEGIN;", "SELECT 5;", "COMMIT;"],
        "quotes": lambda: sizes("SELECT 'x;y'; SELECT 'z';") == [2],
        "procedure": lambda: sizes("CREATE PROCEDURE m() AS BEGIN SELECT 1; SELECT 2; END; SELECT 7;") == [2],
        "exists": lambda: sizes("CREATE TASK z AS BEGIN DROP TABLE IF EXISTS temp; END; EXECUTE TASK z;") == [2],
    })


def marshmallow_cases():
    from marshmallow import Schema, ValidationError, fields, post_load, validates_schema

    def errors(alias="outside", name="value", many=False, excluded=False, invalid=False):
        class Example(Schema):
            value = fields.Int(data_key=alias)

            @validates_schema
            def validate_row(self, data, **kwargs):
                raise ValidationError("invalid", field_name=name)

        row = {} if excluded else {alias: "bad" if invalid else 3}
        try:
            Example(exclude=("value",) if excluded else ()).load([row] if many else row, many=many)
        except ValidationError as exc:
            return exc.messages

    def pairs(extra, original=True):
        class Hook(Schema):
            count = fields.Int()

            @post_load(pass_many=True)
            def extend(self, data, **kwargs):
                return data + [{"count": n} for n in extra]

            @post_load(pass_original=original)
            def show(self, row, source=None, **kwargs):
                return [row["count"], None if source is None else source["count"]]

        return Hook().load([{"count": "7"}, {"count": "3"}], many=True)

    def default_many():
        class Default(Schema):
            class Meta:
                many = True

        return Default().load([{}])

    def nested():
        class Child(Schema):
            x = fields.Int(data_key="wire")

            @validates_schema
            def check(self, data, **kwargs):
                raise ValidationError("bad", field_name="x")

        class Outer(Schema):
            inner = fields.Nested(Child)

        return Outer().validate({"inner": {"wire": 42}}) == {"inner": {"wire": ["bad"]}}

    def single():
        class Item(Schema):
            n = fields.Int()

            @post_load(pass_original=True)
            def show(self, row, original, **kwargs):
                return row["n"], original["n"]

        return Item().load({"n": "2"}) == (2, "2")

    return measure((
        default_many, errors, lambda: pairs([5]), lambda: errors(invalid=True),
        lambda: errors(name="_schema"), lambda: pairs([]),
    ), {
        "alias": lambda: errors("wire") == {"wire": ["invalid"]},
        "excluded": lambda: errors("skip", excluded=True) == {"skip": ["invalid"]},
        "index": lambda: errors("id", many=True) == {0: {"id": ["invalid"]}},
        "empty_alias": lambda: errors("") == {"": ["invalid"]},
        "nested": nested,
    }, {
        "extended": lambda: pairs([12]) == [[7, "7"], [3, "3"], [12, None]],
        "multiple": lambda: pairs([0, 42]) == [[7, "7"], [3, "3"], [0, None], [42, None]],
    }, {
        "ordinary": lambda: pairs([]) == [[7, "7"], [3, "3"]],
        "single": single,
        "no_original": lambda: pairs([1], False) == [[7, None], [3, None], [1, None]],
        "unknown": lambda: errors(name="other") == {"other": ["invalid"]},
        "schema": lambda: errors(name="_schema") == {"_schema": ["invalid"]},
        "field": lambda: errors(alias="ext", invalid=True) == {"ext": ["Not a valid integer."]},
    }, (ValidationError,))


if __name__ == "__main__":
    root = Path.cwd()
    sys.path.insert(0, str(root / "src" if (root / "src").is_dir() else root))
    PREFIX = str(root) + os.sep
    MODE = sys.argv[2]
    INDEX = {tuple(v): k for k, v in json.loads(sys.argv[3]).items()}
    run = {"packaging": packaging_cases, "tinydb": tinydb_cases, "sqlparse": sql_cases,
           "marshmallow": marshmallow_cases}[sys.argv[1]]
    print(json.dumps(run(), sort_keys=True, allow_nan=False))
