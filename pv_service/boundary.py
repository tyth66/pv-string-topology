"""Concrete exception families handled by service boundary adapters."""

from __future__ import annotations

from celery.exceptions import CeleryError
from kombu.exceptions import KombuError
from minio.error import S3Error
from pymongo.errors import PyMongoError
from redis.exceptions import RedisError
from sqlalchemy.exc import SQLAlchemyError
from urllib3.exceptions import HTTPError as Urllib3HTTPError

SERVICE_BOUNDARY_ERRORS = (
    S3Error,
    PyMongoError,
    RedisError,
    SQLAlchemyError,
    Urllib3HTTPError,
    OSError,
    ValueError,
    TypeError,
    KeyError,
    RuntimeError,
    TimeoutError,
    ConnectionError,
)

CLOSE_BOUNDARY_ERRORS = SERVICE_BOUNDARY_ERRORS + (AttributeError,)
API_BOUNDARY_ERRORS = SERVICE_BOUNDARY_ERRORS + (ImportError, AttributeError, CeleryError, KombuError)
REDIS_BOUNDARY_ERRORS = (RedisError, OSError, RuntimeError, TimeoutError, ConnectionError, ValueError)
