#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Allow `python -m lydite ...` execution."""

from __future__ import annotations

from lydite.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
