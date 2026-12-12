"""Validate line edits without executing a submission. Only reviewed trials may enter replay."""

import ast
import json

from .protocol import ANSWER_LIMIT, span
from .source import canonical


def _outside(tree: ast.Module, selector: str) -> str:
    """Mask only the editable body. A dedent must not change surrounding code."""
    node = tree
    for name in selector.split("."):
        node, = [n for n in node.body if getattr(n, "name", "") == name]
    node.body = node.body[:int(ast.get_docstring(node) is not None)]
    return ast.dump(tree)


def patch(code: str, selector: str, answer: str) -> str | None:
    if len(answer.encode()) > ANSWER_LIMIT:
        raise ValueError("Response over budget")
    data = json.loads(answer)
    if not isinstance(data, dict) or set(data) != {"edits"} or not isinstance(data["edits"], list):
        raise ValueError("Expected a list of edits")
    if not data["edits"]:
        return None
    start, last, _ = span(code, selector)
    lines = code.splitlines(keepends=True)
    edits = []
    for edit in data["edits"]:
        if not isinstance(edit, list) or len(edit) != 3:
            raise ValueError("Each edit must be a triple")
        lo, hi, text = edit
        if (type(lo) is not int or type(hi) is not int or not 1 <= lo <= hi <= last - start + 1
                or not isinstance(text, str)):
            raise ValueError("Invalid line range or replacement")
        edits.append((lo, hi, text))
    limit = last - start + 2
    for lo, hi, text in sorted(edits, reverse=True):
        if hi >= limit:
            raise ValueError("Overlapping ranges")
        lines[start + lo - 2:start + hi - 1] = [text.rstrip("\n") + "\n"] if text else []
        limit = lo
    updated = "".join(lines)
    compile(updated, "<repair>", "exec")
    if _outside(ast.parse(code), selector) != _outside(ast.parse(updated), selector):
        raise ValueError("Changed source outside the selected body")
    return updated


def reference(code: str, fixed: str, selector: str) -> str:
    """Confirm that the upstream body alone fits the answer budget and passes on the base tree."""
    lo, hi, _ = span(code, selector)
    a, b, _ = span(fixed, selector)
    old, new = code.splitlines()[lo - 1:hi], fixed.splitlines()[a - 1:b]
    start = 0
    while start + 1 < min(len(old), len(new)) and old[start] == new[start]:
        start += 1
    while min(len(old), len(new)) > start + 1 and old[-1] == new[-1]:
        old.pop()
        new.pop()
    edit = canonical({"edits": [[start + 1, len(old), "\n".join(new[start:])]]})
    return patch(code, selector, edit)
