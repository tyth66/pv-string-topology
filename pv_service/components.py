"""Stable station component identities and append-only source bindings."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import math
import threading
from typing import Any
from uuid import uuid4

from sqlalchemy import JSON, DateTime, ForeignKeyConstraint, Index, Integer, String, UniqueConstraint, select
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, load_only, mapped_column

from pv_topology.contracts.snapshot import StationSnapshot


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _iso(value: datetime) -> str:
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.isoformat()


def _encode(value: Any) -> bytes:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False,
    ).encode()


def _json_value(value: Any) -> Any:
    return json.loads(_encode(value))


def _required_text(value: str, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} must be non-empty text")
    return value


class _RegistryBase(DeclarativeBase):
    pass


class Component(_RegistryBase):
    __tablename__ = "station_components"

    owner: Mapped[str] = mapped_column(String(128), primary_key=True)
    plant_id: Mapped[str] = mapped_column(String(255), primary_key=True)
    component_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, nullable=False)


class ComponentGeometry(_RegistryBase):
    __tablename__ = "station_component_geometry"

    owner: Mapped[str] = mapped_column(String(128), primary_key=True)
    plant_id: Mapped[str] = mapped_column(String(255), primary_key=True)
    identity_key: Mapped[str] = mapped_column(String(64), primary_key=True)
    component_id: Mapped[str] = mapped_column(String(64), nullable=False)
    source_digest: Mapped[str] = mapped_column(String(64), nullable=False)
    unit_key: Mapped[str] = mapped_column(String(255), nullable=False)
    geometry_digest: Mapped[str] = mapped_column(String(64), nullable=False)

    __table_args__ = (
        ForeignKeyConstraint(
            ["owner", "plant_id", "component_id"],
            ["station_components.owner", "station_components.plant_id", "station_components.component_id"],
            name="fk_station_component_geometry_component",
        ),
        Index("ix_station_component_geometry_component", "owner", "plant_id", "component_id"),
    )


class ComponentBinding(_RegistryBase):
    __tablename__ = "station_component_bindings"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    owner: Mapped[str] = mapped_column(String(128), nullable=False)
    plant_id: Mapped[str] = mapped_column(String(255), nullable=False)
    component_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    locator_key: Mapped[str] = mapped_column(String(64), nullable=False)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    version: Mapped[str] = mapped_column(String(255), nullable=False)
    reference_id: Mapped[str] = mapped_column(String(255), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    basis: Mapped[str] = mapped_column(String(64), nullable=False)
    reason: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    source_digest: Mapped[str | None] = mapped_column(String(64), nullable=True)
    unit_uid: Mapped[str | None] = mapped_column(String(255), nullable=True)
    unit_key: Mapped[str | None] = mapped_column(String(255), nullable=True)
    frame_uid: Mapped[str | None] = mapped_column(String(255), nullable=True)
    geometry_digest: Mapped[str | None] = mapped_column(String(64), nullable=True)
    geometry: Mapped[list[list[float]] | None] = mapped_column(JSON, nullable=True)
    evidence: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    candidates: Mapped[list[str]] = mapped_column(JSON, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, nullable=False)

    __table_args__ = (
        UniqueConstraint("owner", "plant_id", "locator_key", name="uq_station_component_binding_locator"),
        Index("ix_station_component_binding_component", "owner", "plant_id", "component_id"),
        ForeignKeyConstraint(
            ["owner", "plant_id", "component_id"],
            ["station_components.owner", "station_components.plant_id", "station_components.component_id"],
            name="fk_station_component_binding_component",
        ),
    )


@dataclass(frozen=True)
class _ModuleRecord:
    uid: str
    geometry: list[list[float]]
    geometry_digest: str
    frame_uid: str
    source_digest: str | None
    unit_uid: str | None
    unit_key: str | None
    page_key: str | None
    identity_keys: tuple[str, ...]
    evidence_uids: tuple[str, ...]


@dataclass
class _CrossLinks:
    pairs: set[tuple[str, str]]
    aliases: dict[str, set[str]]
    references: dict[str, set[str]]


def _polygon(module: Mapping[str, Any]) -> tuple[str, list[list[float]]]:
    geometry = module.get("geometry")
    if not isinstance(geometry, Mapping):
        raise ValueError("Station module geometry is required")
    frame_uid = geometry.get("coordinate_frame_uid")
    if not isinstance(frame_uid, str) or not frame_uid:
        raise ValueError("Station module coordinate frame is required")
    raw_points = geometry.get("polygon")
    if not isinstance(raw_points, list):
        raise ValueError("Station module polygon is required")
    points: list[list[float]] = []
    for point in raw_points:
        if not isinstance(point, (list, tuple)) or len(point) != 2:
            raise ValueError("Station module polygon points must be coordinate pairs")
        coordinates: list[float] = []
        for number in point:
            if isinstance(number, bool) or not isinstance(number, (int, float)):
                raise ValueError("Station module polygon coordinates must be finite numbers")
            value = float(number)
            if not math.isfinite(value):
                raise ValueError("Station module polygon coordinates must be finite numbers")
            coordinates.append(0.0 if value == 0 else value)
        points.append(coordinates)
    if len(points) > 1 and points[0] == points[-1]:
        points.pop()
    if len(points) < 3:
        raise ValueError("Station module polygon requires at least three points")
    return frame_uid, points


def _unit_key(unit: Mapping[str, Any]) -> str | None:
    kind = unit.get("kind")
    if isinstance(kind, str) and kind:
        return _encode([kind, unit.get("page"), unit.get("layout")]).decode()
    uid = unit.get("uid")
    return uid if isinstance(uid, str) and uid else None


def _complete_unit_key(unit: Mapping[str, Any]) -> str | None:
    kind = unit.get("kind")
    if kind == "pdf_page":
        page = unit.get("page")
        if type(page) is not int or page < 1:
            return None
    elif kind in {"cad_model", "cad_layout", "layout"}:
        layout = unit.get("layout")
        if not isinstance(layout, str) or not layout.strip():
            return None
    else:
        return None
    return _unit_key(unit)


def _complete_stored_unit_key(unit_key: str) -> bool:
    try:
        value = json.loads(unit_key)
    except (TypeError, ValueError):
        return False
    if not isinstance(value, list) or len(value) != 3:
        return False
    kind, page, layout = value
    return _complete_unit_key(dict(kind=kind, page=page, layout=layout)) is not None


def _identity_key(source_digest: str, unit_key: str, geometry_digest: str) -> str:
    return hashlib.sha256(_encode(["source-geometry", source_digest, unit_key, geometry_digest])).hexdigest()


def _locator_key(kind: str, version: str, reference_id: str) -> str:
    return hashlib.sha256(_encode([kind, version, reference_id])).hexdigest()


def _canonical_polygon(geometry: list[list[float]]) -> tuple[tuple[float, float], ...]:
    points = tuple(
        (0.0 if float(point[0]) == 0 else float(point[0]), 0.0 if float(point[1]) == 0 else float(point[1]))
        for point in geometry
    )
    variants: list[tuple[tuple[float, float], ...]] = []
    for ordered in (points, tuple(reversed(points))):
        variants.extend(ordered[index:] + ordered[:index] for index in range(len(ordered)))
    return min(variants)


def _canonical_geometry_digest(geometry: list[list[float]]) -> str:
    return hashlib.sha256(_encode(_canonical_polygon(geometry))).hexdigest()


def _page_signature(source_digest: str, unit_key: str, geometries: list[list[list[float]]]) -> str:
    canonical = sorted(_canonical_polygon(geometry) for geometry in geometries)
    # One polygon alone is only identifiable in the exact same source.
    return hashlib.sha256(_encode([source_digest if len(canonical) == 1 else None, unit_key, canonical])).hexdigest()


def _module_records(snapshot: StationSnapshot) -> list[_ModuleRecord]:
    topology = snapshot.topology
    evidence_body = snapshot.evidence
    modules = topology.get("modules", [])
    if not isinstance(modules, list):
        raise ValueError("Station modules must be a list")
    units = {
        row["uid"]: row for row in evidence_body.get("units", [])
        if isinstance(row, Mapping) and isinstance(row.get("uid"), str)
    }
    sources = {
        row["uid"]: row for row in evidence_body.get("sources", [])
        if isinstance(row, Mapping) and isinstance(row.get("uid"), str)
    }
    evidence = {
        row["uid"]: row for row in evidence_body.get("evidence", [])
        if isinstance(row, Mapping) and isinstance(row.get("uid"), str)
    }
    records: list[_ModuleRecord] = []
    seen: set[str] = set()
    for module in sorted(modules, key=lambda row: str(row.get("uid", "")) if isinstance(row, Mapping) else ""):
        if not isinstance(module, Mapping):
            raise ValueError("Station module must be an object")
        module_uid = module.get("uid")
        if not isinstance(module_uid, str) or not module_uid:
            raise ValueError("Station module UID is required")
        if module_uid in seen:
            raise ValueError(f"Repeated station module UID: {module_uid}")
        seen.add(module_uid)
        frame_uid, geometry = _polygon(module)
        geometry_digest = hashlib.sha256(_encode(geometry)).hexdigest()
        raw_evidence_uids = module.get("evidence_uids", [])
        if not isinstance(raw_evidence_uids, list) or any(
            not isinstance(item, str) or not item for item in raw_evidence_uids
        ):
            raise ValueError("Station module evidence_uids must be non-empty strings")
        evidence_uids = tuple(sorted(set(raw_evidence_uids)))
        locators: dict[tuple[str, str], set[str]] = defaultdict(set)
        for evidence_uid in evidence_uids:
            record = evidence.get(evidence_uid)
            if record is None or record.get("coordinate_frame_uid") != frame_uid:
                continue
            unit_uid = record.get("unit_uid")
            if not isinstance(unit_uid, str) or not unit_uid:
                continue
            unit = units.get(unit_uid)
            if unit is None or unit.get("frame_uid") != frame_uid:
                continue
            source = sources.get(unit.get("source_uid"))
            digest = source.get("sha256") if isinstance(source, Mapping) else None
            unit_key = _unit_key(unit)
            if not isinstance(digest, str) or not digest or unit_key is None:
                continue
            locators[digest, unit_key].add(unit_uid)
        ordered_locators = sorted(locators)
        unit_uid = min(locators[ordered_locators[0]]) if ordered_locators else None
        unit_key = ordered_locators[0][1] if ordered_locators else None
        source_digest = ordered_locators[0][0] if ordered_locators else None
        page_key = None
        if len(ordered_locators) == 1 and unit_uid is not None:
            unit = units.get(unit_uid)
            if unit is not None and _complete_unit_key(unit) == unit_key:
                page_key = unit_key
        identity_keys = tuple(
            _identity_key(digest, locator_unit, geometry_digest)
            for digest, locator_unit in ordered_locators
        )
        records.append(_ModuleRecord(
            uid=module_uid,
            geometry=geometry,
            geometry_digest=geometry_digest,
            frame_uid=frame_uid,
            source_digest=source_digest,
            unit_uid=unit_uid,
            unit_key=unit_key,
            page_key=page_key,
            identity_keys=identity_keys,
            evidence_uids=evidence_uids,
        ))
    return records


def _verified_cross_links(snapshot: StationSnapshot, module_uids: set[str]) -> _CrossLinks:
    topology = snapshot.topology
    links = _CrossLinks(pairs=set(), aliases=defaultdict(set), references=defaultdict(set))

    def record(left: Any, right: Any, reference: Any = None) -> None:
        if not isinstance(left, str) or not isinstance(right, str) or not left or not right or left == right:
            return
        left_current = left in module_uids
        right_current = right in module_uids
        if left_current and right_current:
            pair = (left, right) if left < right else (right, left)
            links.pairs.add(pair)
            if isinstance(reference, str) and reference:
                links.references[left].add(reference)
                links.references[right].add(reference)
        elif left_current:
            links.aliases[left].add(right)
            if isinstance(reference, str) and reference:
                links.references[left].add(reference)
        elif right_current:
            links.aliases[right].add(left)
            if isinstance(reference, str) and reference:
                links.references[right].add(reference)

    for registration in topology.get("cross_file_registrations", []):
        if not isinstance(registration, Mapping):
            continue
        if registration.get("status") != "confirmed" or registration.get("judgment") != "matched":
            continue
        if registration.get("evidence_class") not in (None, "direct"):
            continue
        left = registration.get("left")
        right = registration.get("right")
        if isinstance(left, Mapping) and isinstance(right, Mapping):
            record(left.get("object_uid"), right.get("object_uid"), registration.get("uid"))

    registry = topology.get("station_entity_registry")
    if isinstance(registry, Mapping):
        for entity in registry.get("entities", []):
            if not isinstance(entity, Mapping) or entity.get("entity_kind") != "module":
                continue
            if entity.get("evidence_class") != "direct":
                continue
            entity_uid = entity.get("uid")
            sources: list[str] = []
            for row in entity.get("sources", []):
                if not isinstance(row, Mapping):
                    continue
                source_uid = row.get("object_uid")
                if isinstance(source_uid, str) and source_uid:
                    sources.append(source_uid)
            if entity.get("identity_status") == "merged":
                participants = sorted({uid for uid in [entity_uid, *sources] if isinstance(uid, str) and uid})
                current = [uid for uid in participants if uid in module_uids]
                if current:
                    anchor = current[0]
                    for other in current[1:]:
                        record(anchor, other, entity_uid)
                    for source_uid in participants:
                        if source_uid not in module_uids:
                            record(anchor, source_uid, entity_uid)
            elif isinstance(entity_uid, str) and entity_uid in module_uids:
                for source_uid in sources:
                    if source_uid not in module_uids:
                        links.aliases[entity_uid].add(source_uid)

        candidates = {
            row.get("uid"): row for row in registry.get("candidate_graph", {}).get("candidates", [])
            if isinstance(row, Mapping) and isinstance(row.get("uid"), str)
        }
        for decision in registry.get("decisions", []):
            if not isinstance(decision, Mapping):
                continue
            if decision.get("status") != "confirmed" or decision.get("judgment") != "matched":
                continue
            if decision.get("evidence_class") != "direct":
                continue
            candidate = candidates.get(decision.get("candidate_id"))
            if not isinstance(candidate, Mapping):
                continue
            left = candidate.get("left")
            right = candidate.get("right")
            if isinstance(left, Mapping) and isinstance(right, Mapping):
                record(left.get("object_uid"), right.get("object_uid"), candidate.get("uid"))
    return links


def _groups(records: list[_ModuleRecord], cross_links: _CrossLinks) -> list[list[_ModuleRecord]]:
    parent = {record.uid: record.uid for record in records}

    def find(value: str) -> str:
        while parent[value] != value:
            parent[value] = parent[parent[value]]
            value = parent[value]
        return value

    def union(left: str, right: str) -> None:
        left_root, right_root = find(left), find(right)
        if left_root != right_root:
            parent[max(left_root, right_root)] = min(left_root, right_root)

    by_identity: dict[str, str] = {}
    for record in records:
        if len(record.identity_keys) != 1:
            continue
        key = record.identity_keys[0]
        if key in by_identity:
            union(by_identity[key], record.uid)
        else:
            by_identity[key] = record.uid
    for left, right in sorted(cross_links.pairs):
        if left in parent and right in parent:
            union(left, right)
    grouped: dict[str, list[_ModuleRecord]] = defaultdict(list)
    for record in records:
        grouped[find(record.uid)].append(record)
    return [sorted(grouped[key], key=lambda row: row.uid) for key in sorted(grouped)]


def _historical_source_pages(
    session: Session,
    owner: str,
    plant_id: str,
) -> dict[str, list[dict[str, str]]]:
    rows = session.scalars(
        select(ComponentBinding).options(load_only(
            ComponentBinding.version, ComponentBinding.source_digest, ComponentBinding.unit_key,
            ComponentBinding.geometry, ComponentBinding.component_id,
        )).where(
            ComponentBinding.owner == owner,
            ComponentBinding.plant_id == plant_id,
            ComponentBinding.kind == "drawing",
        )
    )
    incomplete_versions: set[str] = set()
    incomplete_sources: set[tuple[str, str]] = set()
    grouped: dict[tuple[str, str, str], list[ComponentBinding]] = defaultdict(list)
    for row in rows:
        if (
            row.source_digest is None
            or row.unit_key is None
            or row.geometry is None
            or not _complete_stored_unit_key(row.unit_key)
        ):
            if row.source_digest is None:
                incomplete_versions.add(row.version)
            else:
                incomplete_sources.add((row.version, row.source_digest))
            continue
        grouped[(row.version, row.source_digest, row.unit_key)].append(row)

    pages: dict[str, list[dict[str, str]]] = defaultdict(list)
    for (version, source_digest, unit_key), page_rows in grouped.items():
        if version in incomplete_versions or (version, source_digest) in incomplete_sources:
            continue
        if any(row.component_id is None for row in page_rows):
            continue
        by_geometry: dict[str, str] = {}
        component_ids: set[str] = set()
        for row in page_rows:
            geometry_digest = _canonical_geometry_digest(row.geometry)
            if geometry_digest in by_geometry or row.component_id in component_ids:
                break
            by_geometry[geometry_digest] = row.component_id
            component_ids.add(row.component_id)
        else:
            signature = _page_signature(source_digest, unit_key, [row.geometry for row in page_rows])
            pages[signature].append(by_geometry)
    return pages


def _reexport_matches(
    records: list[_ModuleRecord],
    historical_pages: dict[str, list[dict[str, str]]],
) -> tuple[dict[str, str], dict[str, set[str]]]:
    matched: dict[str, str] = {}
    ambiguous: dict[str, set[str]] = {}
    if any(record.source_digest is None for record in records):
        return matched, ambiguous

    current_pages: dict[tuple[str, str], list[_ModuleRecord]] = defaultdict(list)
    incomplete = {r.source_digest for r in records if r.page_key is None}
    for record in records:
        if record.source_digest not in incomplete:
            current_pages[record.source_digest or "", record.page_key or ""].append(record)

    by_signature: dict[str, list[tuple[list[_ModuleRecord], list[str]]]] = defaultdict(list)
    for (source_digest, unit_key), page_records in current_pages.items():
        geometry_digests = [_canonical_geometry_digest(record.geometry) for record in page_records]
        if len(set(geometry_digests)) != len(geometry_digests):
            continue
        signature = _page_signature(source_digest, unit_key, [record.geometry for record in page_records])
        by_signature[signature].append((page_records, geometry_digests))

    for signature, current_entries in by_signature.items():
        historical = historical_pages.get(signature, [])
        if not historical:
            continue
        unique_mappings = {
            tuple(sorted(mapping.items())): mapping
            for mapping in historical
        }
        if len(current_entries) > 1 or len(unique_mappings) > 1:
            for page_records, geometry_digests in current_entries:
                for record, geometry_digest in zip(page_records, geometry_digests, strict=True):
                    candidates = {
                        mapping[geometry_digest]
                        for mapping in unique_mappings.values()
                        if geometry_digest in mapping
                    }
                    if candidates:
                        ambiguous[record.uid] = candidates
            continue
        mapping = next(iter(unique_mappings.values()))
        for record, geometry_digest in zip(current_entries[0][0], current_entries[0][1], strict=True):
            component_id = mapping.get(geometry_digest)
            if component_id is not None:
                matched[record.uid] = component_id

    by_component: dict[str, list[str]] = defaultdict(list)
    for uid, component_id in matched.items():
        by_component[component_id].append(uid)
    for component_id, uids in by_component.items():
        if len(uids) < 2:
            continue
        for uid in uids:
            del matched[uid]
            ambiguous[uid] = {component_id}
    return matched, ambiguous


def _binding_dict(row: ComponentBinding) -> dict[str, Any]:
    return {
        "kind": row.kind,
        "version": row.version,
        "reference_id": row.reference_id,
        "component_id": row.component_id,
        "status": row.status,
        "basis": row.basis,
        "source_digest": row.source_digest,
        "unit_uid": row.unit_uid,
        "unit_key": row.unit_key,
        "frame_uid": row.frame_uid,
        "geometry_digest": row.geometry_digest,
        "geometry": row.geometry,
        "evidence": _json_value(row.evidence),
        "candidates": list(row.candidates),
        "reason": row.reason,
        "created_at": _iso(row.created_at),
    }


class ComponentRegistry:
    """Plant-scoped stable component identities with append-only provenance history."""

    def __init__(self, engine: Engine) -> None:
        self.engine = engine
        self._lock = threading.RLock()
        _RegistryBase.metadata.create_all(engine)

    def bind(
        self,
        owner: str,
        plant_id: str,
        drawing_version: str,
        snapshot: StationSnapshot,
    ) -> dict[str, str]:
        _required_text(owner, "owner")
        _required_text(plant_id, "plant_id")
        _required_text(drawing_version, "drawing_version")
        if not isinstance(snapshot, StationSnapshot):
            raise TypeError("snapshot must be a StationSnapshot")
        records = _module_records(snapshot)
        cross_links = _verified_cross_links(snapshot, {record.uid for record in records})
        last_error: IntegrityError | None = None
        for _attempt in range(3):
            try:
                with self._lock:
                    return self._bind_transaction(owner, plant_id, drawing_version, records, cross_links)
            except IntegrityError as error:
                last_error = error
        if last_error is not None:
            raise last_error
        raise RuntimeError("Component bind did not complete")

    def _bind_transaction(
        self,
        owner: str,
        plant_id: str,
        drawing_version: str,
        records: list[_ModuleRecord],
        cross_links: _CrossLinks,
    ) -> dict[str, str]:
        expected = {
            record.uid: {
                "source_digest": record.source_digest,
                "unit_uid": record.unit_uid,
                "unit_key": record.unit_key,
                "frame_uid": record.frame_uid,
                "geometry_digest": record.geometry_digest,
                "geometry": record.geometry,
                "evidence": {
                    "evidence_uids": list(record.evidence_uids),
                    "cross_link_uids": sorted(cross_links.references.get(record.uid, set())),
                },
            }
            for record in records
        }
        with Session(self.engine) as session:
            with session.begin():
                existing = list(session.scalars(
                    select(ComponentBinding).where(
                        ComponentBinding.owner == owner,
                        ComponentBinding.plant_id == plant_id,
                        ComponentBinding.kind == "drawing",
                        ComponentBinding.version == drawing_version,
                    )
                ))
                if existing:
                    stored = {
                        row.reference_id: {
                            "source_digest": row.source_digest,
                            "unit_uid": row.unit_uid,
                            "unit_key": row.unit_key,
                            "frame_uid": row.frame_uid,
                            "geometry_digest": row.geometry_digest,
                            "geometry": row.geometry,
                            "evidence": row.evidence,
                        }
                        for row in existing
                    }
                    if stored != expected:
                        raise ValueError(
                            f"Drawing version {drawing_version!r} is already bound to different source geometry"
                        )
                    return {
                        row.reference_id: row.component_id for row in sorted(existing, key=lambda item: item.reference_id)
                        if row.component_id is not None
                    }

                groups = _groups(records, cross_links)
                identity_keys = sorted({
                    key for record in records if len(record.identity_keys) == 1 for key in record.identity_keys
                })
                geometry_matches = {
                    row.identity_key: row.component_id
                    for row in session.scalars(
                        select(ComponentGeometry).where(
                            ComponentGeometry.owner == owner,
                            ComponentGeometry.plant_id == plant_id,
                            ComponentGeometry.identity_key.in_(identity_keys),
                        )
                    )
                } if identity_keys else {}
                reexport_matches, reexport_ambiguous = _reexport_matches(
                    records,
                    _historical_source_pages(session, owner, plant_id),
                )

                alias_refs = sorted({
                    alias for values in cross_links.aliases.values() for alias in values
                })
                alias_components: dict[str, set[str]] = defaultdict(set)
                if alias_refs:
                    rows = session.scalars(
                        select(ComponentBinding).where(
                            ComponentBinding.owner == owner,
                            ComponentBinding.plant_id == plant_id,
                            ComponentBinding.kind == "drawing",
                            ComponentBinding.reference_id.in_(alias_refs),
                            ComponentBinding.component_id.is_not(None),
                        )
                    )
                    for row in rows:
                        if row.component_id is not None:
                            alias_components[row.reference_id].add(row.component_id)

                now = _utcnow()
                resolved: dict[str, str] = {}
                pending_keys: list[tuple[str, str, str, str, str]] = []
                for group in groups:
                    direct_ids = {
                        geometry_matches[key]
                        for record in group for key in record.identity_keys
                        if key in geometry_matches
                    }
                    linked_ids = {
                        component_id
                        for record in group
                        for alias in cross_links.aliases.get(record.uid, set())
                        for component_id in alias_components.get(alias, set())
                    }
                    reexport_ids = {
                        reexport_matches[record.uid]
                        for record in group
                        if record.uid in reexport_matches
                    }
                    reexport_ambiguous_ids = {
                        component_id
                        for record in group
                        for component_id in reexport_ambiguous.get(record.uid, set())
                    }
                    reexport_is_ambiguous = any(record.uid in reexport_ambiguous for record in group)
                    candidate_ids = sorted(
                        direct_ids | linked_ids | reexport_ids | reexport_ambiguous_ids
                    )
                    ambiguous_source = any(len(record.identity_keys) != 1 for record in group if record.source_digest)
                    if (
                        len(candidate_ids) > 1
                        or (reexport_is_ambiguous and not direct_ids and not linked_ids)
                    ):
                        reason = "Multiple existing component identities match the verified source geometry or cross links"
                        component_id = None
                        basis = "unresolved_ambiguous"
                    elif ambiguous_source and not candidate_ids:
                        reason = "Source geometry does not identify one unique source document and unit"
                        component_id = None
                        basis = "unresolved_ambiguous"
                    else:
                        if candidate_ids:
                            component_id = candidate_ids[0]
                            if direct_ids:
                                basis = "source_geometry"
                            elif linked_ids:
                                basis = "verified_cross_link"
                            else:
                                basis = "reexported_source_page"
                        else:
                            component_id = "cmp_" + uuid4().hex
                            basis = "initial_registration"
                            session.add(Component(
                                owner=owner,
                                plant_id=plant_id,
                                component_id=component_id,
                                created_at=now,
                            ))
                        reason = None
                    for record in group:
                        evidence = {
                            "evidence_uids": list(record.evidence_uids),
                            "cross_link_uids": sorted(cross_links.references.get(record.uid, set())),
                        }
                        session.add(ComponentBinding(
                            owner=owner,
                            plant_id=plant_id,
                            component_id=component_id,
                            locator_key=_locator_key("drawing", drawing_version, record.uid),
                            kind="drawing",
                            version=drawing_version,
                            reference_id=record.uid,
                            status="confirmed" if component_id is not None else "unresolved",
                            basis=basis,
                            reason=reason,
                            source_digest=record.source_digest,
                            unit_uid=record.unit_uid,
                            unit_key=record.unit_key,
                            frame_uid=record.frame_uid,
                            geometry_digest=record.geometry_digest,
                            geometry=record.geometry,
                            evidence=evidence,
                            candidates=candidate_ids,
                            created_at=now,
                        ))
                        if component_id is not None:
                            resolved[record.uid] = component_id
                            if len(record.identity_keys) == 1:
                                pending_keys.append((
                                    record.identity_keys[0],
                                    component_id,
                                    record.source_digest or "",
                                    record.unit_key or "",
                                    record.geometry_digest,
                                ))

                for identity_key, component_id, source_digest, unit_key, geometry_digest in pending_keys:
                    if identity_key in geometry_matches:
                        continue
                    session.add(ComponentGeometry(
                        owner=owner,
                        plant_id=plant_id,
                        identity_key=identity_key,
                        component_id=component_id,
                        source_digest=source_digest,
                        unit_key=unit_key,
                        geometry_digest=geometry_digest,
                    ))
                    geometry_matches[identity_key] = component_id
                return dict(sorted(resolved.items()))

    def get(
        self,
        owner: str,
        plant_id: str,
        component_id: str,
    ) -> dict[str, Any] | None:
        _required_text(owner, "owner")
        _required_text(plant_id, "plant_id")
        _required_text(component_id, "component_id")
        with Session(self.engine) as session:
            component = session.get(Component, (owner, plant_id, component_id))
            if component is None:
                return None
            history = session.scalars(
                select(ComponentBinding)
                .where(
                    ComponentBinding.owner == owner,
                    ComponentBinding.plant_id == plant_id,
                    ComponentBinding.component_id == component_id,
                )
                .order_by(ComponentBinding.created_at, ComponentBinding.id)
            )
            return {
                "owner": component.owner,
                "plant_id": component.plant_id,
                "component_id": component.component_id,
                "created_at": _iso(component.created_at),
                "history": [_binding_dict(row) for row in history],
            }

    def link(
        self,
        owner: str,
        plant_id: str,
        component_id: str,
        kind: str,
        version: str,
        reference_id: str,
        evidence: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        _required_text(owner, "owner")
        _required_text(plant_id, "plant_id")
        _required_text(component_id, "component_id")
        if kind not in {"image", "defect"}:
            raise ValueError("kind must be 'image' or 'defect'")
        _required_text(version, "version")
        _required_text(reference_id, "reference_id")
        if evidence is not None and not isinstance(evidence, Mapping):
            raise TypeError("evidence must be a mapping")
        payload = _json_value(dict(evidence or {}))
        locator_key = _locator_key(kind, version, reference_id)
        last_error: IntegrityError | None = None
        for _attempt in range(3):
            try:
                with self._lock, Session(self.engine) as session:
                    with session.begin():
                        if session.get(Component, (owner, plant_id, component_id)) is None:
                            raise ValueError("Unknown station component")
                        existing = session.scalar(
                            select(ComponentBinding).where(
                                ComponentBinding.owner == owner,
                                ComponentBinding.plant_id == plant_id,
                                ComponentBinding.locator_key == locator_key,
                            )
                        )
                        if existing is not None:
                            if existing.component_id != component_id or existing.evidence != payload:
                                raise ValueError("Reference version is already linked immutably to different metadata")
                            return _binding_dict(existing)
                        row = ComponentBinding(
                            owner=owner,
                            plant_id=plant_id,
                            component_id=component_id,
                            locator_key=locator_key,
                            kind=kind,
                            version=version,
                            reference_id=reference_id,
                            status="confirmed",
                            basis="direct_reference",
                            reason=None,
                            source_digest=None,
                            unit_uid=None,
                            unit_key=None,
                            frame_uid=None,
                            geometry_digest=None,
                            geometry=None,
                            evidence=payload,
                            candidates=[],
                            created_at=_utcnow(),
                        )
                        session.add(row)
                        session.flush()
                        return _binding_dict(row)
            except IntegrityError as error:
                last_error = error
        if last_error is not None:
            raise last_error
        raise RuntimeError("Component link did not complete")
