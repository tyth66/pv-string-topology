"""Dependency-light local drafts for drawing facts."""

from __future__ import annotations

from collections import Counter, defaultdict
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import asdict, is_dataclass
import hashlib
import json
from math import isfinite
import os
from pathlib import Path
import re
from typing import Any, Iterable, Mapping, Sequence

_RULES = "drawing-facts/engineering-local-1"
_SECTIONS = ("survey", "evidence", "objects", "relations", "claims", "gaps", "computations")
_FIELDS = ("membership", "order", "inverter", "mppt", "terminal", "connection_order", "target")
_DRAFT_SCHEMA = "drawing-facts/2"
_WORKSPACE_PY = re.compile(r"(?:\w[\w.-]*/)*\w[\w.-]*\.py")
_OUTPUT_JSON = re.compile(r"\w[\w.-]*\.json")
_UNSET = object()
RELATION_TARGETS = {
    "series": {"membership": "module", "order": "module"},
    "string_connections": {"inverter": "inverter", "mppt": "mppt", "terminal": "terminal",
                           "connection_order": "position"},
    "mppt_inverters": {"target": "inverter"},
    "terminal_mppts": {"target": "mppt"},
}
_METHODS = {"observed", "computed", "reasoned"}
_SUPPORT_FIELDS = ("membership", "order", "inverter", "mppt", "terminal", "connection_order", "target")


def _dump(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def _valid(doc: Mapping[str, Any]) -> dict[str, Any]:
    value = json.loads(_dump(doc))
    missing = [name for name in ("schema", "inventory_id", *_SECTIONS) if name not in value]
    if missing:
        raise ValueError(f"Missing facts sections: {', '.join(missing)}")
    return value


def _same(left, right):
    return _dump(left) == _dump(right)


def _hash(value):
    return hashlib.sha256(_dump(value).encode()).hexdigest()


def _fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, allow_nan=False).encode()).hexdigest()


def _normalize(value, field=""):
    if isinstance(value, dict):
        return {
            key: _normalize(item, "membership" if field == "membership" and key == "value" else key)
            for key, item in value.items()
        }
    if isinstance(value, list):
        items = [_normalize(item) for item in value]
        if field in {"refs", "membership", "roles", "seqnos", "entity_handles", "candidates", "scripts"}:
            return sorted(items)
        if field in {"objects", "relations", "evidence", "computations"}:
            return sorted(items, key=lambda item: item["id"])
        if field in {"survey", "claims", "gaps", "edges"}:
            return sorted(items, key=_fingerprint)
        return items
    return value


def normalized(doc: Any) -> dict[str, Any]:
    """Return the canonical form used by the submission contract."""
    return _normalize(_as_doc(doc))


def digest(doc: Any) -> str:
    """Return the contract-compatible digest for a draft, path or loaded facts object."""
    return _fingerprint(normalized(doc))


def _rows(doc, section):
    return {row["id"]: row for row in doc[section]}


def _gap_targets(objects, relations, paths, assigned):
    required = {}
    for row in relations:
        for field, kind in RELATION_TARGETS[row["kind"]].items():
            if field == "connection_order" and row.get(field) is None:
                continue
            judgment = row[field]
            if judgment["value"] is None:
                required[row["id"], field] = kind, paths[row["id"]] + "/" + field, judgment["refs"]
    for oid, obj in objects.items():
        if obj["kind"] == "module" and oid not in assigned:
            required[oid, "membership"] = "string", paths[oid], obj["refs"]
    return required


def gap_requirements(doc):
    """Compare gap keys to current judgments, without inferring attempts or validating evidence."""
    data = _as_doc(doc)
    paths = {row["id"]: f"/{section}/{i}" for section in ("objects", "relations")
             for i, row in enumerate(data[section])}
    assigned = {member for row in data["relations"] if row["kind"] == "series"
                for member in row["membership"]["value"] or []}
    required = _gap_targets(_rows(data, "objects"), data["relations"], paths, assigned)
    count = len(required)
    extra = []
    for i, gap in enumerate(data["gaps"]):
        key = gap["target"], gap["field"]
        if required.pop(key, None) is None:
            extra.append(dict(target=key[0], field=key[1], path=f"/gaps/{i}"))
    missing = [dict(target=target, field=field, path=path, refs=refs, candidate_kind=kind)
               for (target, field), (kind, path, refs) in required.items()]
    return dict(required_count=count, missing=missing, extra=extra)


def _refs(value: Any) -> Iterable[str]:
    if isinstance(value, dict):
        for key, item in value.items():
            yield from item if key == "refs" else _refs(item)
    elif isinstance(value, list):
        for item in value:
            yield from _refs(item)


def _text(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a nonempty string")
    return value


def _texts(value: Any, name: str, *, allow_empty: bool = False) -> list[str]:
    if value is None:
        values = []
    elif isinstance(value, str):
        values = [value]
    elif isinstance(value, Iterable) and not isinstance(value, (bytes, bytearray, Mapping)):
        values = list(value)
    else:
        raise TypeError(f"{name} must be a string or sequence of strings")
    if any(not isinstance(item, str) or not item.strip() for item in values):
        raise ValueError(f"{name} entries must be nonempty strings")
    if not allow_empty and not values:
        raise ValueError(f"{name} must not be empty")
    return values


def _bbox4(value: Any, name: str = "bbox") -> list[float]:
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes, bytearray)) or len(value) != 4:
        raise ValueError(f"{name} must contain four finite numbers")
    if any(isinstance(item, bool) or not isinstance(item, (int, float)) or not isfinite(item) for item in value):
        raise ValueError(f"{name} must contain four finite numbers")
    result = [_num(item) for item in value]
    if result[0] >= result[2] or result[1] >= result[3]:
        raise ValueError(f"{name} must satisfy xmin < xmax and ymin < ymax")
    return result


def _point(value: Any, name: str = "point") -> list[float]:
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes, bytearray)) or len(value) != 2:
        raise ValueError(f"{name} must contain two finite numbers")
    if any(isinstance(item, bool) or not isinstance(item, (int, float)) or not isfinite(item) for item in value):
        raise ValueError(f"{name} must contain two finite numbers")
    return [_num(item) for item in value]


def _polygon(value: Any, name: str = "polygon") -> list[list[float]]:
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes, bytearray)) or len(value) < 3:
        raise ValueError(f"{name} must contain at least three points")
    return [_point(item, f"{name}[{index}]") for index, item in enumerate(value)]


def _stable_id(prefix: str, value: Any) -> str:
    return f"{prefix}-{_hash(value)[:12]}"


def _inventory_meta(inventory: Any) -> dict[str, Any]:
    workspace_path: Path | None = None
    if isinstance(inventory, (str, os.PathLike)):
        workspace_path = Path(inventory)
        data = json.loads(workspace_path.read_text(encoding="utf-8"))
    elif isinstance(inventory, Mapping):
        data = deepcopy(dict(inventory))
    else:
        from .workspace import Workspace

        if not isinstance(inventory, Workspace):
            raise TypeError("inventory must be an inventory JSON path, manifest or workspace.Workspace")
        workspace_path = inventory.inventory_path
        data = json.loads(workspace_path.read_text(encoding="utf-8"))
    units = data.get("units")
    if not isinstance(units, list):
        raise ValueError("inventory needs a units array")
    unit_ids: list[str] = []
    raw_units: list[tuple[str, Path | None, Mapping[str, Any]]] = []
    has_files = isinstance(data.get("files"), Mapping)
    for item in units:
        if not isinstance(item, Mapping):
            raise ValueError("Each inventory unit must be an object")
        unit_id = _text(item.get("unit_id"), "unit_id")
        if unit_id in unit_ids:
            raise ValueError(f"Duplicate inventory unit_id: {unit_id}")
        source_ref = item.get("source_ref")
        if source_ref is None:
            source_ref = {key: value for key, value in item.items() if key != "unit_id"}
        if not isinstance(source_ref, Mapping):
            raise ValueError(f"Unit {unit_id} needs a source_ref object")
        path_value = item.get("path")
        if path_value is None and has_files:
            raw_units.append((unit_id, None, source_ref))
            unit_ids.append(unit_id)
            continue
        if not isinstance(path_value, str) or not Path(path_value).is_absolute():
            raise ValueError(f"Unit {unit_id} path must be an absolute path")
        unit_ids.append(unit_id)
        raw_units.append((unit_id, Path(path_value), source_ref))
    unique_paths = {path for _, path, _ in raw_units}
    sources: dict[str, Path] = {}
    for unit_id, path, source_ref in raw_units:
        if path is None:
            continue
        source_id = source_ref.get("source_id", "main" if len(unique_paths) == 1 else None)
        if not isinstance(source_id, str) or not source_id:
            raise ValueError(f"Unit {unit_id} source_ref needs source_id when multiple sources are present")
        previous = sources.setdefault(source_id, path)
        if previous != path:
            raise ValueError(f"Source {source_id} maps to multiple inventory paths")
    files_value = data.get("files")
    if isinstance(files_value, Mapping):
        files = [files_value[key] for key in sorted(files_value, key=lambda key: (key != "main", str(key)))]
    elif isinstance(files_value, Sequence) and not isinstance(files_value, (str, bytes, bytearray)):
        files = _texts(files_value, "files", allow_empty=True)
    else:
        files = [path.name for key, path in sorted(sources.items(), key=lambda item: (item[0] != "main", item[0]))]
    if any(not isinstance(name, str) or not name for name in files):
        raise ValueError("Inventory file names must be nonempty strings")
    inventory_id = data.get("inventory_id")
    if inventory_id is None:
        if not sources:
            raise ValueError("An empty inventory requires an explicit inventory_id")
        hashes = {
            key: hashlib.sha256(path.read_bytes()).hexdigest()
            for key, path in sorted(sources.items(), key=lambda item: (item[0] != "main", item[0]))
        }
        if len(hashes) == 1 and not any("layout" in source_ref for _, _, source_ref in raw_units):
            inventory_id = next(iter(hashes.values()))
        else:
            inventory_id = _hash({"hashes": hashes, "filenames": dict(zip(sources, files))})
    inventory_id = _text(inventory_id, "inventory_id")
    if len(sources) == 1 and not any("layout" in source_ref for _, _, source_ref in raw_units):
        source_id, path = next(iter(sources.items()))
        if path.is_file():
            observed = hashlib.sha256(path.read_bytes()).hexdigest()
            if observed != inventory_id:
                raise ValueError(f"Inventory {inventory_id} does not match source {source_id}: {observed}")
    return {"id": inventory_id, "units": tuple(unit_ids), "files": files}


def _esc(value):
    return value.replace("~", "~0").replace("/", "~1")


def _unesc(value):
    return value.replace("~1", "/").replace("~0", "~")


def _num(value):
    number = float(value)
    return 0.0 if number == 0 else number


def _locator(row):
    return (
        row["unit_id"],
        tuple(_num(x) for x in row["bbox"]),
        tuple(sorted(row.get("seqnos") or [])),
        tuple(sorted(row.get("entity_handles") or [])),
    )


def _object_key(evidence, row: Mapping[str, Any]):
    if any(ref not in evidence for ref in row.get("refs") or []):
        return None
    locations = tuple(sorted(_locator(evidence[ref]) for ref in row.get("refs") or []))
    if row.get("polygon") is None:
        return (row["kind"], (), locations) if locations else None
    points = tuple((_num(x), _num(y)) for x, y in row["polygon"])
    polygon = min(p[i:] + p[:i] for p in (points, tuple(reversed(points))) for i in range(len(points)))
    return row["kind"], polygon, locations


def _align_objects(old: Mapping[str, Any], new: Mapping[str, Any]) -> dict[str, Any]:
    before, after = _rows(old, "objects"), _rows(new, "objects")
    old_e, new_e = _rows(old, "evidence"), _rows(new, "evidence")
    before_keys = {key: _object_key(old_e, row) for key, row in before.items()}
    after_keys = {key: _object_key(new_e, row) for key, row in after.items()}
    shared = set(before) & set(after)
    old_counts = Counter(key for key in before_keys.values() if key is not None)
    new_counts = Counter(key for key in after_keys.values() if key is not None)
    old_by = {key: row_id for row_id, key in before_keys.items() if key is not None}
    new_by = {key: row_id for row_id, key in after_keys.items() if key is not None}
    mapping, renamed = {key: key for key in shared}, []
    for key in sorted(set(old_by) & set(new_by), key=_dump):
        left, right = old_by[key], new_by[key]
        if left not in shared and right not in shared and old_counts[key] == new_counts[key] == 1:
            renamed.append({"kind": before[left]["kind"], "from": left, "to": right, "basis": "unique_geometry"})
            mapping[right] = left
    left_over = set(before) - shared - {item["from"] for item in renamed}
    right_over = set(after) - shared - {item["to"] for item in renamed}
    incomparable, added, removed = [], [], []
    for kind in sorted({before[key]["kind"] for key in left_over} | {after[key]["kind"] for key in right_over}):
        left = sorted(key for key in left_over if before[key]["kind"] == kind)
        right = sorted(key for key in right_over if after[key]["kind"] == kind)
        if left and right:
            incomparable.append({"kind": kind, "before": left, "after": right, "reason": "no unique geometry match"})
        elif left:
            removed.extend(left)
        else:
            added.extend(right)
    pairs = sorted([(key, key) for key in shared] + [(item["from"], item["to"]) for item in renamed])
    return {
        "pairs": pairs,
        "mapping": mapping,
        "renamed": renamed,
        "added": added,
        "removed": removed,
        "incomparable": incomparable,
    }


def _object_view(row: Mapping[str, Any]) -> dict[str, Any]:
    result = {key: deepcopy(value) for key, value in row.items() if key not in {"id", "polygon"}}
    if row.get("polygon") is not None:
        result["polygon"] = tuple((_num(x), _num(y)) for x, y in row["polygon"])
    return result


