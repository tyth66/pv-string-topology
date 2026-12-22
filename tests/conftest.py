"""Shared pytest fixtures exposed to contract tests."""

from importlib.util import find_spec

if all(find_spec(name) for name in ("pymongo", "minio", "langgraph.checkpoint.mongodb", "pydantic_settings")):
    from test_service_storage import services

    __all__ = ["services"]
