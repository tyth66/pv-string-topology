"""Stable categories for errors crossing service boundary adapters."""

from __future__ import annotations

VALIDATION = "validation"
CONFLICT = "conflict"
EXTERNAL_SERVICE = "external_service"
STORAGE = "storage"
CONCURRENCY = "concurrency"
MODEL = "model"
INTERNAL = "internal"


def error_category(error: BaseException) -> str:
    """Classify a boundary error without depending on optional SDK imports."""
    names = {cls.__name__ for cls in type(error).__mro__}
    modules = {cls.__module__.split(".", 1)[0] for cls in type(error).__mro__}
    if names & {"LeaseLost", "AttemptLost", "RetryableJobError"}:
        return CONCURRENCY
    if names & {"StorageIntegrityError", "WorkspacePersistenceError"}:
        return STORAGE
    if names & {"ValidationError", "PydanticValidationError"}:
        return VALIDATION
    if names & {"DuplicateKeyError", "IntegrityError", "StaleVersionError"}:
        return CONFLICT
    if names & {"S3Error", "PyMongoError", "SQLAlchemyError", "RedisError", "HTTPError", "RequestException"}:
        return EXTERNAL_SERVICE
    if "pv_agent" in modules and (names & {"ModelError", "ModelInvocationError"} or any("Model" in name for name in names)):
        return MODEL
    if isinstance(error, (TimeoutError, ConnectionError, OSError)):
        return EXTERNAL_SERVICE
    if isinstance(error, (ValueError, TypeError, KeyError)):
        return VALIDATION
    return INTERNAL