def _evidence_view(row: Mapping[str, Any]) -> dict[str, Any]:
    result = {key: deepcopy(value) for key, value in row.items() if key != "id"}
    result["bbox"] = tuple(_num(x) for x in row["bbox"])
    for name in ("seqnos", "entity_handles"):
        if row.get(name) is not None:
            result[name] = tuple(sorted(row[name]))
    return result


def _map_value(value, objects):
    return (
        objects.get(value, value)
        if isinstance(value, str)
        else [objects.get(item, item) for item in value]
        if isinstance(value, list)
        else value
    )


def _relation_view(row: Mapping[str, Any], objects: Mapping[str, str]) -> dict[str, Any]:
    result: dict[str, Any] = {"kind": row["kind"], "subject": objects.get(row["subject"], row["subject"])}
    for key, value in row.items():
        if key in {"id", "kind", "subject"}:
            continue
        if key == "edges":
            result[key] = tuple(
                sorted(
                    (
                        objects.get(edge["from"], edge["from"]),
                        objects.get(edge["to"], edge["to"]),
                        tuple(sorted(edge["refs"])),
                    )
                    for edge in value
                )
            )
        elif isinstance(value, dict):
            item = deepcopy(value)
            if "value" in value:
                item["value"] = _map_value(value["value"], objects)
                if row["kind"] == "series" and key == "membership" and item["value"] is not None:
                    item["value"] = tuple(sorted(item["value"]))
            result[key] = item
        else:
            result[key] = deepcopy(value)
    return result


def _changed(left, right):
    return [key for key in sorted(set(left) | set(right)) if not _same(left.get(key), right.get(key))]


def _path(value):
    parts = value.split("/")
    return (
        (parts[1], _unesc(parts[2]), _unesc(parts[3]))
        if len(parts) == 4 and not parts[0] and parts[1] in {"relations", "objects", "evidence"}
        else None
    )


def _relation_objects(row: Mapping[str, Any], objects: Mapping[str, str]) -> set[str]:
    found = {objects.get(row["subject"], row["subject"])}
    for field in _FIELDS:
        item = row.get(field)
        if isinstance(item, dict):
            value = _map_value(item.get("value"), objects)
            found.update([value] if isinstance(value, str) else value if isinstance(value, list) else [])
    for edge in row.get("edges") or []:
        found.update((objects.get(edge["from"], edge["from"]), objects.get(edge["to"], edge["to"])))
    return {value for value in found if isinstance(value, str)}


def _mapped_ids(value, objects: Mapping[str, str]) -> list[str]:
    if isinstance(value, dict):
        value = value.get("value")
    if isinstance(value, str):
        return [objects.get(value, value)]
    if isinstance(value, list):
        return [objects.get(item, item) for item in value if isinstance(item, str)]
    return []


def _fact_field_state(row: Mapping[str, Any], field: str, objects: Mapping[str, str]):
    if field not in row:
        return None
    value = deepcopy(row[field])
    if isinstance(value, dict) and "value" in value:
        value["value"] = _map_value(value["value"], objects)
        if field == "membership" and isinstance(value["value"], list):
            value["value"] = sorted(value["value"])
        if isinstance(value.get("refs"), list):
            value["refs"] = sorted(set(value["refs"]))
    elif field == "edges" and isinstance(value, list):
        value = sorted(
            (
                {
                    "from": objects.get(edge.get("from"), edge.get("from")),
                    "to": objects.get(edge.get("to"), edge.get("to")),
                    "refs": sorted(set(edge.get("refs") or [])),
                }
                for edge in value
            ),
            key=_dump,
        )
    return value


def _fact_state(index, path: str, objects: Mapping[str, str]):
    parsed = _path(path)
    if parsed is None:
        return None
    section, key, field = parsed
    rows: dict[str, dict[str, Any]] = {}
    for name in ("relations", "objects", "evidence"):
        source = index.get(name, ())
        if isinstance(source, Mapping):
            rows[name] = {
                str(identifier): row for identifier, row in source.items()
                if isinstance(identifier, str) and isinstance(row, Mapping)
            }
        else:
            rows[name] = {
                str(row["id"]): row for row in source
                if isinstance(row, Mapping) and isinstance(row.get("id"), str)
            }
    if section == "relations":
        row = rows["relations"].get(key)
        if row is None:
            return None
        try:
            subject = objects.get(row["subject"], row["subject"])
        except KeyError:
            return None
        canonical = {
            "kind": row["kind"],
            "subject": subject,
            "field_present": field in row,
            "field": _fact_field_state(row, field, objects),
        }
        object_ids = {subject}
        field_value = row.get(field)
        if isinstance(field_value, dict) and "value" in field_value:
            object_ids.update(_mapped_ids(field_value, objects))
        elif isinstance(field_value, list):
            for edge in field_value:
                if isinstance(edge, Mapping):
                    for endpoint in (edge.get("from"), edge.get("to")):
                        if isinstance(endpoint, str):
                            object_ids.add(objects.get(endpoint, endpoint))
        controlled = []
        if row["kind"] == "series" and field == "order":
            canonical["membership"] = _fact_field_state(row, "membership", objects)
            controlled.append(row.get("membership"))
            object_ids.update(_mapped_ids(row.get("membership"), objects))
        elif row["kind"] == "series" and field == "membership":
            object_ids.update(_mapped_ids(row.get("membership"), objects))
        elif row["kind"] == "string_connections" and field == "connection_order":
            for name in ("inverter", "mppt", "terminal"):
                canonical[name] = _fact_field_state(row, name, objects)
                controlled.append(row.get(name))
                object_ids.update(_mapped_ids(row.get(name), objects))
        evidence_ids = set(_refs(field_value)) | set(_refs(controlled))
    elif section == "objects":
        row = rows["objects"].get(objects.get(key, key))
        if row is None:
            return None
        canonical = _object_view(row)
        object_ids = {objects.get(key, key)}
        evidence_ids = set(row.get("refs") or [])
    else:
        row = rows["evidence"].get(key)
        if row is None:
            return None
        canonical = _evidence_view(row)
        object_ids, evidence_ids = set(), set()
    object_rows = rows["objects"]
    dependencies = []
    for identifier in sorted(object_ids):
        dependency = object_rows.get(identifier)
        if dependency is not None:
            dependencies.append((identifier, _object_view(dependency)))
            evidence_ids.update(dependency.get("refs") or [])
    evidence_rows = rows["evidence"]
    evidence = [
        (identifier, _evidence_view(evidence_rows[identifier]))
        for identifier in sorted(evidence_ids)
        if identifier in evidence_rows
    ]
    return canonical, field in row, _fact_field_state(row, field, objects), dependencies, evidence


def _proof_diff(old: Mapping[str, Any], new: Mapping[str, Any], objects: Mapping[str, str]):
    before, after = {row["id"]: row for row in old["computations"]}, {row["id"]: row for row in new["computations"]}
    invalidated = []
    scripts_changed = not _same(old.get("scripts") or [], new.get("scripts") or [])
    previous = {k: _rows(old, k) for k in ("relations", "objects", "evidence")}
    current = {k: _rows(new, k) for k in previous}
    current["objects"] = {objects.get(k, k): v for k, v in current["objects"].items()}
    for key, row in sorted(before.items()):
        if scripts_changed and (row.get("source") or "program") == "program":
            invalidated.append(
                {
                    "id": key,
                    "fact_paths": list(row["fact_paths"]),
                    "reason": "scripts_changed",
                    "removed": key not in after,
                }
            )
            continue
        changed = [
            path
            for path in row["fact_paths"]
            if not _same(_fact_state(previous, path, {}), _fact_state(current, path, objects))
        ]
        if changed:
            invalidated.append(
                {"id": key, "fact_paths": changed, "reason": "fact_dependency_changed", "removed": key not in after}
            )
        elif key in after and not _same(row, after[key]):
            invalidated.append(
                {
                    "id": key,
                    "fact_paths": list(row["fact_paths"]),
                    "reason": "proof_definition_changed",
                    "removed": False,
                }
            )
    return {
        "added": sorted(set(after) - set(before)),
        "removed": sorted(set(before) - set(after)),
        "changed": sorted(key for key in set(before) & set(after) if not _same(before[key], after[key])),
        "invalidated": invalidated,
    }


def _support_value(row: Mapping[str, Any], field: str, objects: Mapping[str, str]):
    raw = row.get(field)
    if not isinstance(raw, Mapping) or raw.get("status") != "confirmed" or raw.get("value") is None:
        return None
    value = deepcopy(raw["value"])
    if field in {"membership", "order"}:
        if not isinstance(value, list):
            return None
        value = [objects.get(item, item) for item in value]
        if field == "membership":
            value.sort()
    elif isinstance(value, str):
        value = objects.get(value, value)
    return value


def _support_tokens(doc: Mapping[str, Any], objects: Mapping[str, str]):
    tokens = {}
    for row in doc["relations"]:
        subject = objects.get(row["subject"], row["subject"])
        for field in _SUPPORT_FIELDS:
            value = _support_value(row, field, objects)
            if value is None:
                continue
            token = {"relation": row["id"], "subject": subject, "field": field, "value": value}
            tokens[(row["id"], subject, field, _dump(value))] = token
    return tokens


def _support_diff(old: Mapping[str, Any], new: Mapping[str, Any], objects: Mapping[str, str]):
    before = _support_tokens(old, {})
    after = _support_tokens(new, objects)
    added = [after[key] for key in sorted(after.keys() - before.keys())]
    lost = [before[key] for key in sorted(before.keys() - after.keys())]
    after_rows = _rows(new, "relations")
    deleted, unresolved = [], []
    for token in lost:
        row = after_rows.get(token["relation"])
        if row is None:
            deleted.append(token)
            continue
        raw = row.get(token["field"])
        if isinstance(raw, Mapping) and raw.get("status") == "unresolved":
            unresolved.append(token)
    return {
        "before": len(before),
        "after": len(after),
        "added": added,
        "lost": lost,
        "deleted": deleted,
        "unresolved": unresolved,
    }


def _section_changes(
    old: Mapping[str, Any],
    new: Mapping[str, Any],
    section: str,
    key,
    display,
    objects: Mapping[str, str] | None = None,
):
    before = {key(row): row for row in old.get(section, []) if isinstance(row, Mapping)}
    after = {
        key(row, objects or {}): row for row in new.get(section, []) if isinstance(row, Mapping)
    } if section == "gaps" else {
        key(row): row for row in new.get(section, []) if isinstance(row, Mapping)
    }
    return {
        "added": sorted(display(value) for value in set(after) - set(before)),
        "removed": sorted(display(value) for value in set(before) - set(after)),
        "changed": [
            {"id": display(value), "fields": _changed(before[value], after[value])}
            for value in sorted(set(before) & set(after))
            if not _same(before[value], after[value])
        ],
    }


def _competition_groups(doc: Mapping[str, Any], objects: Mapping[str, str]):
    groups: dict[tuple[Any, ...], set[str]] = defaultdict(set)
    for row in doc["relations"]:
        subject = objects.get(row["subject"], row["subject"])
        if row["kind"] == "series":
            for member in row.get("membership", {}).get("value") or []:
                groups[("membership", objects.get(member, member))].add(subject)
        elif row["kind"] == "string_connections":
            terminal = row.get("terminal", {}).get("value")
            if isinstance(terminal, str):
                groups[("terminal", objects.get(terminal, terminal))].add(subject)
            inverter = row.get("inverter", {}).get("value")
            position = row.get("connection_order", {}).get("value") if row.get("connection_order") else None
            if isinstance(inverter, str) and position is not None:
                groups[("connection_order", objects.get(inverter, inverter), position)].add(subject)
    return {key: sorted(subjects) for key, subjects in groups.items() if len(subjects) > 1}


def _competition_entry(key: tuple[Any, ...], subjects: Sequence[str]):
    if key[0] == "connection_order":
        return {
            "kind": "connection_order",
            "inverter": key[1],
            "position": key[2],
            "subjects": list(subjects),
        }
    return {"kind": key[0], "target": key[1], "subjects": list(subjects)}


def _competition_diff(old: Mapping[str, Any], new: Mapping[str, Any], objects: Mapping[str, str]):
    before = _competition_groups(old, {})
    after = _competition_groups(new, objects)
    added = [_competition_entry(key, after[key]) for key in sorted(after.keys() - before.keys(), key=_dump)]
    removed = [_competition_entry(key, before[key]) for key in sorted(before.keys() - after.keys(), key=_dump)]
    changed = []
    for key in sorted(before.keys() & after.keys(), key=_dump):
        if before[key] == after[key]:
            continue
        item = _competition_entry(key, before[key])
        item["before"] = item.pop("subjects")
        item["after"] = after[key]
        changed.append(item)
    return {"added": added, "removed": removed, "changed": changed}


def _deleted_rows(changes: Mapping[str, Any], alignment: Mapping[str, Any]) -> list[dict[str, str]]:
    deleted = [{"section": "objects", "id": value} for value in alignment["removed"]]
    for section in ("evidence", "relations", "computations"):
        deleted.extend({"section": section, "id": value} for value in changes[section]["removed"])
    for section in ("survey", "claims", "gaps"):
        deleted.extend({"section": section, "id": value} for value in changes[section]["removed"])
    return sorted(deleted, key=lambda item: (item["section"], item["id"]))


def _added_rows(changes: Mapping[str, Any], alignment: Mapping[str, Any]) -> list[dict[str, str]]:
    added = [{"section": "objects", "id": value} for value in alignment["added"]]
    for section in ("evidence", "relations", "computations"):
        added.extend({"section": section, "id": value} for value in changes[section]["added"])
    for section in ("survey", "claims", "gaps"):
        added.extend({"section": section, "id": value} for value in changes[section]["added"])
    return sorted(added, key=lambda item: (item["section"], item["id"]))


