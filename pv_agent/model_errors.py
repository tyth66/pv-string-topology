"""Classify model-provider failures into stable, secret-free categories."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

import httpx
import openai
from langchain_core.exceptions import (
    ContextOverflowError,
    IncompleteStreamError,
    ModelAPIError,
    ModelAuthenticationError,
    ModelConnectionError,
    ModelError,
    ModelInvalidRequestError,
    ModelNotFoundError,
    ModelPermissionDeniedError,
    ModelRateLimitError,
    ModelRefusalError,
    ModelTimeoutError,
)
from litellm.exceptions import (
    APIError as LiteLLMAPIError,
    BudgetExceededError,
    ContextWindowExceededError,
    ModelNotMappedError,
)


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
_LANGCHAIN_STATUS_ERRORS: tuple[tuple[type[ModelError], int], ...] = (
    (ModelAuthenticationError, 401),
    (ModelPermissionDeniedError, 403),
    (ModelInvalidRequestError, 400),
    (ModelNotFoundError, 404),
    (ModelRateLimitError, 429),
)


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


def _langchain_failure(exc: ModelError) -> ModelFailure:
    for error_type, status_code in _LANGCHAIN_STATUS_ERRORS:
        if isinstance(exc, error_type):
            return _classified_status(status_code)
    if isinstance(exc, ContextOverflowError):
        return ModelFailure("model_context_overflow", False)
    if isinstance(exc, ModelRefusalError):
        return ModelFailure("model_refusal", False)
    if isinstance(exc, ModelTimeoutError):
        return ModelFailure("model_timeout", True)
    if isinstance(exc, ModelConnectionError):
        return ModelFailure("model_connection_error", True)
    if isinstance(exc, IncompleteStreamError):
        return ModelFailure("model_stream_incomplete", True)
    if isinstance(exc, ModelAPIError):
        return ModelFailure("model_service_unavailable", True)
    return ModelFailure("model_error", bool(exc.is_retryable))


def classify_model_error(exc: BaseException) -> ModelFailure | None:
    """Return a classification only for known model-provider exceptions."""
    if not isinstance(exc, Exception):
        return None
    if isinstance(exc, ModelError):
        return _langchain_failure(exc)
    if isinstance(exc, BudgetExceededError):
        return ModelFailure("model_budget_exceeded", False)
    if isinstance(exc, ContextWindowExceededError):
        return ModelFailure("model_context_overflow", False, 400)
    if isinstance(exc, ModelNotMappedError):
        return ModelFailure("model_configuration_error", False)
    if isinstance(exc, (openai.APITimeoutError, httpx.TimeoutException)):
        return ModelFailure("model_timeout", True)
    if isinstance(exc, (openai.APIConnectionError, httpx.TransportError)):
        return ModelFailure("model_connection_error", True)
    if isinstance(exc, LiteLLMAPIError):
        return _status_failure(exc.status_code) or ModelFailure("model_api_error", False)
    if isinstance(exc, openai.APIStatusError):
        return _status_failure(exc.status_code) or ModelFailure("model_api_error", False)
    if isinstance(exc, httpx.HTTPStatusError):
        return _status_failure(exc.response.status_code) or ModelFailure("model_api_error", False)
    if isinstance(exc, openai.APIError):
        return ModelFailure("model_api_error", False)
    return None


def is_model_error(exc: BaseException) -> bool:
    return classify_model_error(exc) is not None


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


def model_failure_message(exc: BaseException, attempts_made: int) -> str:
    failure = classify_model_error(exc)
    if failure is None:
        raise exc
    return _failure_detail(failure.type, failure.retryable, failure.status_code, attempts_made)


def model_failure_record(
    failure: ModelFailure,
    exc: BaseException,
    attempts: int,
) -> dict[str, Any]:
    record: dict[str, Any] = {
        "type": failure.type,
        "retryable": failure.retryable,
        "error_type": type(exc).__name__,
        "attempts": attempts,
    }
    if failure.status_code is not None:
        record["status_code"] = failure.status_code
    return record


def model_failure_problem(record: Mapping[str, Any]) -> dict[str, Any]:
    retryable = bool(record["retryable"])
    attempts = int(record["attempts"])
    problem: dict[str, Any] = {
        "type": record["type"],
        "reason": "retry_exhausted" if retryable else "non_retryable",
        "error_type": record["error_type"],
        "retryable": retryable,
        "attempts": attempts,
        "detail": _failure_detail(
            str(record["type"]),
            retryable,
            record.get("status_code"),
            attempts,
        ),
    }
    if record.get("status_code") is not None:
        problem["status_code"] = record["status_code"]
    return problem
