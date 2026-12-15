"""Shared consistency rules for repeated model reads."""

from __future__ import annotations

from collections import Counter
from typing import Any, Callable, TypeVar

T = TypeVar("T")


def read_consistent(read: Callable[[], T | None], *, attempts: int = 3) -> tuple[T | None, int]:
    """Repeat a model read until two identical valid values or an exact majority of three."""
    values: list[T | None] = []
    for attempt in range(1, attempts + 1):
        value = read()
        values.append(value)
        if len(values) >= 2 and value is not None and value == values[-2]:
            return value, len(values)
        if attempt == attempts:
            for candidate in values:
                if candidate is not None and sum(1 for other in values if other == candidate) >= 2:
                    return candidate, len(values)
    return None, len(values)


def read_keyed_consistent(read: Callable[[], Any], key: Callable[[Any], Any], *, attempts: int = 3,
                          ignore_none: bool = False) -> tuple[Any, int]:
    """Repeat a model read and compare equal keys; optionally ignore invalid None reads."""
    values: list[Any] = []
    keys: list[Any] = []
    for attempt in range(1, attempts + 1):
        value = read()
        values.append(value)
        keys.append(None if ignore_none and value is None else key(value))
        if len(values) >= 2 and (not ignore_none or (values[-1] is not None and values[-2] is not None)):
            if keys[-1] == keys[-2]:
                return value, len(values)
        if attempt == attempts:
            for index, candidate in enumerate(values):
                if ignore_none and candidate is None:
                    continue
                votes = sum(1 for other, other_candidate in zip(keys, values)
                            if (not ignore_none or other_candidate is not None) and other == keys[index])
                if votes >= 2:
                    return candidate, len(values)
    return None, len(values)


def read_majority_sequence(read: Callable[[], list[str] | None], length: int, *,
                           attempts: int = 3) -> tuple[list[str] | None, int]:
    """Repeat a per-position character read; after three reads, require a 2-vote majority per slot."""
    values: list[list[str] | None] = []
    for attempt in range(1, attempts + 1):
        value = read()
        values.append(value)
        if len(values) >= 2 and value is not None and value == values[-2]:
            return value, len(values)
        if attempt == attempts:
            valid = [item for item in values if item is not None]
            if len(valid) >= 2:
                candidate: list[str] | None = []
                for index in range(length):
                    counts = Counter(item[index] for item in valid)
                    character, count = counts.most_common(1)[0]
                    if count < 2:
                        candidate = None
                        break
                    candidate.append(character)
                return candidate, len(values)
    return None, len(values)