def _task(identifier: str, row: Mapping[str, Any] | None, reason: str,
          paths: Sequence[str], removed: bool) -> dict[str, Any]:
    source = (row or {}).get("source") or "program"
    return {
        "id": identifier,
        "source": source,
        "action": "reexport_engine_proof" if source == "engine" else "rerun_program",
        "reason": reason,
        "fact_paths": list(paths),
        "removed": removed,
    }


def _affected_tasks(old: Mapping[str, Any], new: Mapping[str, Any], proof: Mapping[str, Any]):
    old_rows = {row["id"]: row for row in old["computations"]}
    new_rows = {row["id"]: row for row in new["computations"]}
    tasks = {}
    for item in proof["invalidated"]:
        row = old_rows.get(item["id"]) or new_rows.get(item["id"])
        paths = item.get("fact_paths") or (row or {}).get("fact_paths") or []
        tasks[item["id"]] = _task(
            item["id"], row, item["reason"], paths, bool(item.get("removed"))
        )
    for identifier in proof["added"]:
        row = new_rows[identifier]
        tasks.setdefault(
            identifier,
            _task(identifier, row, "computation_added", row.get("fact_paths") or [], False),
        )
    return [tasks[key] for key in sorted(tasks)]


def _required_steps(tasks: Sequence[Mapping[str, Any]], after: Mapping[str, Any],
                    changed_paths: Sequence[str]):
    steps = [
        {
            "task": task["id"],
            "step": task["action"],
            "reason": task["reason"],
            "fact_paths": list(task["fact_paths"]),
        }
        for task in tasks
    ]
    covered = {path for task in tasks for path in task["fact_paths"]}
    rows = _rows(after, "relations")
    for path in changed_paths:
        parsed = _path(path)
        if parsed is None or parsed[0] != "relations" or path in covered:
            continue
        _, identifier, field = parsed
        row = rows.get(identifier)
        raw = row.get(field) if row else None
        if isinstance(raw, Mapping) and raw.get("method") == "computed" and raw.get("value") is not None:
            steps.append(
                {
                    "task": path,
                    "step": "provide_computation",
                    "reason": "computed_field_changed_without_current_receipt",
                    "fact_paths": [path],
                }
            )
    return steps


def _record_path(section: str, identifier: str, field: str | None = None):
    path = f"/{_esc(section)}/{_esc(str(identifier))}"
    return path if field is None else f"{path}/{_esc(str(field))}"


def _changed_paths(changes: Mapping[str, Any]) -> list[str]:
    found: set[str] = set()
    for section in ("objects", "evidence", "relations", "computations"):
        found.update(_record_path(section, value) for value in changes[section]["added"])
        found.update(_record_path(section, value) for value in changes[section]["removed"])
        for item in changes[section]["changed"]:
            found.update(_record_path(section, item["id"], field) for field in item["fields"])
            if item.get("after_id"):
                found.update(
                    _record_path(section, item["after_id"], field) for field in item["fields"]
                )
    for item in changes["objects"]["renamed"]:
        found.update((_record_path("objects", item["from"]), _record_path("objects", item["to"])))
    for item in changes["proof"]["invalidated"]:
        found.update(item["fact_paths"])
    for item in changes["ownership"]["moved"]:
        found.add(_record_path("objects", item["object"], "membership"))
    for section in ("survey", "claims", "gaps"):
        for value in changes[section]["added"]:
            found.add(f"/{section}/{value}")
        for value in changes[section]["removed"]:
            found.add(f"/{section}/{value}")
        for item in changes[section].get("changed", []):
            found.update(f"/{section}/{item['id']}/{field}" for field in item["fields"])
    if changes["scripts"]["added"] or changes["scripts"]["removed"]:
        found.add("/scripts")
    return sorted(found)


def _full_affected(old: Mapping[str, Any], new: Mapping[str, Any]):
    old_o, new_o = _rows(old, "objects"), _rows(new, "objects")
    old_r, new_r = _rows(old, "relations"), _rows(new, "relations")
    old_e, new_e = _rows(old, "evidence"), _rows(new, "evidence")
    objects = set(old_o) | set(new_o)
    strings = {
        key for key, row in {**old_o, **new_o}.items() if row.get("kind") == "string"
    }
    relations = set(old_r) | set(new_r)
    series = {
        row["subject"] for row in (*old_r.values(), *new_r.values()) if row.get("kind") == "series"
    }
    evidence = set(old_e) | set(new_e)
    units = {
        row["unit_id"] for row in (*old_e.values(), *new_e.values()) if row.get("unit_id")
    } | {
        row["unit_id"] for row in (*old.get("survey", []), *new.get("survey", [])) if row.get("unit_id")
    }
    computations = {
        row["id"] for row in (*old.get("computations", []), *new.get("computations", []))
    }
    return {
        "objects": sorted(objects),
        "strings": sorted(strings),
        "series": sorted(series),
        "relations": sorted(relations),
        "evidence": sorted(evidence),
        "units": sorted(units),
        "neighbors": [],
        "computations": sorted(computations),
    }


def _reference_map(doc: Mapping[str, Any], objects: Mapping[str, str]) -> dict[str, set[str]]:
    result: dict[str, set[str]] = defaultdict(set)
    for row in doc["survey"]:
        result[f"/survey/{_esc(row['unit_id'])}"].update(row["refs"])
    for row in doc["objects"]:
        result[f"/objects/{_esc(objects.get(row['id'], row['id']))}"].update(row["refs"])
    for row in doc["relations"]:
        for name, value in row.items():
            if name not in {"id", "kind", "subject"} and (refs := set(_refs(value))):
                result[f"/relations/{_esc(row['id'])}/{name}"].update(refs)
    for row in doc["gaps"]:
        target = objects.get(row["target"], row["target"])
        result[f"/gaps/{_esc(target)}/{_esc(row['field'])}"].update(row["refs"])
    for index, row in enumerate(doc["claims"]):
        result[f"/claims/{index}/{_esc(row['field'])}"].update(row["refs"])
    return result


def _series(doc, objects):
    return {
        row["id"]: (
            objects.get(row["subject"], row["subject"]),
            {objects.get(member, member) for member in row["membership"].get("value") or []},
        )
        for row in doc["relations"]
        if row["kind"] == "series"
    }


def _occupancy(doc: Mapping[str, Any]) -> tuple[dict[str, list[str]], dict[tuple[str, int], list[str]]]:
    terminals: dict[str, list[str]] = defaultdict(list)
    orders: dict[tuple[str, int], list[str]] = defaultdict(list)
    for row in doc["relations"]:
        if row["kind"] != "string_connections":
            continue
        terminal = row["terminal"].get("value")
        if terminal is not None:
            terminals[terminal].append(row["subject"])
        position = row.get("connection_order") or {}
        inverter = row["inverter"].get("value")
        if inverter is not None and position.get("value") is not None:
            orders[inverter, position["value"]].append(row["subject"])
    return (
        {key: sorted(values) for key, values in terminals.items()},
        {key: sorted(values) for key, values in orders.items()},
    )


def _impact(old: Mapping[str, Any], new: Mapping[str, Any], changes: Mapping[str, Any]) -> dict[str, Any]:
    old_terminals, old_orders = _occupancy(old)
    new_terminals, new_orders = _occupancy(new)
    terminal_changes = [
        {"target": key, "before": old_terminals.get(key, []), "after": new_terminals.get(key, []),
         "conflict": len(new_terminals.get(key, [])) > 1}
        for key in sorted(old_terminals.keys() | new_terminals.keys())
        if old_terminals.get(key, []) != new_terminals.get(key, [])
    ]
    order_changes = [
        {"inverter": key[0], "position": key[1], "before": old_orders.get(key, []),
         "after": new_orders.get(key, []), "conflict": len(new_orders.get(key, [])) > 1}
        for key in sorted(old_orders.keys() | new_orders.keys())
        if old_orders.get(key, []) != new_orders.get(key, [])
    ]
    old_members = {
        row["subject"]: len(row["membership"].get("value") or [])
        for row in old["relations"] if row["kind"] == "series"
    }
    new_members = {
        row["subject"]: len(row["membership"].get("value") or [])
        for row in new["relations"] if row["kind"] == "series"
    }
    series_counts = [
        {"series": subject, "before": old_members.get(subject), "after": new_members.get(subject)}
        for subject in sorted(set(changes["affected"]["series"]))
        if old_members.get(subject) != new_members.get(subject)
    ]
    conflicts = [
        {"kind": "terminal", "target": key, "subjects": values}
        for key, values in sorted(new_terminals.items()) if len(values) > 1
    ] + [
        {"kind": "connection_order", "inverter": key[0], "position": key[1], "subjects": values}
        for key, values in sorted(new_orders.items()) if len(values) > 1
    ]
    return {
        "invalidated": deepcopy(changes["proof"]["invalidated"]),
        "neighbors": list(changes["affected"]["neighbors"]),
        "occupancy": {"terminals": terminal_changes, "connection_orders": order_changes, "conflicts": conflicts},
        "counts": {
            "series_members": series_counts,
            "objects": {"before": len(old["objects"]), "after": len(new["objects"])},
            "relations": {"before": len(old["relations"]), "after": len(new["relations"])},
        },
    }


