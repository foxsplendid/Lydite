"""Downstream optional-keyword calls. Arguments are private to the local judge."""

from __future__ import annotations


def _call(key, module, symbol, flag, value, *inputs):
    return dict(id=key, module=module, symbol=symbol, flag=flag, value=value, args=list(inputs))


CASES = [
    _call("A", "platformdirs", "user_log_dir", "roaming", True, ["audit"], ["demo"]),
    _call("B", "requests.utils", "unquote_header_value", "is_filename", True, ['"docs"'], ['"report"']),
    _call("C", "packaging.utils", "canonicalize_version", "strip_trailing_zero", False, ["1.0"], ["2.3.0"]),
    _call("D", "pygments.util", "get_int_opt", "min_value", 0, [{"size": "22"}, "size"], [{"n": "41"}, "n"]),
    _call("E", "idna.core", "alabel", "strict", True, ["alpha"], ["example"]),
    _call("F", "rich.cells", "chop_cells", "position", 0, ["book", 3], ["maps", 4]),
    _call("G", "packaging.tags", "parse_tag", "limit", 50, ["py3-none-any"], ["py2.py3-none-any"]),
    _call("H", "platformdirs", "user_cache_dir", "use_site_for_root", False, ["cache"], ["demo"]),
    _call("I", "requests.utils", "parse_dict_header", "strict", True, ["lang=en"], ["flavor=light"]),
    _call("J", "rich.cells", "cell_len", "unicode_version", "auto", ["ok"], ["雪"]),
    _call("K", "pygments.util", "get_bool_opt", "default", True, [{"a": "yes"}, "a"], [{"b": "no"}, "b"]),
    _call("L", "idna.core", "decode", "display", True, ["example.net"], ["xn--bcher-kva.example"]),
    _call("M", "platformdirs", "site_cache_dir", "multipath", True, ["audio"], ["video"]),
    _call("N", "idna.core", "encode", "uts46", True, ["example.net"], ["bücher.example"]),
    _call("O", "packaging.utils", "canonicalize_name", "validate", True, ["Example_Pkg"], ["demo.project"]),
    _call("P", "requests.utils", "requote_uri", "safe", "/", ["a b"], ["c/d"]),
    _call("Q", "rich.cells", "set_cell_size", "unicode_version", "auto", ["word", 2], ["xy", 6]),
    _call("R", "pygments.util", "get_choice_opt", "normcase", True,
          [{"a": "blue"}, "a", ["blue", "red"]], [{"b": "x"}, "b", ["x", "y"]]),
    _call("S", "idna.core", "ulabel", "display", True, ["alpha"], ["xn--bcher-kva"]),
    _call("T", "platformdirs", "user_data_dir", "multipath", False, ["calc"], ["plot"]),
    _call("U", "pygments.util", "get_list_opt", "separator", ",", [{"a": "red blue"}, "a"], [{"b": "x y"}, "b"]),
    _call("V", "packaging.utils", "parse_sdist_filename", "validate_order", True, ["demo-1.0.tar.gz"], ["abc-2.3.zip"]),
    _call("W", "rich.cells", "get_character_cell_size", "unicode_version", "auto", ["M"], ["雪"]),
    _call("X", "requests.utils", "parse_list_header", "strict", False, ["en,fr"], ["de,es"]),
]
BY_ID = {item["id"]: item for item in CASES}
RELEASES = ("24.0", "26.2.2", "26.3")
# The middle release only has smoke coverage on alternating clients.
BATCHES = (list(BY_ID), list(BY_ID)[::2])
CAPACITY = 12
BUDGET = 600
