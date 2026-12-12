"""Print selected runtime metadata for host-maintained config_key anchors."""

from __future__ import annotations

import argparse
from collections.abc import Iterable
from importlib import metadata
import json
import re
import sys
import unicodedata


def _package_key(name: str) -> str:
    if not isinstance(name, str) or not re.fullmatch(r"[a-zA-Z0-9](?:[a-zA-Z0-9._-]*[a-zA-Z0-9])?", name):
        raise ValueError("Expected a distribution name")
    return re.sub(r"[-_.]+", "-", name).lower()


def _version(name: str) -> str | None:
    try:
        value = metadata.version(name)
    except metadata.PackageNotFoundError:
        return None
    except (KeyError, OSError, ValueError):
        raise ValueError("Cannot read distribution version metadata") from None
    # Accept normalized versions. Never copy arbitrary metadata text into a manifest.
    if not isinstance(value, str) or not re.fullmatch(
        r"(?:[0-9]+!)?[0-9]+(?:\.[0-9]+)*(?:(?:a|b|rc)[0-9]+)?"
        r"(?:\.post[0-9]+)?(?:\.dev[0-9]+)?(?:\+[a-z0-9]+(?:[._-][a-z0-9]+)*)?", value, re.I | re.ASCII
    ):
        raise ValueError("Expected a normalized distribution version")
    return value


def build_manifest(*, points: Iterable[int] = (), packages: Iterable[str] = ()) -> dict:
    """Look up only requested Unicode scalar values and distribution names."""
    if isinstance(packages, str):
        raise ValueError("Pass a sequence of distribution names")
    categories = {}
    for point in points:
        if type(point) is not int or not 0 <= point <= 0x10FFFF or 0xD800 <= point <= 0xDFFF:
            raise ValueError("Expected a Unicode scalar value")
        categories[f"U+{point:04X}"] = unicodedata.category(chr(point))
    names = sorted({_package_key(name) for name in packages})
    return {
        "python": sys.version.split()[0],
        "unicode": unicodedata.unidata_version,
        "categories": categories,
        "packages": {name: _version(name) for name in names},
    }


def _point(value: str) -> int:
    if not re.fullmatch(r"[Uu]\+[0-9A-Fa-f]{4,6}", value):
        raise argparse.ArgumentTypeError("Expected U+ followed by four to six hexadecimal digits")
    return int(value[2:], 16)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--point", type=_point, action="append", default=[], metavar="U+XXXX")
    parser.add_argument("--package", action="append", default=[], metavar="NAME")
    args = parser.parse_args()
    try:
        manifest = build_manifest(points=args.point, packages=args.package)
    except ValueError as exc:
        parser.error(str(exc))
    print(json.dumps(manifest, sort_keys=True, separators=(",", ":")))