def diff(before: Any, after: Any) -> dict[str, Any]:
    old, new = _as_doc(before), _as_doc(after)
    alignment = _align_objects(old, new)
    omap = alignment["mapping"]
    old_o, new_o, old_e, new_e, old_r, new_r = (
        _rows(old, "objects"),
        _rows(new, "objects"),
        _rows(old, "evidence"),
        _rows(new, "evidence"),
        _rows(old, "relations"),
        _rows(new, "relations"),
    )
    object_changed = [
        {"id": left, "fields": fields, **({"after_id": right} if left != right else {})}
        for left, right in alignment["pairs"]
        if (fields := _changed(_object_view(old_o[left]), _object_view(new_o[right])))
    ]
    evidence_changed = [
        {"id": key, "fields": fields}
        for key in sorted(set(old_e) & set(new_e))
        if (fields := _changed(_evidence_view(old_e[key]), _evidence_view(new_e[key])))
    ]
    old_refs, new_refs = _reference_map(old, {}), _reference_map(new, omap)
    reference_changes: list[dict[str, Any]] = [
        {
            "path": path,
            "removed": sorted(old_refs.get(path, set()) - new_refs.get(path, set())),
            "added": sorted(new_refs.get(path, set()) - old_refs.get(path, set())),
        }
        for path in sorted(set(old_refs) | set(new_refs))
        if old_refs.get(path, set()) != new_refs.get(path, set())
    ]
    relation_changed, order_changed, edge_changed, access_changed, degraded, resolved = [], [], [], [], [], []
    for key in sorted(set(old_r) & set(new_r)):
        old_row, new_row = old_r[key], new_r[key]
        before_view, after_view = _relation_view(old_row, {}), _relation_view(new_row, omap)
        fields = _changed(before_view, after_view)
        if fields:
            relation_changed.append(
                {"id": key, "kind": old_row["kind"], "subject": old_row["subject"], "fields": fields}
            )
        if old_row["kind"] == new_row["kind"] == "series":
            if "order" in fields:
                order_changed.append(
                    {
                        "relation": key,
                        "subject": old_row["subject"],
                        "before": before_view["order"].get("value"),
                        "after": after_view["order"].get("value"),
                        "refs_removed": sorted(set(old_row["order"]["refs"]) - set(new_row["order"]["refs"])),
                        "refs_added": sorted(set(new_row["order"]["refs"]) - set(old_row["order"]["refs"])),
                    }
                )
            if "edges" in fields:
                edge_changed.append(
                    {
                        "relation": key,
                        "subject": old_row["subject"],
                        "before": [[edge["from"], edge["to"]] for edge in old_row["edges"]],
                        "after": [[edge["from"], edge["to"]] for edge in new_row["edges"]],
                        "added": [[x[0], x[1]] for x in sorted(set(after_view["edges"]) - set(before_view["edges"]))],
                        "removed": [[x[0], x[1]] for x in sorted(set(before_view["edges"]) - set(after_view["edges"]))],
                    }
                )
        elif before_view["kind"] == after_view["kind"] == "string_connections":
            named = [name for name in ("inverter", "mppt", "terminal", "connection_order") if name in fields]
            if named:
                access_changed.append({"relation": key, "subject": old_row["subject"], "fields": named})
        for name in _FIELDS:
            left, right = old_row.get(name), new_row.get(name)
            if isinstance(left, dict) and isinstance(right, dict):
                if (left.get("status"), right.get("status")) == ("confirmed", "unresolved"):
                    degraded.append(
                        {
                            "relation": key,
                            "subject": old_row["subject"],
                            "field": name,
                            "from": "confirmed",
                            "to": "unresolved",
                        }
                    )
                elif (left.get("status"), right.get("status")) == ("unresolved", "confirmed"):
                    resolved.append(
                        {
                            "relation": key,
                            "subject": old_row["subject"],
                            "field": name,
                            "from": "unresolved",
                            "to": "confirmed",
                        }
                    )
    old_series, new_series = _series(old, {}), _series(new, omap)
    owner_added: list[dict[str, Any]] = []
    owner_removed: list[dict[str, Any]] = []
    for key in sorted(set(old_series) | set(new_series)):
        old_subject, old_members = old_series.get(key, (None, set()))
        new_subject, new_members = new_series.get(key, (None, set()))
        subject = old_subject or new_subject
        owner_added.extend(
            {"relation": key, "series": subject, "object": value} for value in sorted(new_members - old_members)
        )
        owner_removed.extend(
            {"relation": key, "series": subject, "object": value} for value in sorted(old_members - new_members)
        )
    old_owners, new_owners = defaultdict(set), defaultdict(set)
    for subject, members in old_series.values():
        for member in members:
            old_owners[member].add(subject)
    for subject, members in new_series.values():
        for member in members:
            new_owners[member].add(subject)
    old_modules = {key for key, row in old_o.items() if row["kind"] == "module"}
    new_modules = {omap.get(key, key) for key, row in new_o.items() if row["kind"] == "module"}
    moved = [
        {"object": key, "from": sorted(old_owners[key]), "to": sorted(new_owners[key])}
        for key in sorted(old_modules & new_modules)
        if old_owners[key] != new_owners[key]
    ]
    proofs = _proof_diff(old, new, omap)
    survey = _section_changes(
        old, new, "survey", lambda row: (str(row.get("unit_id") or ""),), lambda key: key[0]
    )
    claims = _section_changes(
        old,
        new,
        "claims",
        lambda row: (str(row.get("inverter_id") or "station"), str(row.get("field") or "")),
        lambda key: f"{key[0]}:{key[1]}",
    )
    gaps = _section_changes(
        old,
        new,
        "gaps",
        lambda row, mapping=None: (
            (mapping or {}).get(str(row.get("target") or ""), str(row.get("target") or "")),
            str(row.get("field") or ""),
        ),
        lambda key: f"{key[0]}/{key[1]}",
        omap,
    )
    scripts = {
        "added": sorted(set(new.get("scripts") or []) - set(old.get("scripts") or [])),
        "removed": sorted(set(old.get("scripts") or []) - set(new.get("scripts") or [])),
    }
    subject_rebinding = [
        {
            "relation": key,
            "kind": old_r[key]["kind"],
            "from": old_r[key]["subject"],
            "to": new_r[key]["subject"],
        }
        for key in sorted(set(old_r) & set(new_r))
        if old_r[key]["subject"] != omap.get(new_r[key]["subject"], new_r[key]["subject"])
    ]
    support = _support_diff(old, new, omap)
    competition = _competition_diff(old, new, omap)
    changes = {
        "before_digest": _hash(old),
        "after_digest": _hash(new),
        "objects": {
            "added": alignment["added"],
            "removed": alignment["removed"],
            "renamed": alignment["renamed"],
            "changed": object_changed,
            "incomparable": alignment["incomparable"],
        },
        "evidence": {
            "added": sorted(set(new_e) - set(old_e)),
            "removed": sorted(set(old_e) - set(new_e)),
            "changed": evidence_changed,
            "references": reference_changes,
            "lost": sorted({ref for item in reference_changes for ref in item["removed"]}),
        },
        "relations": {
            "added": sorted(set(new_r) - set(old_r)),
            "removed": sorted(set(old_r) - set(new_r)),
            "changed": relation_changed,
        },
        "ownership": {"moved": moved, "added": owner_added, "removed": owner_removed},
        "order": {"changed": order_changed},
        "edges": {"changed": edge_changed},
        "access": {"changed": access_changed},
        "unresolved": {"degraded": degraded, "resolved": resolved},
        "proof": proofs,
        "computations": {key: proofs[key] for key in ("added", "removed", "changed")},
        "incomparable": alignment["incomparable"],
        "survey": survey,
        "claims": claims,
        "gaps": gaps,
        "scripts": scripts,
        "support": support,
        "subject_rebinding": subject_rebinding,
        "competition": competition,
    }
    changes["added"] = _added_rows(changes, alignment)
    changes["deleted"] = _deleted_rows(changes, alignment)
    direct = {
        "objects": alignment["added"] + alignment["removed"] + [item["id"] for item in object_changed],
        "relations": sorted(set(new_r) - set(old_r))
        + sorted(set(old_r) - set(new_r))
        + [item["id"] for item in relation_changed]
        + [item["relation"] for item in order_changed + edge_changed + access_changed + owner_added + owner_removed],
        "evidence": sorted(set(new_e) - set(old_e))
        + sorted(set(old_e) - set(new_e))
        + [item["id"] for item in evidence_changed]
        + [ref for item in reference_changes for ref in item["removed"] + item["added"]],
        "computations": [item["id"] for item in proofs["invalidated"]],
    }
    direct["computations"].extend(
        identifier for identifier in proofs["added"] + proofs["removed"] + proofs["changed"]
        if identifier not in direct["computations"]
    )
    old_gaps = {(str(row["target"]), str(row["field"])): row for row in old["gaps"]}
    new_gaps = {
        (omap.get(str(row["target"]), str(row["target"])), str(row["field"])): row
        for row in new["gaps"]
    }
    changed_gap_targets = {
        key[0] for key in set(old_gaps) | set(new_gaps)
        if key not in old_gaps or key not in new_gaps or not _same(old_gaps[key], new_gaps[key])
    }
    for target in changed_gap_targets:
        if target in old_o or target in new_o:
            direct["objects"].append(target)
        direct["relations"].extend(
            key for key in set(old_r) | set(new_r)
            if target in {key, old_r.get(key, {}).get("subject"), new_r.get(key, {}).get("subject")}
        )
    computation_rows = {row["id"]: row for row in (*old["computations"], *new["computations"])}
    for identifier in set(direct["computations"]):
        for path in computation_rows.get(identifier, {}).get("fact_paths") or []:
            parsed = _path(path)
            if parsed is None:
                continue
            section, key, _ = parsed
            if section == "relations" and key in set(old_r) | set(new_r):
                direct["relations"].append(key)
            elif section == "objects" and key in set(old_o) | set(new_o):
                direct["objects"].append(key)
            elif section == "evidence" and key in set(old_e) | set(new_e):
                direct["evidence"].append(key)
    direct["objects"].extend(value for item in alignment["renamed"] for value in (item["from"], item["to"]))
    station_reason = None
    if alignment["incomparable"]:
        station_reason = "incomparable_object_identity"
    elif any(survey[key] for key in ("added", "removed", "changed")):
        station_reason = "survey_changed"
    elif any(claims[key] for key in ("added", "removed", "changed")):
        station_reason = "station_access_claim_changed"
    changes["scope"] = {"mode": "station" if station_reason else "affected", "reason": station_reason}
    changes["affected"] = _full_affected(old, new) if station_reason else _affected(old, new, omap, direct)
    changes["affected_tasks"] = _affected_tasks(old, new, proofs)
    changes["paths"] = {
        "changed": _changed_paths(changes),
        "invalidated": sorted({
            path for item in proofs["invalidated"] for path in item["fact_paths"]
        }),
    }
    changes["required_steps"] = _required_steps(
        changes["affected_tasks"], new, changes["paths"]["changed"]
    )
    changes["impact"] = _impact(old, new, changes)
    return changes


def affected(before: Any, after: Any) -> dict[str, list[str]]:
    return diff(before, after)["affected"]


def _affected(
    old: Mapping[str, Any], new: Mapping[str, Any], omap: Mapping[str, str], direct: Mapping[str, Iterable[str]]
):
    old_o, new_o = _rows(old, "objects"), {omap.get(row["id"], row["id"]): row for row in new["objects"]}
    old_r, new_r = _rows(old, "relations"), _rows(new, "relations")
    old_e, new_e = _rows(old, "evidence"), _rows(new, "evidence")
    all_o, all_r = list(old_o.items()) + list(new_o.items()), list(old_r.items()) + list(new_r.items())
    objects = {omap.get(key, key) for key in direct["objects"]}
    relations, evidence = set(direct["relations"]), set(direct["evidence"])
    direct_strings = {
        omap.get(row["subject"], row["subject"])
        for key in relations
        for row in (old_r.get(key), new_r.get(key))
        if row and row["kind"] in {"series", "string_connections"}
    }
    direct_strings.update(key for key in objects if (old_o.get(key) or new_o.get(key) or {}).get("kind") == "string")
    while True:
        sizes = len(objects), len(relations), len(evidence)
        for key in list(relations):
            for row in (old_r.get(key), new_r.get(key)):
                if row:
                    objects.update(_relation_objects(row, omap))
                    evidence.update(_refs(row))
        for key in list(objects):
            for row in (old_o.get(key), new_o.get(key)):
                if row:
                    evidence.update(row.get("refs") or [])
            for rid, row in all_r:
                if row["subject"] == key and row["kind"] in {"series", "string_connections"}:
                    relations.add(rid)
                elif row["kind"] == "series":
                    members = set(row["membership"].get("value") or []) | set(row["order"].get("value") or [])
                    members.update(edge[end] for edge in row["edges"] for end in ("from", "to"))
                    if key in {omap.get(member, member) for member in members}:
                        relations.add(rid)
        for ref in list(evidence):
            for key, row in all_o:
                if ref in (row.get("refs") or []):
                    objects.add(key)
            for key, row in all_r:
                if ref in set(_refs(row)):
                    relations.add(key)
        inverters = {
            omap.get(row["inverter"].get("value"), row["inverter"].get("value"))
            for key in relations
            for row in (old_r.get(key), new_r.get(key))
            if row and row["kind"] == "string_connections" and row["inverter"].get("value") is not None
        }
        for key, row in all_r:
            if (
                row["kind"] == "string_connections"
                and omap.get(row["inverter"].get("value"), row["inverter"].get("value")) in inverters
            ):
                relations.add(key)
        if sizes == (len(objects), len(relations), len(evidence)):
            break
    object_ids = set(objects)
    strings = {
        key
        for key in object_ids
        if old_o.get(key, {}).get("kind") == "string" or new_o.get(key, {}).get("kind") == "string"
    }
    series = {
        row["subject"]
        for key in relations
        for row in (old_r.get(key), new_r.get(key))
        if row and row["kind"] == "series"
    }
    units = {row["unit_id"] for ref in evidence for row in (old_e.get(ref), new_e.get(ref)) if row}
    computations = set(direct["computations"])
    for row in old["computations"] + new["computations"]:
        for path in row["fact_paths"]:
            parsed = _path(path)
            if parsed and (
                parsed[1] in relations or omap.get(parsed[1], parsed[1]) in objects or parsed[1] in evidence
            ):
                computations.add(row["id"])
    return {
        "objects": sorted(object_ids),
        "strings": sorted(strings),
        "series": sorted(series),
        "relations": sorted(relations),
        "evidence": sorted(evidence),
        "units": sorted(units),
        "neighbors": sorted(series - direct_strings),
        "computations": sorted(computations),
    }


def _issues(value):
    if value is None:
        return []
    if isinstance(value, Mapping):
        value = value.get("issues", [])
    elif is_dataclass(value) and not isinstance(value, type):
        value = asdict(value)["issues"]
    return list(value)


_STRUCTURAL_CODES = {
    "INVALID_FACTS", "UNKNOWN_EVIDENCE", "UNKNOWN_UNIT", "INVALID_EVIDENCE_BOUNDS", "INVALID_PRIMITIVE",
    "MODULE_OUTSIDE_EVIDENCE", "INVENTORY_MISMATCH", "BASELINE_HAS_PARENT", "REVISION_PARENT_MISMATCH",
    "DUPLICATE_ID", "INVALID_SUBJECT", "INVALID_MEMBER", "INVALID_TARGET", "INVALID_GAP",
    "INVALID_GAP_CANDIDATE", "UNKNOWN_SCOPE", "DUPLICATE_SURVEY", "SURVEY_SOURCE_MISMATCH",
    "INVALID_DUPLICATE", "INVALID_ACCESS_SCOPE", "ACCESS_SURVEY_REQUIRED", "INVALID_COMPUTATION",
    "INVALID_SCRIPT_SELECTION", "COMPUTED_WITHOUT_PROOF",
}
_EXECUTION_CODES = {
    "REPLAY_BINDING", "REPLAY_FIELDS", "REPLAY_FAILED", "REPLAY_SCRIPT_UNAVAILABLE", "REPLAY_SCRIPTS_TOO_LARGE",
    "REPLAY_OUTPUT_INVALID", "REPLAY_ARCHIVE_MISMATCH", "REPLAY_MISMATCH", "REPLAY_TARGET",
    "REPLAY_LOCATION_REQUIRED",
}


def _issue_classification(issue: Mapping[str, Any]) -> str:
    code = str(issue.get("code") or issue.get("reason") or "UNKNOWN")
    if code == "REPLAY_REQUIRED":
        return "awaiting_replay"
    if code in _STRUCTURAL_CODES or code.startswith("INVALID_") or code.startswith("UNKNOWN_"):
        return "structure"
    if code in _EXECUTION_CODES:
        return "execution"
    if ("CONFLICT" in code or "MISMATCH" in code or code.startswith("DUPLICATE_")
            or code in {"MODULE_MULTIPLE_MEMBERSHIP", "TERMINAL_OCCUPIED", "UNUSED_DEVICE_CONNECTED",
                        "MISSING_SOURCE_STRING", "SERIES_OWNER_UNRESOLVED"}):
        return "fact_conflict"
    if ("UNRESOLVED" in code or "REQUIRED" in code or code.startswith("MISSING_")
            or code.startswith("EMPTY_") or code in {"INVALID_SERIES_ORDER", "INVALID_SERIES_SEGMENTS"}):
        return "evidence_gap"
    return "structure"


def _unique_values(values: Iterable[Any]) -> list[Any]:
    found, keys = [], set()
    for value in values:
        key = _dump(value)
        if key not in keys:
            keys.add(key)
            found.append(value)
    return found


def _diagnostic_doc(value: Any):
    if value is None:
        return None
    if hasattr(value, "_data_copy"):
        return value._data_copy()
    if isinstance(value, Mapping):
        return deepcopy(dict(value))
    try:
        if isinstance(value, (bytes, bytearray)):
            return json.loads(value)
        text = os.fspath(value)
        if text.lstrip().startswith(("{", "[")):
            return json.loads(text)
        return json.loads(Path(text).read_text(encoding="utf-8"))
    except (OSError, TypeError, ValueError):
        return None


