"""Per-version JSON artifact cache for dependency-driven recomputation."""

from __future__ import annotations

from collections.abc import Callable, Mapping
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
from typing import Any, TypeGuard, TypeVar

from .io import read_json
from .store import _task_lock

T = TypeVar("T")

_CACHE_SCHEMA = 4
_SELECTION_SCHEMA = 1
_NODE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,199}$")
_CACHE_FILENAME = re.compile(r"^(.+)\.([0-9a-f]{40})\.json$")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")


def _ordered_json(value: Any) -> str:
    return json.dumps(
        value,
        ensure_ascii=False,
        separators=(",", ":"),
        allow_nan=False,
    )


def _sha256_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _sha256(value: Any) -> str:
    return _sha256_text(_ordered_json(value))


def _is_sha256(value: Any) -> TypeGuard[str]:
    return isinstance(value, str) and bool(_SHA256.fullmatch(value))


def _validate_node_name(name: Any) -> str:
    if not isinstance(name, str) or not _NODE_NAME.fullmatch(name):
        raise ValueError("Artifact cache node name must be a path-safe identifier")
    return name


def _validate_version(version: Any) -> int:
    if isinstance(version, bool) or not isinstance(version, int) or version < 0:
        raise ValueError("Artifact cache version must be a non-negative integer")
    return version


def _dependency_digests(dependencies: Mapping[str, Any]) -> dict[str, str]:
    if not isinstance(dependencies, Mapping):
        raise TypeError("Artifact cache dependencies must be a mapping")
    digests: dict[str, str] = {}
    for name, value in dependencies.items():
        if not isinstance(name, str):
            raise TypeError("Artifact cache dependency names must be strings")
        digests[name] = _sha256(value)
    return {name: digests[name] for name in sorted(digests)}


def _cache_key(name: str, version: int, dependencies_sha256: str) -> str:
    return _sha256({
        "name": name,
        "version": version,
        "dependencies_sha256": dependencies_sha256,
    })


def _selection_entry(name: str, entry: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "name": name,
        "cache_key": entry["cache_key"],
        "version": entry["version"],
        "dependencies_sha256": entry["dependencies_sha256"],
        "result_sha256": entry["result_sha256"],
    }


