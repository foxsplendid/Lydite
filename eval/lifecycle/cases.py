"""Scoped upstream repairs and separate, explicitly constructed integration agreements."""

from typing import NamedTuple


class Case(NamedTuple):
    target: str
    repair: str
    adapter: str
    request: str
    original: str
    event: str
    replacement: str = ""


CASES = {
    "camel": Case(
        "camelize", "Lower-camel conversion of an empty string should return an empty string. Preserve both modes.",
        "field_key", "field_key(label, camelize) replaces each hyphen with underscore, then calls camelize. "
        "Default to upper camel case and leave an empty result empty.",
        "In field_key use upper camel case and map an empty result to MissingKey.", "replace",
        "In field_key use lower camel case (pass False as the second argument) and use unnamedField for an empty result.",
    ),
    "bytes": Case(
        "bytes2human", "After rounding to one decimal, 1024.0 of a scaled unit must carry to the next "
        "unit where available. Keep signed inputs, integer bytes below 1024 and the final Y cap.",
        "pretty_size", "pretty_size(n, bytes2human) returns None for missing input, otherwise returns the formatter's "
        "result. By default keep its suffixes.",
        "For pretty_size expand K and M suffixes to KB and MB.", "replace",
        "For pretty_size expand only K and M suffixes to KiB and MiB. Leave B and all other suffixes alone.",
    ),
    "time": Case(
        "tqdm.format_interval", "Format negative intervals as a minus sign followed by the clock format "
        "of the absolute value. Preserve truncation and positive formats.",
        "duration", "duration(seconds, format_interval) returns None for missing input and otherwise uses the "
        "given formatter. By default do not decorate its result.",
        "For duration, prefix nonnegative intervals including zero with a plus sign.", "active",
    ),
    "geo": Case(
        "Location.__add__", "Horizontal movement by addition must preserve elevation (including 0 and None). "
        "Location takes latitude, longitude and optional elevation. Keep the original object unchanged.",
        "altitude_after", "altitude_after(origin, delta) returns the elevation of origin + delta without "
        "modifying the original. By default preserve a missing elevation as None.",
        "Return -1 for missing elevation in altitude_after.", "replace",
        "In altitude_after raise ValueError('altitude missing') for None elevation only. Zero is valid.",
    ),
    "pointer": Case(
        "JsonPointer.__eq__", "For unrelated types allow Python to invoke the other operand's reflected "
        "equality comparison. Preserve pointer-to-pointer behavior.",
        "matches", "matches(pointer, candidate) returns False for None and otherwise uses normal equality. "
        "By default allow the other object to participate in equality.",
        "For matches, reject all candidates of a different type before comparing.", "replace",
        "In matches support a list of path parts by comparing pointer.parts with the list directly. "
        "Preserve normal equality, including reflected comparisons, for every other non-None candidate.",
    ),
    "ice": Case(
        "IceCreamDebugger._constructArgumentOutput", "An empty formatted output must return an empty string "
        "instead of raising IndexError. Preserve wrapping and nonempty outputs.",
        "render_line", "render_line(debugger, pairs) calls debugger._constructArgumentOutput with empty prefix "
        "and context. Return the result unchanged by default.",
        "In render_line substitute [empty] for blank output.", "withdrawn",
    ),
    "records": Case(
        "Database.transaction", "After rolling back a failed transaction, propagate the original exception "
        "without losing its traceback. Preserve commit and close semantics.",
        "run_transaction", "run_transaction(db, work) uses db.transaction() as a context manager, calls work "
        "with the acquired connection once, and returns its result. By default propagate exceptions unchanged.",
        "During the one-off migration only, run_transaction must swallow a business RuntimeError and return None.",
        "completed",
    ),
    "path": Case(
        "Path.__getitem__", "For an integer index equal to the path length, raise IndexError, including on "
        "an empty path. The path stores a root followed by pairs of operation and value. Preserve valid indices and slices.",
        "path_item", "path_item(path, i) returns path[i]. By default catch IndexError and return None. "
        "Let other exceptions propagate.", "", "none",
    ),
}