def _diagnostic_row(raw: Mapping[str, Any] | None, section: str | None, token: str | None):
    if raw is None or section is None or token is None:
        return None
    rows = raw.get(section)
    if not isinstance(rows, list):
        return None
    if token.isdigit() and int(token) < len(rows):
        return rows[int(token)] if isinstance(rows[int(token)], Mapping) else None
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        if str(row.get("id")) == token:
            return row
        if section == "survey" and str(row.get("unit_id")) == token:
            return row
    return None


def _expected_structure(section: str | None, field: str | None, issue: Mapping[str, Any]):
    if "expected" in issue:
        return deepcopy(issue["expected"])
    if section != "relations" or field is None:
        return None
    base = field.split(".", 1)[0]
    if base in {"membership", "order", "inverter", "mppt", "terminal", "connection_order", "target"}:
        return {
            "value": "array | null" if base in {"membership", "order"} else "object ID | integer | null",
            "status": "confirmed | unresolved",
            "refs": "evidence ID array",
            "basis": "nonempty text",
        }
    if base == "edges":
        return [{"from": "module ID", "to": "module ID", "refs": "evidence ID array"}]
    return None


def _issue_context(
    issue: Mapping[str, Any],
    raw: Mapping[str, Any] | None,
    evidence: Mapping[str, Mapping[str, Any]],
):
    values = issue.get("fields") or issue.get("pointers") or ()
    pointers = [value for value in values if isinstance(value, str) and value.startswith("/")]
    if not pointers and isinstance(issue.get("identity"), str) and issue["identity"].startswith("/"):
        pointers = [issue["identity"]]
    pointer = pointers[0] if pointers else None
    parts = pointer.split("/")[1:] if pointer else []
    section = parts[0] if parts else None
    token = _unesc(parts[1]) if len(parts) > 1 else None
    field = ".".join(_unesc(part) for part in parts[2:]) if len(parts) > 2 else None
    row = _diagnostic_row(raw, section, token)
    raw_locations = issue.get("locations")
    locations: list[Any] = raw_locations if isinstance(raw_locations, list) else []
    refs = list(issue.get("refs") or ())
    if not refs and isinstance(row, Mapping):
        refs = [
            ref for item in (row, *row.values()) if isinstance(item, dict)
            and isinstance(item.get("refs"), list) for ref in item["refs"] if isinstance(ref, str)
        ]
    derived = [
        {"unit_id": evidence[ref]["unit_id"], "bbox": list(evidence[ref]["bbox"])}
        for ref in refs
        if ref in evidence
    ]
    if (
        section == "evidence" and isinstance(row, Mapping)
        and isinstance(row.get("unit_id"), str) and isinstance(row.get("bbox"), list)
    ):
        derived.append({"unit_id": row["unit_id"], "bbox": list(row["bbox"])})
    location_values = _unique_values([*locations, *derived])
    if row:
        row = {k: v for k, v in row.items() if isinstance(v, str)}
    relation_row = row if section == "relations" and isinstance(row, Mapping) else None
    object_row = row if section == "objects" and isinstance(row, Mapping) else None
    return {
        "pointer": pointer,
        "section": section,
        "field": field,
        "relation_type": (
            relation_row.get("kind") if relation_row else issue.get("relation_type")
        ),
        "relation_id": (
            relation_row.get("id") if relation_row else issue.get("relation_id")
        ),
        "subject": (
            relation_row.get("subject") if relation_row else issue.get("subject")
        ),
        "object_id": object_row.get("id") if object_row else issue.get("object_id"),
        "locations": location_values,
        "location_recovered": bool(location_values),
        "expected_structure": _expected_structure(section, field, issue),
    }


def diagnostics(report: Any, *, doc: Any = None, file: str | None = None, limit: int = 32) -> dict[str, Any]:
    """Group validation feedback by shared cause while retaining every original issue."""
    if limit < 1:
        raise ValueError("limit must be positive")
    data = (
        report
        if isinstance(report, Mapping)
        else asdict(report)
        if is_dataclass(report) and not isinstance(report, type)
        else None
    )
    issues = _issues(report)
    declared_blocking = data.get("blocking") if data is not None else None
    blocking = list(declared_blocking) if isinstance(declared_blocking, list) else [
        issue.get("code") for issue in issues if issue.get("severity") == "blocking"
    ]
    not_checked = list(data.get("not_checked", ())) if data is not None else []
    raw = _diagnostic_doc(doc)
    if not isinstance(raw, Mapping):
        raw = {}
    from . import fact_problems

    problems = fact_problems.problem_report(
        data if data is not None else {"issues": issues},
        doc=raw or None,
        file=file or "facts.json",
        limit=min(limit, 2),
    )
    records = raw.get("evidence")
    evidence = {
        item["id"]: item for item in (records if isinstance(records, list) else ())
        if isinstance(item, Mapping) and isinstance(item.get("id"), str)
        and isinstance(item.get("unit_id"), str) and isinstance(item.get("bbox"), list)
    }
    contexts = [_issue_context(issue, raw, evidence) for issue in issues]
    grouped: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    for issue in issues:
        grouped[str(issue.get("code") or issue.get("reason") or "UNKNOWN")].append(issue)
    clusters_by_key: dict[tuple[Any, ...], list[tuple[Mapping[str, Any], dict[str, Any]]]] = defaultdict(list)
    for issue, context in zip(issues, contexts, strict=True):
        code = str(issue.get("code") or issue.get("reason") or "UNKNOWN")
        reason_text = str(
            issue.get("error_reason")
            if issue.get("error_reason") is not None
            else issue.get("reason")
            if issue.get("reason") is not None
            else code
        )
        key = (
            code,
            _issue_classification(issue),
            context["relation_type"] or "",
            context["field"] or "",
            reason_text,
        )
        clusters_by_key[key].append((issue, context))
    groups: list[dict[str, Any]] = []
    field_counts = Counter(_issue_classification(issue) for issue in issues)
    for code, rows in sorted(grouped.items()):
        classification = _issue_classification(rows[0])
        conflicts = [
            {"issue_id": row.get("issue_id"), "targets": list(row.get("targets", ())),
             "expected": deepcopy(row.get("expected")), "observed": deepcopy(row.get("observed"))}
            for row in rows if "expected" in row or "observed" in row
        ]
        gaps = [
            {"issue_id": row.get("issue_id"), "targets": list(row.get("targets", ())),
             "refs": list(row.get("refs", ())), "reason": row.get("reason")}
            for row in rows if classification == "evidence_gap"
        ]
        views = _unique_values(
            view for row in rows for view in (row.get("next_views") or ())
        )[:limit]
        groups.append({
            "reason": code,
            "classification": classification,
            "count": len(rows),
            "blocking": [row.get("code") for row in rows if row.get("severity") == "blocking"],
            "issue_ids": sorted({str(row.get("issue_id")) for row in rows if row.get("issue_id") is not None}),
            "targets": sorted({str(target) for row in rows for target in row.get("targets", ())}),
            "fields": sorted({str(field) for row in rows for field in row.get("fields", ())}),
            "refs": sorted({str(ref) for row in rows for ref in row.get("refs", ())}),
            "locations": _unique_values(
                location for row in rows for location in (row.get("locations") or ())
            ),
            "conflicts": conflicts,
            "gaps": gaps,
            "next_views": views,
            "reason_text": sorted({str(row["reason"]) for row in rows if row.get("reason") is not None}),
            "relation_types": sorted({
                context["relation_type"] for issue, context in zip(issues, contexts, strict=True)
                if str(issue.get("code") or issue.get("reason") or "UNKNOWN") == code and context["relation_type"]
            }),
            "samples": deepcopy(rows[:min(limit, 3)]),
        })
    clusters: list[dict[str, Any]] = []
    for (code, classification, _, field, error_reason), entries in sorted(clusters_by_key.items()):
        rows = [issue for issue, _ in entries]
        context_rows = [context for _, context in entries]
        relation_ids = sorted({str(item["relation_id"]) for item in context_rows if item["relation_id"]})
        subjects = sorted({str(item["subject"]) for item in context_rows if item["subject"]})
        locations = _unique_values(location for row in rows for location in (row.get("locations") or ()))
        derived_locations = _unique_values(
            location for context in context_rows for location in context["locations"]
        )
        all_locations = _unique_values([*locations, *derived_locations])
        expected = _unique_values(
            context["expected_structure"] for context in context_rows
            if context["expected_structure"] is not None
        )
        clusters.append({
            "reason": code,
            "classification": classification,
            "relation_type": next((item["relation_type"] for item in context_rows if item["relation_type"]), None),
            "field": field or None,
            "error_reason": error_reason,
            "count": len(rows),
            "blocking_count": sum(row.get("severity") == "blocking" for row in rows),
            "issue_ids": sorted({str(row["issue_id"]) for row in rows if row.get("issue_id") is not None}),
            "relation_id": relation_ids[0] if len(relation_ids) == 1 else None,
            "relation_ids": relation_ids,
            "subject": subjects[0] if len(subjects) == 1 else None,
            "subjects": subjects,
            "object_ids": sorted({str(item["object_id"]) for item in context_rows if item["object_id"]}),
            "targets": sorted({str(target) for row in rows for target in row.get("targets", ())}),
            "refs": sorted({str(ref) for row in rows for ref in row.get("refs", ())}),
            "pointers": sorted({str(item["pointer"]) for item in context_rows if item["pointer"]}),
            "locations": all_locations,
            "location_recovered": bool(all_locations),
            "expected_structure": expected,
            "sample_issues": deepcopy(rows[:min(limit, 3)]),
        })
    structural = [issue for issue in issues if _issue_classification(issue) == "structure"]
    structural_blocks = [issue for issue in structural if issue.get("severity") == "blocking"]
    prerequisites = []
    if structural_blocks:
        skipped = [name for name in not_checked if name in {
            "evidence", "electrical", "original_relations", "replay", "source_review", "publication"
        }]
        prerequisites.append({
            "classification": "structure",
            "codes": sorted({str(issue.get("code")) for issue in structural_blocks}),
            "skipped_checks": skipped,
            "next": "修复结构或引用问题后再执行原图、复跑与发布检查",
        })
    result = {
        "summary": {
            "blocking": len(blocking),
            "unresolved": sum(issue.get("severity") == "unresolved" for issue in issues),
            "groups": len(groups),
            "fact_conflicts": field_counts["fact_conflict"],
            "awaiting_replay": field_counts["awaiting_replay"],
            "evidence_gaps": field_counts["evidence_gap"],
            "structure": field_counts["structure"],
            "execution": field_counts["execution"],
        },
        "groups": groups,
        "clusters": clusters,
        "sample_issues": deepcopy(issues[:min(limit, 3)]),
        "fact_conflicts": [item for group in groups if group["classification"] == "fact_conflict"
                           for item in group["conflicts"]],
        "evidence_gaps": [item for group in groups if group["classification"] == "evidence_gap"
                          for item in group["gaps"]],
        "awaiting_replay": sorted({group["reason"] for group in groups
                                   if group["classification"] == "awaiting_replay"}),
        "prerequisites": prerequisites,
        "not_checked": not_checked,
        "issues": list(issues),
        "limited_views": any(sum(len(row.get("next_views") or ()) for row in rows) > limit
                             for rows in grouped.values()),
        "problem_report": problems,
    }
    if isinstance(raw, Mapping) and all(
        name in raw for name in ("schema", "inventory_id", *_SECTIONS)
    ):
        result["facts_digest"] = _hash(raw)
    return result


def filter_issues(issues: Any, scope: Mapping[str, Iterable[str]], *, doc: Any = None) -> list[dict[str, Any]]:
    targets = {
        value
        for key in ("objects", "strings", "series", "relations", "evidence", "units", "computations")
        for value in scope.get(key, ())
    }
    allowed = {
        "relations": set(scope.get("relations", ())),
        "objects": set(scope.get("objects", ())) | set(scope.get("strings", ())),
        "evidence": set(scope.get("evidence", ())),
    }
    document = _as_doc(doc) if doc is not None else None
    result = []
    for issue in _issues(issues):
        matched = bool(set(issue.get("targets", ())) & targets) or bool(
            set(issue.get("refs", ())) & allowed["evidence"]
        )
        if not matched and document is not None:
            for field in issue.get("fields", ()):
                parts = field.split("/")
                if len(parts) < 3 or parts[1] not in allowed:
                    continue
                key, candidates = _unesc(parts[2]), {_unesc(parts[2])}
                if key.isdigit() and int(key) < len(document[parts[1]]):
                    candidates.add(document[parts[1]][int(key)]["id"])
                if candidates & allowed[parts[1]]:
                    matched = True
                    break
        if matched:
            result.append(issue)
    return result


def _duplicates(doc: Mapping[str, Any], relations: set[str], objects: set[str]):
    owners: dict[str, list[tuple[str, str]]] = defaultdict(list)
    for row in doc["relations"]:
        if row["kind"] == "series":
            for member in set(row["membership"].get("value") or []):
                owners[member].append((row["subject"], row["id"]))
    result = []
    for member, entries in sorted(owners.items()):
        subjects = sorted({subject for subject, _ in entries})
        if len(entries) > 1 and (
            member in objects or set(subjects) & objects or {rid for _, rid in entries} & relations
        ):
            result.append(
                {
                    "issue_id": _hash([doc["inventory_id"], _RULES, "MODULE_MULTIPLE_MEMBERSHIP", member, *subjects]),
                    "code": "MODULE_MULTIPLE_MEMBERSHIP",
                    "severity": "blocking",
                    "targets": [member, *subjects],
                    "fields": [f"/relations/{_esc(rid)}/membership" for _, rid in sorted(entries)],
                }
            )
    return result


