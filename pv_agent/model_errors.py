"""Classify model-provider failures into stable, secret-free categories."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any
import re

import httpx


STATUS_CLASSIFICATIONS: dict[int, tuple[str, bool]] = {
    400: ("model_invalid_request", False),
    401: ("model_authentication_failed", False),
    402: ("model_budget_exceeded", False),
    403: ("model_access_denied", False),
    404: ("model_not_found", False),
    408: ("model_timeout", True),
    409: ("model_conflict", True),
    413: ("model_invalid_request", False),
    422: ("model_invalid_request", False),
    429: ("model_rate_limited", True),
}


@dataclass(frozen=True, slots=True)
class ModelFailure:
    type: str
    retryable: bool
    status_code: int | None = None


def _classified_status(status_code: int) -> ModelFailure:
    category, retryable = STATUS_CLASSIFICATIONS[status_code]
    return ModelFailure(category, retryable, status_code)


def _status_failure(status_code: object) -> ModelFailure | None:
    if (
        isinstance(status_code, bool)
        or not isinstance(status_code, int)
        or not 100 <= status_code <= 599
    ):
        return None
    if status_code in STATUS_CLASSIFICATIONS:
        return _classified_status(status_code)
    if status_code >= 500:
        return ModelFailure("model_service_unavailable", True, status_code)
    if status_code >= 400:
        return ModelFailure("model_request_rejected", False, status_code)
    return ModelFailure("model_api_error", False, status_code)


class PiModelError(RuntimeError):
    """Only expose a recognized HTTP status from the Pi provider error envelope."""

    def __init__(self, message: str, attempts: int):
        match = re.match(r"^([45][0-9]{2})(?:[: ]|$)", message)
        self.status_code = int(match[1]) if match else None
        self.failure = _status_failure(self.status_code) or ModelFailure("model_api_error", False)
        self.problem: dict[str, Any] = {
            "type": self.failure.type,
            "reason": "retry_exhausted" if self.failure.retryable else "non_retryable",
            "error_type": type(self).__name__,
            "retryable": self.failure.retryable,
            "attempts": attempts,
            "detail": _failure_detail(self.failure.type, self.failure.retryable, self.status_code, attempts),
        }
        if self.status_code is not None:
            self.problem["status_code"] = self.status_code
        super().__init__(self.problem["detail"])


def classify_model_error(exc: BaseException) -> ModelFailure | None:
    if isinstance(exc, PiModelError):
        return exc.failure
    if isinstance(exc, httpx.TimeoutException):
        return ModelFailure("model_timeout", True)
    if isinstance(exc, httpx.TransportError):
        return ModelFailure("model_connection_error", True)
    if isinstance(exc, httpx.HTTPStatusError):
        return _status_failure(exc.response.status_code)
    return None


def is_retryable_model_error(exc: BaseException) -> bool:
    failure = classify_model_error(exc)
    return failure is not None and failure.retryable


def _failure_detail(
    failure_type: str,
    retryable: bool,
    status_code: int | None,
    attempts_made: int,
) -> str:
    status = f" HTTP {status_code}" if status_code is not None else ""
    if retryable:
        attempt_word = "attempt" if attempts_made == 1 else "attempts"
        outcome = f"retry limit reached after {attempts_made} {attempt_word}"
    else:
        outcome = "non-retryable"
    return f"Model call failed ({failure_type}{status}; {outcome})."
