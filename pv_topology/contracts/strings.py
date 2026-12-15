"""Canonical string identifiers shared by access matching and queries."""

from __future__ import annotations

import re

COUNT_SUFFIX = re.compile(r"([^(（]+)[(（]([0-9]+)[)）]")


def base_string_id(value):
    if not isinstance(value, str):
        return "", None
    base = value.split("@", 1)[0]
    match = COUNT_SUFFIX.fullmatch(base)
    return (match[1], int(match[2])) if match else (base, None)


def match_key(value):
    return "".join(base_string_id(value)[0].split())