def local_validate(
    draft: Any, *, previous: Any = None, issues: Any = None, scope: str | Sequence[str] | None = None
) -> dict[str, Any]:
    current = _as_doc(draft)
    changes = diff(previous, current) if previous is not None else None
    if scope is not None:
        keys = [scope] if isinstance(scope, str) else list(scope)
        direct = {
            "objects": {key for key in keys if any(row["id"] == key for row in current["objects"])},
            "relations": {row["id"] for row in current["relations"] if row["id"] in keys or row["subject"] in keys},
            "evidence": {key for key in keys if any(row["id"] == key for row in current["evidence"])},
            "computations": set(),
        }
        if not (direct["objects"] or direct["relations"] or direct["evidence"]):
            raise KeyError(keys[0] if keys else "scope")
        affected_scope = _affected(current, current, {}, direct)
    elif changes is not None:
        affected_scope = changes["affected"]
    else:
        affected_scope = {
            "objects": sorted(row["id"] for row in current["objects"]),
            "strings": sorted(row["id"] for row in current["objects"] if row["kind"] == "string"),
            "series": sorted(row["subject"] for row in current["relations"] if row["kind"] == "series"),
            "relations": sorted(row["id"] for row in current["relations"]),
            "evidence": sorted(row["id"] for row in current["evidence"]),
            "units": sorted({row["unit_id"] for row in current["evidence"]}),
            "neighbors": [],
            "computations": sorted(row["id"] for row in current["computations"]),
        }
    supplied = filter_issues(issues, affected_scope, doc=current) if issues is not None else []
    found = _duplicates(
        current, set(affected_scope["relations"]), set(affected_scope["objects"]) | set(affected_scope["strings"])
    )
    seen = {(issue["code"], tuple(issue.get("targets", ()))) for issue in supplied}
    merged = supplied + [issue for issue in found if (issue["code"], tuple(issue["targets"])) not in seen]
    merged.sort(key=lambda issue: (issue["code"], issue.get("targets", []), issue["issue_id"]))
    result = {
        "scope": scope,
        "inventory_id": current["inventory_id"],
        "facts_digest": _hash(current),
        "rules": _RULES,
        "issues": merged,
        "blocking": [issue["code"] for issue in merged if issue.get("severity") == "blocking"],
        "checked": ["contract", "references", "local_uniqueness"],
        "not_checked": [
            "source_evidence",
            "domain_rules",
            "station_coverage",
            "source_review",
            "replay",
            "publication",
        ],
        "affected": affected_scope,
        "previous": changes,
    }
    result["diagnostics"] = diagnostics(result, doc=current)
    return result


local_check = local_validate


class SeriesDraft:
    def __init__(self, draft, relation_id):
        self._draft, self.relation_id = draft, relation_id

    def _row(self):
        return next(row for row in self._draft._doc["relations"] if row["id"] == self.relation_id)

    def replace_order(
        self,
        sequence: Sequence[str] | None,
        *,
        refs: Iterable[str] | None = None,
        basis: str | None = None,
        method: str | None = None,
        edges: Sequence[Mapping[str, Any]] | None = None,
    ) -> FactsDraft:
        before, row = self._draft._data_copy(), self._row()
        values = list(sequence) if sequence is not None else []
        judgment = row["order"]
        judgment["value"], judgment["status"] = values or None, "confirmed" if values else "unresolved"
        judgment["refs"] = list(judgment["refs"] if refs is None else refs)
        if basis is not None:
            judgment["basis"] = basis
        if method is not None:
            judgment["method"] = method
        row["edges"] = (
            deepcopy(list(edges))
            if edges is not None
            else [
                {"from": left, "to": right, "refs": list(judgment["refs"])} for left, right in zip(values, values[1:])
            ]
        )
        self._draft._commit(before)
        return self._draft

    def replace_membership(
        self,
        members: Sequence[str] | None,
        *,
        refs: Iterable[str] | None = None,
        basis: str | None = None,
        method: str | None = None,
    ) -> FactsDraft:
        before, row = self._draft._data_copy(), self._row()
        values = list(members) if members is not None else []
        old = set(row["membership"].get("value") or [])
        judgment = row["membership"]
        judgment["value"], judgment["status"] = values or None, "confirmed" if values else "unresolved"
        judgment["refs"] = list(judgment["refs"] if refs is None else refs)
        if basis is not None:
            judgment["basis"] = basis
        if method is not None:
            judgment["method"] = method
        if set(values) != old:
            row["order"].update(value=None, status="unresolved")
            row["edges"] = [edge for edge in row["edges"] if edge["from"] in values and edge["to"] in values]
        self._draft._commit(before)
        return self._draft


class RelationDraft:
    def __init__(self, draft, relation_id):
        self._draft, self.relation_id = draft, relation_id

    def _row(self):
        return next(row for row in self._draft._doc["relations"] if row["id"] == self.relation_id)

    @staticmethod
    def _method(value):
        value = _text(value, "method")
        if value not in _METHODS:
            raise ValueError("method must be observed, computed or reasoned")
        return value

    def _modules(self, value, name: str) -> list[str]:
        values = _texts(value, name, allow_empty=True)
        if len(values) != len(set(values)):
            raise ValueError(f"{name} contains duplicate object ids")
        for member in values:
            if self._draft._object(member)["kind"] != "module":
                raise ValueError(f"INVALID_MEMBER: {name} target must be a module object: {member}")
        return values

    def _edges(self, value, members: set[str]) -> list[dict[str, Any]]:
        if not isinstance(value, Sequence) or isinstance(value, (str, bytes, bytearray)):
            raise TypeError("edges must be an array of objects")
        rows = []
        for raw in value:
            if not isinstance(raw, Mapping):
                raise TypeError("edges entries must be objects")
            left = _text(raw.get("from"), "edge.from")
            right = _text(raw.get("to"), "edge.to")
            for endpoint in (left, right):
                if self._draft._object(endpoint)["kind"] != "module":
                    raise ValueError(f"INVALID_MEMBER: series edge endpoint must be a module: {endpoint}")
                if members and endpoint not in members:
                    raise ValueError(f"INVALID_MEMBER: series edge endpoint is outside membership: {endpoint}")
            refs = self._draft._evidence(raw.get("refs"))
            rows.append({"from": left, "to": right, "refs": refs})
        return rows

    def _target_kind(self, row: Mapping[str, Any], field: str) -> str:
        if row["kind"] == "mppt_inverters":
            return "inverter"
        if row["kind"] == "terminal_mppts":
            return "mppt"
        return field

    def replace(
        self,
        field: str,
        value: Any = _UNSET,
        *,
        refs: Iterable[str] | None = None,
        basis: str | None = None,
        method: str | None = None,
        direction: Any = _UNSET,
        edges: Sequence[Mapping[str, Any]] | None = None,
    ) -> FactsDraft:
        field = _text(field, "field")
        row = self._row()
        if field not in RELATION_TARGETS[row["kind"]]:
            raise ValueError(f"Field {field!r} is not valid for {row['kind']}")
        reference_values = self._draft._evidence(refs) if refs is not None else None
        basis_value = _text(basis, "basis") if basis is not None else None
        method_value = self._method(method) if method is not None else None

        if field == "membership":
            if value is _UNSET:
                before = self._draft._data_copy()
                judgment = row["membership"]
                if reference_values is not None:
                    judgment["refs"] = reference_values
                if basis_value is not None:
                    judgment["basis"] = basis_value
                if method_value is not None:
                    judgment["method"] = method_value
                self._draft._commit(before)
                return self._draft
            members = self._modules(value, "membership")
            self._draft.series(self.relation_id).replace_membership(
                members or None, refs=reference_values, basis=basis_value, method=method_value
            )
            return self._draft

        if field == "order":
            if value is _UNSET:
                before = self._draft._data_copy()
                judgment = row["order"]
                if reference_values is not None:
                    judgment["refs"] = reference_values
                if basis_value is not None:
                    judgment["basis"] = basis_value
                if method_value is not None:
                    judgment["method"] = method_value
                if edges is not None:
                    member_set = set(row["membership"].get("value") or [])
                    row["edges"] = self._edges(edges, member_set)
                self._draft._commit(before)
                return self._draft
            sequence = self._modules(value, "order")
            members = row["membership"].get("value") or []
            if sequence and (not members or set(sequence) != set(members)):
                raise ValueError("INVALID_SERIES_ORDER: order must contain each membership module exactly once")
            edge_rows = self._edges(edges, set(members)) if edges is not None else None
            self._draft.series(self.relation_id).replace_order(
                sequence or None,
                refs=reference_values,
                basis=basis_value,
                method=method_value,
                edges=edge_rows,
            )
            return self._draft

        before = self._draft._data_copy()
        current = row.get(field)
        if field == "connection_order":
            if value is _UNSET:
                if not isinstance(current, dict):
                    raise ValueError("connection_order has no current judgment")
                updated = deepcopy(current)
            else:
                updated = deepcopy(current) if isinstance(current, dict) else {}
                updated["value"] = deepcopy(value)
                updated["status"] = "unresolved" if value is None else "confirmed"
            if reference_values is not None:
                updated["refs"] = reference_values
            elif not isinstance(updated.get("refs"), list) or not updated["refs"]:
                raise ValueError("refs are required for connection_order")
            if basis_value is not None:
                updated["basis"] = basis_value
            if method_value is not None:
                updated["method"] = method_value
            if updated.get("value") is not None:
                position = updated["value"]
                if isinstance(position, bool) or not isinstance(position, int) or position <= 0:
                    raise ValueError("connection_order value must be a positive integer")
                order_direction = updated.get("direction") if direction is _UNSET else direction
                try:
                    updated["direction"] = _text(order_direction, "direction")
                except ValueError as error:
                    raise ValueError("connection_order requires a direction") from error
            else:
                updated.pop("direction", None)
            row[field] = updated
        else:
            if value is _UNSET and not isinstance(current, dict):
                raise ValueError(f"{field} has no current judgment")
            updated = deepcopy(current) if isinstance(current, dict) else {}
            if value is not _UNSET:
                updated["value"] = deepcopy(value)
                updated["status"] = "unresolved" if value is None else "confirmed"
                if value is not None:
                    expected = self._target_kind(row, field)
                    try:
                        target = self._draft._object(value)
                    except KeyError as error:
                        raise ValueError(
                            f"INVALID_TARGET: {field} target must be a {expected} object: {value}"
                        ) from error
                    if target["kind"] != expected:
                        raise ValueError(
                            f"INVALID_TARGET: {field} target must be a {expected} object: {value}"
                        )
            if reference_values is not None:
                updated["refs"] = reference_values
            elif not isinstance(updated.get("refs"), list) or not updated["refs"]:
                raise ValueError(f"refs are required for {field}")
            if basis_value is not None:
                updated["basis"] = basis_value
            if method_value is not None:
                updated["method"] = method_value
            row[field] = updated
        self._draft._commit(before)
        return self._draft

    def replace_evidence(self, field: str, refs: Iterable[str], *, basis: str | None = None) -> FactsDraft:
        return self.replace(field, refs=refs, basis=basis)