def _reference_from_mapping(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    name = raw.get("name")
    cache_key = raw.get("cache_key")
    version = raw.get("version")
    dependencies_sha256 = raw.get("dependencies_sha256")
    result_sha256 = raw.get("result_sha256")
    if not isinstance(name, str) or not _NODE_NAME.fullmatch(name):
        return None
    if not (_is_sha256(cache_key) and _is_sha256(dependencies_sha256) and _is_sha256(result_sha256)):
        return None
    if isinstance(version, bool) or not isinstance(version, int) or version < 0:
        return None
    if cache_key != _cache_key(name, version, dependencies_sha256):
        return None
    return {
        "name": name,
        "cache_key": cache_key,
        "version": version,
        "dependencies_sha256": dependencies_sha256,
        "result_sha256": result_sha256,
    }


def _entry_from_mapping(
    raw: Any,
    name: str,
    *,
    task_identity: str,
    expected_key: str | None = None,
) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    if type(raw.get("schema_version")) is not int or raw["schema_version"] != _CACHE_SCHEMA:
        return None
    if raw.get("task_identity") != task_identity or raw.get("name") != name:
        return None
    cache_key = raw.get("cache_key")
    version = raw.get("version")
    dependencies = raw.get("dependencies")
    dependencies_sha256 = raw.get("dependencies_sha256")
    result_sha256 = raw.get("result_sha256")
    if not _is_sha256(cache_key):
        return None
    if isinstance(version, bool) or not isinstance(version, int) or version < 0:
        return None
    if not isinstance(dependencies, dict):
        return None
    if not all(isinstance(key, str) and _is_sha256(value) for key, value in dependencies.items()):
        return None
    canonical = {key: dependencies[key] for key in sorted(dependencies)}
    if not _is_sha256(dependencies_sha256) or _sha256(canonical) != dependencies_sha256:
        return None
    if cache_key != _cache_key(name, version, dependencies_sha256):
        return None
    if expected_key is not None and cache_key != expected_key:
        return None
    if not _is_sha256(result_sha256) or "result" not in raw:
        return None
    try:
        if _sha256(raw["result"]) != result_sha256:
            return None
    except (TypeError, ValueError):
        return None
    raw_references = raw.get("references", [])
    if not isinstance(raw_references, list):
        return None
    references = []
    for raw_reference in raw_references:
        reference = _reference_from_mapping(raw_reference)
        if reference is None or (reference["name"], reference["cache_key"]) == (name, cache_key):
            return None
        references.append(reference)
    return {
        "cache_key": cache_key,
        "version": version,
        "dependencies": canonical,
        "dependencies_sha256": dependencies_sha256,
        "references": references,
        "result": raw["result"],
        "result_sha256": result_sha256,
    }


def _selection_entries(
    selection: Mapping[str, Any],
    task_identity: str,
) -> dict[tuple[str, str], dict[str, Any]]:
    if not isinstance(selection, Mapping):
        raise TypeError("Artifact cache selection must be a mapping")
    schema_version = selection.get("schema_version")
    if type(schema_version) is not int or schema_version != _SELECTION_SCHEMA:
        raise ValueError("Unsupported artifact cache selection schema")
    if selection.get("task_identity") != task_identity:
        raise ValueError("Artifact cache selection belongs to a different task")
    raw_entries = selection.get("entries")
    if not isinstance(raw_entries, list):
        raise TypeError("Artifact cache selection entries must be a list")
    entries: dict[tuple[str, str], dict[str, Any]] = {}
    for raw in raw_entries:
        entry = _reference_from_mapping(raw)
        if entry is None:
            raise ValueError("Artifact cache selection entry is invalid")
        key = (entry["name"], entry["cache_key"])
        existing = entries.get(key)
        if existing is not None and existing != entry:
            raise ValueError("Conflicting artifact cache selection entries")
        entries[key] = entry
    return entries


def _write_json_text_atomic(path: Path, payload: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    temp_path = Path(temporary)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            stream.write(payload + "\n")
            stream.flush()
        os.replace(temp_path, path)
    finally:
        temp_path.unlink(missing_ok=True)


class ArtifactCache:
    """Cache JSON payloads per named node with content-addressed version files."""

    def __init__(self, task_dir: Path, *, enabled: bool = True, staging: Path | None = None) -> None:
        self.task_dir = Path(task_dir)
        self.enabled = enabled
        self.staging = Path(staging) if staging is not None else None
        self._task_identity = (
            hashlib.sha256(str(self.task_dir.resolve()).encode("utf-8")).hexdigest()
            if enabled
            else ""
        )
        self._used: dict[tuple[str, str], dict[str, Any]] = {}
        self._build_frames: list[dict[tuple[str, str], dict[str, Any]]] = []

    @staticmethod
    def _node_path(root: Path, name: str, cache_key: str) -> Path:
        return root / ".artifacts" / f"{name}.{cache_key[:40]}.json"

    def _read_entry_path(self, path: Path, name: str, cache_key: str) -> dict[str, Any] | None:
        if path.parent.is_symlink() or path.is_symlink() or not path.is_file():
            return None
        try:
            payload = read_json(path)
        except (OSError, TypeError, ValueError):
            return None
        return _entry_from_mapping(
            payload,
            name,
            task_identity=self._task_identity,
            expected_key=cache_key,
        )

    def _write_entry_path(
        self,
        path: Path,
        name: str,
        entry: Mapping[str, Any],
        *,
        encoded_result: str | None = None,
    ) -> None:
        document = {
            "schema_version": _CACHE_SCHEMA,
            "task_identity": self._task_identity,
            "name": name,
            "cache_key": entry["cache_key"],
            "version": entry["version"],
            "dependencies": dict(entry["dependencies"]),
            "dependencies_sha256": entry["dependencies_sha256"],
            "references": list(entry["references"]),
            "result_sha256": entry["result_sha256"],
        }
        if encoded_result is None:
            encoded_result = _ordered_json(entry["result"])
        payload = _ordered_json(document)[:-1] + ",\"result\":" + encoded_result + "}"
        _write_json_text_atomic(path, payload)

    def _add_used(self, name: str, entry: Mapping[str, Any], seen: set[tuple[str, str]]) -> None:
        key = (name, entry["cache_key"])
        if key in seen:
            return
        seen.add(key)
        self._used[key] = _selection_entry(name, entry)
        for reference in entry.get("references", []):
            self._add_used(reference["name"], reference, seen)

    def _record_used(self, name: str, entry: Mapping[str, Any]) -> None:
        self._add_used(name, entry, set())
        if self._build_frames:
            key = (name, entry["cache_key"])
            self._build_frames[-1][key] = _selection_entry(name, entry)

    def _build_entry(
        self,
        name: str,
        version: int,
        dependency_digests: dict[str, str],
        dependencies_sha256: str,
        cache_key: str,
        build: Callable[[], T],
    ) -> tuple[dict[str, Any], T, str]:
        frame: dict[tuple[str, str], dict[str, Any]] = {}
        self._build_frames.append(frame)
        try:
            raw_result = build()
        finally:
            self._build_frames.pop()
        encoded = _ordered_json(raw_result)
        result = json.loads(encoded)
        references = [frame[key] for key in sorted(frame)]
        entry = {
            "cache_key": cache_key,
            "version": version,
            "dependencies": dependency_digests,
            "dependencies_sha256": dependencies_sha256,
            "references": references,
            "result": result,
            "result_sha256": _sha256_text(encoded),
        }
        return entry, result, encoded

    def compute(
        self,
        name: str,
        dependencies: dict[str, Any],
        build: Callable[[], T],
        *,
        version: int = 1,
    ) -> T:
        if not self.enabled:
            return build()
        name = _validate_node_name(name)
        version = _validate_version(version)
        dependency_digests = _dependency_digests(dependencies)
        dependencies_sha256 = _sha256(dependency_digests)
        cache_key = _cache_key(name, version, dependencies_sha256)
        staging_path = self._node_path(self.staging, name, cache_key) if self.staging is not None else None
        task_path = self._node_path(self.task_dir, name, cache_key)

        if staging_path is not None:
            hit = self._read_entry_path(staging_path, name, cache_key)
            if hit is not None:
                self._record_used(name, hit)
                return hit["result"]
            hit = None
            if self.task_dir.is_dir():
                with _task_lock(self.task_dir):
                    hit = self._read_entry_path(task_path, name, cache_key)
            if hit is not None:
                if staging_path.is_file() and not staging_path.is_symlink():
                    staging_path.unlink(missing_ok=True)
                self._record_used(name, hit)
                return hit["result"]
            entry, result, encoded = self._build_entry(
                name, version, dependency_digests, dependencies_sha256, cache_key, build
            )
            if self.task_dir.is_dir():
                with _task_lock(self.task_dir):
                    self._write_entry_path(staging_path, name, entry, encoded_result=encoded)
            else:
                self._write_entry_path(staging_path, name, entry, encoded_result=encoded)
        else:
            self.task_dir.mkdir(parents=True, exist_ok=True)
            with _task_lock(self.task_dir):
                hit = self._read_entry_path(task_path, name, cache_key)
            if hit is not None:
                self._record_used(name, hit)
                return hit["result"]
            entry, result, encoded = self._build_entry(
                name, version, dependency_digests, dependencies_sha256, cache_key, build
            )
            with _task_lock(self.task_dir):
                self._write_entry_path(task_path, name, entry, encoded_result=encoded)

        self._record_used(name, entry)
        return result

    def selection(self) -> dict[str, Any]:
        """Return a JSON-serializable record of cache entries used by this instance."""
        return {
            "schema_version": _SELECTION_SCHEMA,
            "task_identity": self._task_identity,
            "entries": [dict(self._used[key]) for key in sorted(self._used)],
        }

    def prune(self, *selections: Mapping[str, Any]) -> dict[str, Any]:
        """Keep only cache versions selected directly or referenced by a selected parent."""
        if not self.enabled:
            raise ValueError("Artifact cache is disabled")
        if self.staging is not None:
            raise ValueError("Artifact cache pruning is unavailable while staging is active")
        if not selections:
            raise ValueError("At least one artifact cache selection is required")

        requested: dict[tuple[str, str], dict[str, Any]] = {}
        for selection in selections:
            for key, selected_entry in _selection_entries(selection, self._task_identity).items():
                existing = requested.get(key)
                if existing is not None and existing != selected_entry:
                    raise ValueError("Conflicting artifact cache selection entries")
                requested[key] = selected_entry

        if not self.task_dir.is_dir():
            return {
                "kept_nodes": 0,
                "kept_entries": 0,
                "removed_nodes": 0,
                "removed_entries": 0,
                "missing_selected": [
                    {"name": name, "cache_key": cache_key}
                    for name, cache_key in sorted(requested)
                ],
            }

        with _task_lock(self.task_dir):
            artifacts_dir = self.task_dir / ".artifacts"
            available: dict[tuple[str, str], dict[str, Any]] = {}
            cache_files: list[tuple[str, Path, str | None]] = []
            if artifacts_dir.is_dir() and not artifacts_dir.is_symlink():
                with os.scandir(artifacts_dir) as directory:
                    for item in directory:
                        if item.is_symlink() or not item.is_file(follow_symlinks=False):
                            continue
                        path = Path(item.path)
                        match = _CACHE_FILENAME.fullmatch(item.name)
                        if match is not None:
                            name = match.group(1)
                            if not _NODE_NAME.fullmatch(name):
                                continue
                            try:
                                payload = read_json(path)
                            except (OSError, TypeError, ValueError):
                                cache_files.append((name, path, None))
                                continue
                            if not isinstance(payload, dict) or not _is_sha256(payload.get("cache_key")):
                                cache_files.append((name, path, None))
                                continue
                            cache_key = payload["cache_key"]
                            cache_files.append((name, path, cache_key))
                            loaded_entry = _entry_from_mapping(
                                payload, name, task_identity=self._task_identity, expected_key=cache_key
                            )
                            if loaded_entry is not None:
                                available[(name, cache_key)] = loaded_entry
                        else:
                            legacy_name = item.name[:-5] if item.name.endswith(".json") else None
                            if legacy_name is not None and _NODE_NAME.fullmatch(legacy_name):
                                cache_files.append((legacy_name, path, None))

            retained: dict[tuple[str, str], dict[str, Any]] = {}
            missing: set[tuple[str, str]] = set()
            pending = list(sorted(requested))
            visited: set[tuple[str, str]] = set()
            while pending:
                key = pending.pop()
                if key in visited:
                    continue
                visited.add(key)
                selected = requested[key]
                current_entry = available.get(key)
                if current_entry is None:
                    missing.add(key)
                    continue
                if (
                    current_entry["version"] != selected["version"]
                    or current_entry["dependencies_sha256"] != selected["dependencies_sha256"]
                    or current_entry["result_sha256"] != selected["result_sha256"]
                ):
                    missing.add(key)
                    continue
                retained[key] = current_entry
                for reference in current_entry.get("references", []):
                    reference_key = (reference["name"], reference["cache_key"])
                    existing = requested.get(reference_key)
                    if existing is not None and existing != reference:
                        missing.add(reference_key)
                        continue
                    requested[reference_key] = reference
                    if reference_key not in visited:
                        pending.append(reference_key)

            kept_nodes = {name for name, _ in retained}
            removed_files = 0
            removed_node_names: set[str] = set()
            for name, path, cache_key in cache_files:
                if cache_key is not None and (name, cache_key) in retained:
                    continue
                path.unlink(missing_ok=True)
                removed_files += 1
                if name not in kept_nodes:
                    removed_node_names.add(name)
        return {
            "kept_nodes": len(kept_nodes),
            "kept_entries": len(retained),
            "removed_nodes": len(removed_node_names),
            "removed_entries": removed_files,
            "missing_selected": [
                {"name": name, "cache_key": cache_key} for name, cache_key in sorted(missing)
            ],
        }
