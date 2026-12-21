"""Small thread-safe cache with entry-count and estimated-memory limits."""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Callable, Iterator, Mapping, MutableMapping
from dataclasses import fields, is_dataclass
import sys
import threading
from typing import Any, TypeVar

K = TypeVar("K")
V = TypeVar("V")
_MISSING = object()


def estimate_memory(value: Any, _seen: set[int] | None = None) -> int:
    """Estimate the transitive shallow allocation size of JSON-like values."""
    seen = _seen if _seen is not None else set()
    marker = id(value)
    if marker in seen:
        return 0
    seen.add(marker)
    size = sys.getsizeof(value)
    if isinstance(value, Mapping):
        for key, item in value.items():
            size += estimate_memory(key, seen) + estimate_memory(item, seen)
    elif isinstance(value, (list, tuple, set, frozenset)):
        for item in value:
            size += estimate_memory(item, seen)
    elif is_dataclass(value) and not isinstance(value, type):
        attributes = vars(value).values() if hasattr(value, "__dict__") else (
            getattr(value, field.name) for field in fields(value)
        )
        for item in attributes:
            size += estimate_memory(item, seen)
    return size


class BoundedCache(MutableMapping[K, V]):
    """LRU mapping bounded by entry count and estimated value memory."""

    def __init__(
        self,
        *,
        max_entries: int,
        max_bytes: int,
        size_of: Callable[[V], int] = estimate_memory,
        is_valid: Callable[[K], bool] | None = None,
    ) -> None:
        if type(max_entries) is not int or max_entries < 1:
            raise ValueError("max_entries must be a positive integer")
        if type(max_bytes) is not int or max_bytes < 1:
            raise ValueError("max_bytes must be a positive integer")
        self.max_entries = max_entries
        self.max_bytes = max_bytes
        self._entries: OrderedDict[K, tuple[V, int]] = OrderedDict()
        self._bytes = 0
        self._size_of = size_of
        self._is_valid = is_valid
        self._lock = threading.RLock()

    @property
    def current_bytes(self) -> int:
        with self._lock:
            self._prune_invalid()
            return self._bytes

    def _prune_invalid(self) -> None:
        if self._is_valid is None:
            return
        for key in tuple(self._entries):
            if not self._is_valid(key):
                self._remove(key)

    def _remove(self, key: K) -> tuple[V, int] | None:
        entry = self._entries.pop(key, None)
        if entry is not None:
            self._bytes -= entry[1]
        return entry

    def _evict(self) -> None:
        while self._entries and (
            len(self._entries) > self.max_entries or self._bytes > self.max_bytes
        ):
            _, (_, size) = self._entries.popitem(last=False)
            self._bytes -= size

    def __getitem__(self, key: K) -> V:
        with self._lock:
            self._prune_invalid()
            value, _ = self._entries[key]
            self._entries.move_to_end(key)
            return value

    def __setitem__(self, key: K, value: V) -> None:
        size = self._size_of(value)
        if type(size) is not int or size < 0:
            raise ValueError("cache sizes must be non-negative integers")
        with self._lock:
            self._prune_invalid()
            self._remove(key)
            if (self._is_valid is not None and not self._is_valid(key)) or size > self.max_bytes:
                return
            self._entries[key] = value, size
            self._bytes += size
            self._evict()

    def __delitem__(self, key: K) -> None:
        with self._lock:
            self._prune_invalid()
            if self._remove(key) is None:
                raise KeyError(key)

    def __iter__(self) -> Iterator[K]:
        with self._lock:
            self._prune_invalid()
            return iter(tuple(self._entries))

    def __len__(self) -> int:
        with self._lock:
            self._prune_invalid()
            return len(self._entries)

    def pop(self, key: K, default: Any = _MISSING) -> V | Any:
        with self._lock:
            self._prune_invalid()
            entry = self._remove(key)
            if entry is not None:
                return entry[0]
            if default is _MISSING:
                raise KeyError(key)
            return default

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()
            self._bytes = 0