class FactsDraft:
    def __init__(self, doc, *, _inventory: Mapping[str, Any] | None = None):
        self._doc = _valid(doc)
        self.last_invalidated: list[dict[str, Any]] = []
        self._inventory = deepcopy(dict(_inventory)) if _inventory is not None else None
        self._batch_depth = 0
        self.last_change: dict[str, Any] = {}

    def _data_copy(self):
        return deepcopy(self._doc)

    @property
    def inventory_id(self) -> str:
        return self._doc["inventory_id"]

    @property
    def last_impact(self) -> dict[str, Any]:
        return deepcopy(self.last_change.get("impact", {}))

    @contextmanager
    def _edit(self):
        before = self._data_copy()
        try:
            yield
            proposed = _valid(self._doc)
            if self._batch_depth:
                self._doc = proposed
            else:
                self._finish(before, proposed)
        except Exception:
            self._doc = before
            raise

    @contextmanager
    def batch(self):
        """Apply several edits atomically and produce one change/impact report."""
        outer = self._batch_depth == 0
        before = self._data_copy() if outer else None
        self._batch_depth += 1
        try:
            yield self
        except Exception:
            self._batch_depth -= 1
            if outer and before is not None:
                self._doc = before
            raise
        else:
            self._batch_depth -= 1
            if outer and before is not None:
                self._finish(before, _valid(self._doc))

    def _finish(self, before: Mapping[str, Any], proposed: Mapping[str, Any]) -> None:
        alignment = _align_objects(before, proposed)
        invalidated = _proof_diff(before, proposed, alignment["mapping"])["invalidated"]
        remove = {item["id"] for item in invalidated}
        current = _valid(proposed)
        if remove:
            current["computations"] = [row for row in current["computations"] if row["id"] not in remove]
            current = _valid(current)
            invalidated = _proof_diff(before, current, alignment["mapping"])["invalidated"]
        self._doc, self.last_invalidated = deepcopy(current), invalidated
        self.last_change = diff(before, self._doc) if not _same(before, self._doc) else {}

    def _commit(self, before: Mapping[str, Any]) -> None:
        try:
            proposed = _valid(self._doc)
            if self._batch_depth:
                self._doc = proposed
            else:
                self._finish(before, proposed)
        except Exception:
            self._doc = _valid(before)
            raise

    def path(self, section: str, identifier: str, field: str | None = None) -> str:
        """Return a JSON Pointer with escaped section and local ID components."""
        if not isinstance(section, str) or not section:
            raise ValueError("section must be a nonempty string")
        pointer = f"/{_esc(_text(section, 'section'))}/{_esc(_text(identifier, 'identifier'))}"
        return pointer if field is None else f"{pointer}/{_esc(_text(field, 'field'))}"

    def _unit(self, unit_id: str) -> None:
        _text(unit_id, "unit_id")
        if self._inventory is not None and unit_id not in self._inventory["units"]:
            raise ValueError(f"Unknown inventory unit_id: {unit_id}")

    def _evidence(self, refs: Iterable[str]) -> list[str]:
        values = _texts(refs, "refs")
        known = _rows(self._doc, "evidence")
        missing = [ref for ref in values if ref not in known]
        if missing:
            raise KeyError(f"Unknown evidence refs: {', '.join(missing)}")
        return list(dict.fromkeys(values))

    def _object(self, identifier: str) -> dict[str, Any]:
        try:
            return next(row for row in self._doc["objects"] if row["id"] == identifier)
        except StopIteration as error:
            raise KeyError(f"Unknown object: {identifier}") from error

    def _add_record(self, section: str, row: dict[str, Any]) -> dict[str, Any]:
        existing = next((item for item in self._doc[section] if item.get("id") == row["id"]), None)
        if existing is not None:
            if not _same(existing, row):
                raise ValueError(f"Conflicting {section} id: {row['id']}")
            return existing
        self._doc[section].append(row)
        return row

    def _put_object(self, row: dict[str, Any]) -> dict[str, Any]:
        existing = next((item for item in self._doc["objects"] if item["id"] == row["id"]), None)
        if existing is None:
            self._doc["objects"].append(row)
            return row
        for key, value in row.items():
            if key == "refs":
                continue
            if key not in existing:
                existing[key] = deepcopy(value)
            elif not _same(existing[key], value):
                raise ValueError(f"Conflicting object {row['id']} field {key}")
        existing["refs"] = sorted(set(existing["refs"]) | set(row["refs"]))
        return existing

    def _merge_object_refs(self, identifier: str, refs: Iterable[str]) -> None:
        row = self._object(identifier)
        row["refs"] = sorted(set(row["refs"]) | set(refs))

    def _ensure_survey(
        self, unit_id: str, roles: Iterable[str], decision: str, refs: Iterable[str], basis: str, *,
        duplicate_of: str | None = None,
    ) -> None:
        role_values = _texts(roles, "roles")
        ref_values = self._evidence(refs)
        basis = _text(basis, "basis")
        decision = _text(decision, "decision")
        current = next((row for row in self._doc["survey"] if row["unit_id"] == unit_id), None)
        if current is None:
            self.add_survey(unit_id, role_values, decision, ref_values, basis, duplicate_of=duplicate_of)
            return
        if current["decision"] != decision or current.get("duplicate_of") != duplicate_of:
            raise ValueError(f"Conflicting survey for unit {unit_id}")
        current["roles"] = sorted(set(current["roles"]) | set(role_values))
        current["refs"] = sorted(set(current["refs"]) | set(ref_values))
        if basis not in current["basis"]:
            current["basis"] = f"{current['basis']}; {basis}"

    def add_evidence(
        self, unit_id: str, bbox: Sequence[float], observation: str, *, seqnos: Sequence[int] | None = None,
        entity_handles: Iterable[str] | None = None, identifier: str | None = None, key: str | None = None,
    ) -> str:
        unit_id = _text(unit_id, "unit_id")
        self._unit(unit_id)
        rect = _bbox4(bbox)
        observation = _text(observation, "observation")
        sequence = None
        if seqnos is not None:
            values = list(seqnos)
            if any(isinstance(value, bool) or not isinstance(value, int) or value < 0 for value in values):
                raise ValueError("seqnos must contain nonnegative integers")
            sequence = sorted(set(values)) or None
        handles = sorted(set(_texts(entity_handles, "entity_handles", allow_empty=True))) or None
        if key is not None:
            key = _text(key, "key")
        locator = {"unit_id": unit_id, "bbox": rect, "seqnos": sequence, "entity_handles": handles, "key": key}
        if key is None:
            locator["observation"] = observation
        evidence_id = _text(identifier, "identifier") if identifier is not None else _stable_id("E", locator)
        row: dict[str, Any] = {"id": evidence_id, "unit_id": unit_id, "bbox": rect, "observation": observation}
        if sequence is not None:
            row["seqnos"] = sequence
        if handles is not None:
            row["entity_handles"] = handles
        with self._edit():
            self._add_record("evidence", row)
        return evidence_id

    def update_evidence(
        self,
        identifier: str,
        *,
        unit_id: Any = _UNSET,
        bbox: Any = _UNSET,
        observation: Any = _UNSET,
        seqnos: Any = _UNSET,
        entity_handles: Any = _UNSET,
    ) -> FactsDraft:
        identifier = _text(identifier, "identifier")
        row = next((item for item in self._doc["evidence"] if item["id"] == identifier), None)
        if row is None:
            raise KeyError(f"Unknown evidence: {identifier}")
        if all(value is _UNSET for value in (unit_id, bbox, observation, seqnos, entity_handles)):
            raise ValueError("At least one evidence field is required")
        before = self._data_copy()
        if unit_id is not _UNSET:
            unit_id = _text(unit_id, "unit_id")
            self._unit(unit_id)
            row["unit_id"] = unit_id
        if bbox is not _UNSET:
            row["bbox"] = _bbox4(bbox)
        if observation is not _UNSET:
            row["observation"] = _text(observation, "observation")
        if seqnos is not _UNSET:
            if seqnos is None:
                row.pop("seqnos", None)
            else:
                values = list(seqnos)
                if any(isinstance(value, bool) or not isinstance(value, int) or value < 0 for value in values):
                    raise ValueError("seqnos must contain nonnegative integers")
                sequence = sorted(set(values)) or None
                if sequence is None:
                    row.pop("seqnos", None)
                else:
                    row["seqnos"] = sequence
        if entity_handles is not _UNSET:
            if entity_handles is None:
                row.pop("entity_handles", None)
            else:
                handles = sorted(set(_texts(entity_handles, "entity_handles", allow_empty=True))) or None
                if handles is None:
                    row.pop("entity_handles", None)
                else:
                    row["entity_handles"] = handles
        self._commit(before)
        return self

    def add_module(
        self, polygon: Sequence[Sequence[float]], *, refs: Iterable[str], identifier: str | None = None,
        original_code: str | None = None,
    ) -> str:
        ref_values, shape = self._evidence(refs), _polygon(polygon)
        evidence = _rows(self._doc, "evidence")
        locations = sorted((_locator(evidence[ref]) for ref in ref_values), key=_dump)
        object_id = (
            _text(identifier, "identifier")
            if identifier is not None else _stable_id("M", {"polygon": shape, "locations": locations})
        )
        row: dict[str, Any] = {"id": object_id, "kind": "module", "refs": ref_values, "polygon": shape}
        if original_code is not None:
            row["original_code"] = _text(original_code, "original_code")
        with self._edit():
            self._put_object(row)
        return object_id

    def add_string(
        self, original_code: str | None = None, *, refs: Iterable[str], identifier: str | None = None,
        declared_module_count: int | None = None, inferred_code: str | None = None,
        label_status: str | None = None, label_basis: str | None = None,
    ) -> str:
        ref_values = self._evidence(refs)
        code = _text(original_code, "original_code") if original_code is not None else None
        inferred = _text(inferred_code, "inferred_code") if inferred_code is not None else None
        status = _text(label_status, "label_status") if label_status is not None else None
        basis = _text(label_basis, "label_basis") if label_basis is not None else None
        if status == "inferred" and (inferred is None or basis is None):
            raise ValueError("Inferred string labels require inferred_code and label_basis")
        if status != "inferred" and (inferred is not None or basis is not None):
            raise ValueError("Only inferred string labels carry inferred_code and label_basis")
        if declared_module_count is not None and (
            isinstance(declared_module_count, bool) or not isinstance(declared_module_count, int)
            or declared_module_count <= 0
        ):
            raise ValueError("declared_module_count must be a positive integer")
        evidence = _rows(self._doc, "evidence")
        locations = sorted((_locator(evidence[ref]) for ref in ref_values), key=_dump)
        object_id = (
            _text(identifier, "identifier")
            if identifier is not None else _stable_id("S", {"code": code, "inferred": inferred, "locations": locations})
        )
        row: dict[str, Any] = {"id": object_id, "kind": "string", "refs": ref_values}
        optional = {"original_code": code, "declared_module_count": declared_module_count,
                    "inferred_code": inferred, "label_status": status, "label_basis": basis}
        row.update({key: value for key, value in optional.items() if value is not None})
        with self._edit():
            self._put_object(row)
        return object_id

    def add_device(
        self, kind: str, original_code: str | None = None, *, refs: Iterable[str], identifier: str | None = None,
        polygon: Sequence[Sequence[float]] | None = None, name: str | None = None, model: str | None = None,
        usage_status: str | None = None,
    ) -> str:
        kind = _text(kind, "kind")
        ref_values = self._evidence(refs)
        code = _text(original_code, "original_code") if original_code is not None else None
        shape = _polygon(polygon) if polygon is not None else None
        evidence = _rows(self._doc, "evidence")
        prefix = {"inverter": "INV", "mppt": "MPPT", "terminal": "T"}.get(kind, "EQ")
        object_id = (
            _text(identifier, "identifier")
            if identifier is not None
            else _stable_id(prefix, {"kind": kind, "code": code,
                                    "locations": sorted((_locator(evidence[ref]) for ref in ref_values), key=_dump)})
        )
        row: dict[str, Any] = {"id": object_id, "kind": kind, "refs": ref_values}
        optional = {"original_code": code, "polygon": shape,
                    "name": _text(name, "name") if name is not None else None,
                    "model": _text(model, "model") if model is not None else None,
                    "usage_status": _text(usage_status, "usage_status") if usage_status is not None else None}
        row.update({key: value for key, value in optional.items() if value is not None})
        with self._edit():
            self._put_object(row)
        return object_id

    def add_survey(
        self, unit_id: str, roles: Iterable[str], decision: str, refs: Iterable[str], basis: str, *,
        duplicate_of: str | None = None,
    ) -> FactsDraft:
        unit_id = _text(unit_id, "unit_id")
        self._unit(unit_id)
        role_values = _texts(roles, "roles")
        ref_values = self._evidence(refs)
        row: dict[str, Any] = {
            "unit_id": unit_id, "roles": list(dict.fromkeys(role_values)),
            "decision": _text(decision, "decision"), "refs": ref_values, "basis": _text(basis, "basis"),
        }
        if duplicate_of is not None:
            row["duplicate_of"] = _text(duplicate_of, "duplicate_of")
        current = next((item for item in self._doc["survey"] if item["unit_id"] == unit_id), None)
        if current is not None:
            if _same(current, row):
                return self
            raise ValueError(f"Survey already exists for unit {unit_id}")
        with self._edit():
            self._doc["survey"].append(row)
        return self

    @staticmethod
    def _judgment(
        value: Any, refs: Sequence[str], basis: str, method: str | None,
    ) -> dict[str, Any]:
        row: dict[str, Any] = {
            "value": deepcopy(value), "status": "unresolved" if value is None else "confirmed",
            "refs": list(refs), "basis": _text(basis, "basis"),
        }
        if method is not None:
            row["method"] = _text(method, "method")
        return row

    def add_series(
        self, subject: str, *, membership: Iterable[str] | None = None,
        order: Iterable[str] | None = None, refs: Iterable[str], basis: str,
        membership_refs: Iterable[str] | None = None, order_refs: Iterable[str] | None = None,
        edges: Sequence[Mapping[str, Any]] | None = None, method: str | None = None,
        identifier: str | None = None,
    ) -> str:
        subject = _text(subject, "subject")
        if self._object(subject)["kind"] != "string":
            raise ValueError(f"Series subject must be a string object: {subject}")
        if any(row["kind"] == "series" and row["subject"] == subject for row in self._doc["relations"]):
            raise ValueError(f"A series relation already exists for {subject}")
        general_refs = self._evidence(refs)
        members = _texts(membership, "membership", allow_empty=True)
        if len(members) != len(set(members)):
            raise ValueError("membership contains duplicate object ids")
        for member in members:
            if self._object(member)["kind"] != "module":
                raise ValueError(f"Series member must be a module: {member}")
        sequence = _texts(order, "order", allow_empty=True)
        if sequence:
            if len(sequence) != len(set(sequence)) or not members or set(sequence) != set(members):
                raise ValueError("Series order must contain each membership module exactly once")
            if any(self._object(member)["kind"] != "module" for member in sequence):
                raise ValueError("Series order members must be module objects")
        ordered = sequence or None
        membership_evidence = self._evidence(membership_refs) if membership_refs is not None else general_refs
        order_evidence = self._evidence(order_refs) if order_refs is not None else general_refs
        base = _text(basis, "basis")
        if edges is None:
            edge_rows = [
                {"from": left, "to": right, "refs": list(order_evidence)}
                for left, right in zip(sequence, sequence[1:])
            ]
        else:
            edge_rows = []
            for raw in edges:
                if not isinstance(raw, Mapping):
                    raise TypeError("edges entries must be objects")
                left, right = _text(raw.get("from"), "edge.from"), _text(raw.get("to"), "edge.to")
                refs_value = self._evidence(raw.get("refs", order_evidence))
                if any(self._object(endpoint)["kind"] != "module" for endpoint in (left, right)):
                    raise ValueError("Series edge endpoints must be module objects")
                if members and (left not in members or right not in members):
                    raise ValueError("Series edge endpoints must belong to membership")
                edge_rows.append({"from": left, "to": right, "refs": refs_value})
        relation_id = (
            _text(identifier, "identifier") if identifier is not None else _stable_id("Ser", {"subject": subject})
        )
        row: dict[str, Any] = {
            "id": relation_id, "kind": "series", "subject": subject,
            "membership": self._judgment(members or None, membership_evidence, base, method),
            "order": self._judgment(ordered, order_evidence, base, method), "edges": edge_rows,
        }
        with self._edit():
            self._add_record("relations", row)
        return relation_id

    def connect(
        self, subject: str, *, inverter: str | None = None, mppt: str | None = None,
        terminal: str | None = None, position: int | None = None, refs: Any, basis: Any,
        direction: str | None = None, method: str | None = None, identifier: str | None = None,
    ) -> str:
        subject = _text(subject, "subject")
        if self._object(subject)["kind"] != "string":
            raise ValueError(f"Connection subject must be a string object: {subject}")
        if any(row["kind"] == "string_connections" and row["subject"] == subject
               for row in self._doc["relations"]):
            raise ValueError(f"A string connection already exists for {subject}")
        reference_map = dict(refs) if isinstance(refs, Mapping) else None
        basis_map = dict(basis) if isinstance(basis, Mapping) else None

        def selected(mapping: Mapping[str, Any] | None, name: str) -> Any:
            if mapping is None:
                return refs if name != "basis" else basis
            if name not in mapping:
                raise KeyError(f"Missing {name!r} in mapping argument")
            return mapping[name]

        def target(name: str, value: str | None, expected_kind: str) -> dict[str, Any]:
            field_refs = self._evidence(selected(reference_map, name))
            field_basis = _text(basis_map.get(name) if basis_map is not None else basis, f"{name}.basis")
            object_id = _text(value, name) if value is not None else None
            if object_id is not None and self._object(object_id)["kind"] != expected_kind:
                raise ValueError(f"{name} target must be a {expected_kind} object: {object_id}")
            return self._judgment(object_id, field_refs, field_basis, method)

        row: dict[str, Any] = {
            "id": _text(identifier, "identifier") if identifier is not None else _stable_id("Con", {"subject": subject}),
            "kind": "string_connections", "subject": subject,
            "inverter": target("inverter", inverter, "inverter"),
            "mppt": target("mppt", mppt, "mppt"),
            "terminal": target("terminal", terminal, "terminal"),
            "connection_order": None,
        }
        if position is not None:
            if isinstance(position, bool) or not isinstance(position, int) or position <= 0:
                raise ValueError("position must be a positive integer")
            if direction is None:
                raise ValueError("direction is required for a confirmed connection position")
            position_refs = self._evidence(selected(reference_map, "connection_order"))
            position_basis = _text(
                basis_map.get("connection_order") if basis_map is not None else basis, "connection_order.basis"
            )
            position_row = self._judgment(position, position_refs, position_basis, method)
            position_row["direction"] = _text(direction, "direction")
            row["connection_order"] = position_row
        with self._edit():
            self._add_record("relations", row)
        return row["id"]

    def add_parent(
        self, subject: str, kind: str, *, target: str | None = None, refs: Iterable[str], basis: str,
        method: str | None = None, identifier: str | None = None,
    ) -> str:
        subject, kind = _text(subject, "subject"), _text(kind, "kind")
        self._object(subject)
        if any(row["kind"] == kind and row["subject"] == subject for row in self._doc["relations"]):
            raise ValueError(f"A {kind} relation already exists for {subject}")
        target_id = _text(target, "target") if target is not None else None
        if target_id is not None:
            self._object(target_id)
        relation_id = (
            _text(identifier, "identifier")
            if identifier is not None else _stable_id("Par", {"kind": kind, "subject": subject, "target": target_id})
        )
        row = {
            "id": relation_id, "kind": kind, "subject": subject,
            "target": self._judgment(target_id, self._evidence(refs), basis, method),
        }
        with self._edit():
            self._add_record("relations", row)
        return relation_id

    def add_gap(
        self, target: str, field: str, refs: Iterable[str], candidates: Iterable[str],
        attempts: Iterable[str], reason: str,
    ) -> FactsDraft:
        target, field = _text(target, "target"), _text(field, "field")
        if not any(row["id"] == target for row in self._doc["objects"] + self._doc["relations"]):
            raise KeyError(f"Unknown gap target: {target}")
        if any(row["target"] == target and row["field"] == field for row in self._doc["gaps"]):
            raise ValueError(f"A gap already exists for {target}/{field}")
        row = {
            "target": target, "field": field, "refs": self._evidence(refs),
            "candidates": list(dict.fromkeys(_texts(candidates, "candidates", allow_empty=True))),
            "attempts": _texts(attempts, "attempts"), "reason": _text(reason, "reason"),
        }
        with self._edit():
            self._doc["gaps"].append(row)
        return self

    def replace_gap(
        self,
        target: str,
        field: str,
        refs: Iterable[str],
        candidates: Iterable[str],
        attempts: Iterable[str],
        reason: str,
    ) -> FactsDraft:
        target, field = _text(target, "target"), _text(field, "field")
        if not any(row["id"] == target for row in self._doc["objects"] + self._doc["relations"]):
            raise KeyError(f"Unknown gap target: {target}")
        row = {
            "target": target,
            "field": field,
            "refs": self._evidence(refs),
            "candidates": list(dict.fromkeys(_texts(candidates, "candidates", allow_empty=True))),
            "attempts": _texts(attempts, "attempts"),
            "reason": _text(reason, "reason"),
        }
        before = self._data_copy()
        current = next(
            (item for item in self._doc["gaps"] if item["target"] == target and item["field"] == field),
            None,
        )
        if current is None:
            self._doc["gaps"].append(row)
        else:
            current.clear()
            current.update(row)
        self._commit(before)
        return self

    def remove_gap(self, target: str, field: str) -> FactsDraft:
        target, field = _text(target, "target"), _text(field, "field")
        before = self._data_copy()
        row = next(
            (item for item in self._doc["gaps"] if item["target"] == target and item["field"] == field),
            None,
        )
        if row is None:
            raise KeyError(f"Unknown gap: {target}/{field}")
        self._doc["gaps"].remove(row)
        self._commit(before)
        return self

    def add_access_claim(
        self, value: str, *, refs: Iterable[str], basis: str, inverter_id: str | None = None,
    ) -> FactsDraft:
        inverter = _text(inverter_id, "inverter_id") if inverter_id is not None else None
        if inverter is not None:
            self._object(inverter)
        row: dict[str, Any] = {
            "field": "access_diagram", "value": _text(value, "value"),
            "refs": self._evidence(refs), "basis": _text(basis, "basis"),
        }
        if inverter is not None:
            row["inverter_id"] = inverter
        current = next((item for item in self._doc["claims"]
                        if item.get("inverter_id") == inverter and item["field"] == "access_diagram"), None)
        if current is not None:
            if _same(current, row):
                return self
            raise ValueError("Conflicting access claim for the same scope")
        with self._edit():
            self._doc["claims"].append(row)
        return self

    def _fact_value(self, pointer: str) -> Any:
        parts = pointer.split("/")
        if len(parts) != 4 or parts[0] or parts[1] not in {"objects", "relations", "evidence"}:
            raise ValueError(f"Expected /<facts-section>/<escaped-id>/<field>: {pointer}")
        if any(re.search(r"~(?![01])", part) for part in parts[1:]):
            raise ValueError(f"Invalid JSON Pointer escaping: {pointer}")
        section, identifier, field = parts[1], _unesc(parts[2]), _unesc(parts[3])
        row = next((item for item in self._doc[section] if item["id"] == identifier), None)
        if row is None or field not in row:
            raise KeyError(f"Unknown fact path: {pointer}")
        value = row[field]
        if isinstance(value, Mapping) and "value" in value:
            value = value["value"]
        if value is None:
            raise ValueError(f"Fact path has no computed value: {pointer}")
        return value

    def adopt_program(
        self, program: str | Sequence[str], *, outputs: str | Sequence[str], fields: Iterable[str],
        inputs: Iterable[str] | None = None, scripts: Iterable[str] | None = None,
        archive: str = "scripts", lock: str = "sandbox", identifier: str | None = None,
    ) -> str:
        if isinstance(program, str):
            argv = ["python", _text(program, "program")]
        elif isinstance(program, Sequence) and not isinstance(program, (bytes, bytearray)):
            argv = _texts(program, "program")
        else:
            raise TypeError("program must be a relative .py path or argv sequence")
        if len(argv) < 2 or argv[0] != "python" or not _WORKSPACE_PY.fullmatch(argv[1]):
            raise ValueError("Program argv must start with python and a workspace-relative .py path")
        output_values = [outputs] if isinstance(outputs, str) else list(outputs)
        if (len(output_values) != 1 or not isinstance(output_values[0], str)
                or not _OUTPUT_JSON.fullmatch(output_values[0]) or output_values[0] == "facts.json"):
            raise ValueError("outputs must identify one root-level JSON file other than facts.json")
        paths = list(fields.keys()) if isinstance(fields, Mapping) else list(fields)
        if not paths or len(paths) != len(set(paths)):
            raise ValueError("fields must contain unique fact paths")
        for pointer in paths:
            self._fact_value(_text(pointer, "field path"))
        if inputs is None:
            if self._inventory is None:
                raise ValueError("inputs are required when the draft was not created with facts.new(inventory)")
            input_values = list(self._inventory["files"])
        else:
            input_values = _texts(inputs, "inputs")
        script_values = list(scripts) if scripts is not None else list(self._doc.get("scripts") or [])
        script_values.extend([argv[1]])
        script_values = list(dict.fromkeys(_texts(script_values, "scripts")))
        if any(not _WORKSPACE_PY.fullmatch(script) for script in script_values):
            raise ValueError("scripts must contain workspace-relative .py paths")
        row: dict[str, Any] = {
            "id": identifier or _stable_id("calc", {"argv": argv, "outputs": output_values, "fields": paths}),
            "source": "program", "archive": _text(archive, "archive"), "argv": argv,
            "lock": _text(lock, "lock"), "inputs": input_values, "outputs": output_values,
            "fact_paths": paths,
        }
        row["id"] = _text(row["id"], "identifier")
        with self._edit():
            self._add_record("computations", row)
            self._doc["scripts"] = script_values
        return row["id"]

    def copy(self):
        return FactsDraft(self._doc, _inventory=self._inventory)

    def to_dict(self):
        return deepcopy(self._doc)

    def save(self, path: str | os.PathLike[str]) -> Path:
        from pv_topology.workspace.io import write_json_atomic

        target = Path(path)
        write_json_atomic(target, self._doc)
        return target

    def relation(self, key: str, *, kind: str | None = None) -> RelationDraft:
        key = _text(key, "key")
        if kind is not None:
            kind = _text(kind, "kind")
            if kind not in RELATION_TARGETS:
                raise ValueError(f"Unknown relation kind: {kind}")
        matches = [
            row for row in self._doc["relations"]
            if row["id"] == key and (kind is None or row["kind"] == kind)
        ]
        if not matches:
            matches = [
                row for row in self._doc["relations"]
                if row["subject"] == key and (kind is None or row["kind"] == kind)
            ]
        if not matches:
            objects = [
                row for row in self._doc["objects"]
                if row["kind"] == "string" and key in {row.get("original_code"), row.get("inferred_code")}
            ]
            if len(objects) == 1:
                matches = [
                    row for row in self._doc["relations"]
                    if row["subject"] == objects[0]["id"] and (kind is None or row["kind"] == kind)
                ]
        if len(matches) != 1:
            raise KeyError(key) if not matches else ValueError(f"Ambiguous relation reference: {key}")
        return RelationDraft(self, matches[0]["id"])

    def series(self, key: str) -> SeriesDraft:
        matches = [
            row for row in self._doc["relations"] if row["kind"] == "series" and key in {row["id"], row["subject"]}
        ]
        if not matches:
            objects = [
                row for row in self._doc["objects"] if row["kind"] == "string" and row.get("original_code") == key
            ]
            if len(objects) == 1:
                matches = [
                    row
                    for row in self._doc["relations"]
                    if row["kind"] == "series" and row["subject"] == objects[0]["id"]
                ]
        if len(matches) != 1:
            raise (KeyError(key) if not matches else ValueError(f"Ambiguous series reference: {key}"))
        return SeriesDraft(self, matches[0]["id"])


