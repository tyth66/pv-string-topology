"""Marker decorator for declared exception boundary adapters."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, TypeVar

_F = TypeVar("_F", bound=Callable[..., Any])


def boundary_adapter(function: _F) -> _F:
    """Declare that a function may normalize broad external exceptions."""
    return function

DELIVERY_BOUNDARY_ERRORS = (OSError, ValueError, TypeError, KeyError, RuntimeError, AttributeError)