def new(inventory: Any) -> FactsDraft:
    """Create an empty current facts draft bound to an original drawing inventory."""
    meta = _inventory_meta(inventory)
    doc = {
        "schema": _DRAFT_SCHEMA,
        "inventory_id": meta["id"],
        "parent": None,
        **{section: [] for section in _SECTIONS},
    }
    return FactsDraft(doc, _inventory=meta)


def _as_doc(value):
    return (
        value._data_copy()
        if isinstance(value, FactsDraft)
        else _valid(value)
        if isinstance(value, Mapping)
        else load(value)._data_copy()
    )


def load(source):
    if isinstance(source, FactsDraft):
        return source.copy()
    if isinstance(source, Mapping):
        return FactsDraft(source)
    if isinstance(source, bytes):
        return FactsDraft(json.loads(source))
    if isinstance(source, (str, os.PathLike)):
        text = os.fspath(source)
        return FactsDraft(
            json.loads(text)
            if isinstance(text, str) and text.lstrip().startswith(("{", "["))
            else json.loads(Path(text).read_text())
        )
    raise TypeError(f"Unsupported facts source: {type(source).__name__}")


def replace_order(draft, series, sequence, *, refs=None, basis=None, method=None, edges=None):
    target = draft if isinstance(draft, FactsDraft) else load(draft)
    target.series(series).replace_order(sequence, refs=refs, basis=basis, method=method, edges=edges)
    return target


def replace_membership(draft, series, members, *, refs=None, basis=None, method=None):
    target = draft if isinstance(draft, FactsDraft) else load(draft)
    target.series(series).replace_membership(members, refs=refs, basis=basis, method=method)
    return target
