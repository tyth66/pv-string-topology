"""Job-backed device association orchestration for published drawing snapshots."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any


DeviceFetcher = Callable[[str, str], dict[str, Any]]


class DeviceProviderUnavailable(RuntimeError):
    """No server-side device provider has been configured for this deployment."""


class DeviceAuthorizationError(PermissionError):
    """The authenticated owner is not authorized to read this plant's devices."""


class AssociationIdempotencyConflict(RuntimeError):
    """An idempotency key was reused with a different request digest."""


class AssociationInputError(ValueError):
    """The drawing or association contract is not usable for publication."""


def canonical_plant_id(value: str) -> str:
    text = value.strip()
    if text.isascii() and text.isdigit():
        return str(int(text))
    return text


def fetch_devices(owner: str, plant_id: str) -> dict[str, Any]:
    """Server-side device boundary; deployments inject an authorized implementation."""
    raise DeviceProviderUnavailable(
        "Association device provider is not configured; inject fetch_devices(owner, plant_id)"
    )


@dataclass(frozen=True)
class AssociationInvestigationContext:
    owner: str
    plant_id: str
    run_id: str
    drawing_job_id: str
    drawing_version: str
    snapshot: Any
    devices: Any
    component_ids: Mapping[str, str]
    mapping: Mapping[str, Any]
    original_files: Mapping[str, bytes]


AssociationInvestigator = Callable[
    [AssociationInvestigationContext], Mapping[str, Any] | None
]


def associate_mapping(
    snapshot: Any,
    devices: Any,
    *,
    drawing_version: str,
    component_ids: Mapping[str, str] | None = None,
    observations: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    from pv_topology.contracts.association import associate

    return associate(
        snapshot,
        devices,
        drawing_version=drawing_version,
        component_ids=dict(component_ids) if component_ids is not None else None,
        observations=dict(observations) if observations is not None else None,
    )


def read_device_snapshot(payload: Mapping[str, Any], plant_id: str) -> Any:
    from pv_topology.contracts.device_snapshot import read_devices

    return read_devices(dict(payload), plant_id)


def validate_mapping_contract(mapping: Mapping[str, Any], snapshot: Any, devices: Any) -> None:
    from pv_topology.contracts.association import validate_mapping

    validate_mapping(dict(mapping), snapshot, devices)


def project_mapping(mapping: Mapping[str, Any], snapshot: Any, devices: Any) -> dict[str, Any]:
    from pv_topology.contracts.association import project

    return project(dict(mapping), snapshot, devices)


def lookup_module_mapping(
    mapping: Mapping[str, Any], snapshot: Any, module_uid: str
) -> dict[str, Any]:
    from pv_topology.contracts.association import lookup_module

    return lookup_module(dict(mapping), snapshot, module_uid)


def bind_components(
    repository: Any,
    owner: str,
    plant_id: str,
    drawing_version: str,
    snapshot: Any,
) -> dict[str, str]:
    from pv_service.components import ComponentRegistry

    bindings = ComponentRegistry(repository.engine).bind(
        owner, plant_id, drawing_version, snapshot
    )
    if not isinstance(bindings, Mapping):
        raise AssociationInputError("Component registry returned invalid bindings")
    return {str(module_uid): str(component_id) for module_uid, component_id in bindings.items()}


def get_component(repository: Any, owner: str, plant_id: str, component_id: str) -> dict[str, Any] | None:
    from pv_service.components import ComponentRegistry

    return ComponentRegistry(repository.engine).get(owner, plant_id, component_id)


def _published_index(job: Mapping[str, Any], drawing_job_id: str) -> dict[str, Any]:
    status = job.get("status")
    index = job.get("index")
    if status not in {"completed", "completed_with_unresolved"} or not isinstance(index, Mapping):
        raise AssociationInputError(f"Drawing job {drawing_job_id} has no published snapshot")
    if index.get("schema_version") != "2.0" or not isinstance(index.get("version"), str):
        raise AssociationInputError(f"Drawing job {drawing_job_id} has an invalid publication index")
    return dict(index)


def _check_owner(lease: Any) -> None:
    if lease is not None:
        lease.ensure_owned()


def _fail(
    repository: Any,
    run_id: str,
    attempt: str,
    lease: Any,
    *,
    status: str = "failed",
    error: str,
    drawing_job_id: str,
    extra: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    _check_owner(lease)
    progress = {
        "phase": status,
        "drawing_job_id": drawing_job_id,
        "error": error,
        **(dict(extra) if extra else {}),
    }
    repository.finish_association(run_id, attempt, status, progress)
    return {"job_id": run_id, "status": status, "error": error}


def run_association(
    run_id: str,
    attempt: str,
    *,
    repository: Any,
    storage: Any,
    job: Mapping[str, Any] | None = None,
    lease: Any = None,
    fetch_provider: DeviceFetcher | None = None,
    investigator: AssociationInvestigator | None = None,
) -> dict[str, Any]:
    """Advance one association run using an already-published drawing snapshot."""
    current = dict(job) if job is not None else repository.get(run_id)
    if current is None:
        raise AssociationInputError("Association run was not found")
    inputs = current.get("inputs")
    if not isinstance(inputs, Mapping) or inputs.get("kind") != "association":
        raise AssociationInputError("Association run inputs are invalid")
    owner = str(current["owner"])
    plant_id = inputs.get("plant_id")
    drawing_job_id = inputs.get("drawing_job_id")
    if not isinstance(plant_id, str) or not plant_id or not isinstance(drawing_job_id, str) or not drawing_job_id:
        raise AssociationInputError("Association run is missing plant_id or drawing_job_id")
    plant_id = canonical_plant_id(plant_id)

    drawing_job = repository.get(drawing_job_id, owner=owner)
    if drawing_job is None:
        return _fail(
            repository, run_id, attempt, lease,
            error="Drawing job was not found for this owner",
            drawing_job_id=drawing_job_id,
        )
    drawing_status = drawing_job.get("status")
    if drawing_status not in {"completed", "completed_with_unresolved"}:
        if drawing_status in {"incomplete", "failed", "cancelled"}:
            terminal = "incomplete" if drawing_status == "incomplete" else "failed"
            return _fail(
                repository, run_id, attempt, lease,
                status=terminal,
                error=f"Drawing job ended with status {drawing_status}",
                drawing_job_id=drawing_job_id,
            )
        _check_owner(lease)
        repository.progress(run_id, attempt, "waiting_inputs", {
            "phase": "waiting_inputs",
            "drawing_job_id": drawing_job_id,
            "drawing_status": drawing_status,
        })
        return {"job_id": run_id, "status": "waiting_inputs"}

    try:
        drawing_index = _published_index(drawing_job, drawing_job_id)
        drawing_version = str(drawing_index["version"])
    except AssociationInputError as error:
        return _fail(
            repository, run_id, attempt, lease,
            error=str(error), drawing_job_id=drawing_job_id,
        )

    _check_owner(lease)
    repository.progress(run_id, attempt, "running", {
        "phase": "loading_inputs",
        "drawing_job_id": drawing_job_id,
        "drawing_version": drawing_version,
    })

    snapshot = storage.published_snapshot(drawing_job_id, drawing_index)
    device_payload = repository.get_association_devices(run_id, owner=owner)
    if device_payload is None:
        provider = fetch_provider or fetch_devices
        try:
            fetched = provider(owner, plant_id)
        except DeviceProviderUnavailable as error:
            return _fail(
                repository, run_id, attempt, lease,
                error=str(error), drawing_job_id=drawing_job_id,
                extra={"drawing_version": drawing_version},
            )
        except PermissionError as error:
            return _fail(
                repository, run_id, attempt, lease,
                error=str(error) or "Plant device access is not authorized",
                drawing_job_id=drawing_job_id,
                extra={"drawing_version": drawing_version},
            )
        if not isinstance(fetched, Mapping):
            raise AssociationInputError("Device provider did not return a JSON object")
        device_payload = repository.freeze_association_devices(run_id, attempt, dict(fetched))
        if device_payload is None:
            latest = repository.get(run_id)
            return {"job_id": run_id, "status": latest["status"] if latest else "cancelled"}

    devices = read_device_snapshot(device_payload, plant_id)
    component_ids = bind_components(
        repository, owner, plant_id, drawing_version, snapshot
    )
    def solve(observations: Mapping[str, Any] | None = None) -> dict[str, Any]:
        candidate = associate_mapping(
            snapshot,
            devices,
            drawing_version=drawing_version,
            component_ids=component_ids,
            observations=observations,
        )
        validate_mapping_contract(candidate, snapshot, devices)
        return candidate

    mapping = solve()

    if investigator is not None:
        from pv_agent.association_review import ReviewIncomplete

        original_files = storage.original_inputs(drawing_job_id)
        context = AssociationInvestigationContext(
            owner=owner,
            plant_id=plant_id,
            run_id=run_id,
            drawing_job_id=drawing_job_id,
            drawing_version=drawing_version,
            snapshot=snapshot,
            devices=devices,
            component_ids=dict(component_ids),
            mapping=dict(mapping),
            original_files=original_files,
        )
        try:
            observations = investigator(context)
        except ReviewIncomplete as error:
            return _fail(repository, run_id, attempt, lease, status="incomplete", error=str(error),
                         drawing_job_id=drawing_job_id, extra={"drawing_version": drawing_version})
        if observations is not None:
            if not isinstance(observations, Mapping):
                raise AssociationInputError("Association investigator must return a mapping or None")
            mapping = solve(observations)

    if not isinstance(mapping, Mapping):
        raise AssociationInputError("Association contract did not return a mapping object")
    mapping_id = mapping["mapping_id"]
    device_version = mapping["device_version"]
    mapping_status = mapping.get("status")
    if mapping_status not in {"completed", "completed_with_unresolved"}:
        raise AssociationInputError(f"Association contract returned unsupported status {mapping_status!r}")
    if mapping.get("plant_id") != plant_id or mapping.get("drawing_version") != drawing_version:
        raise AssociationInputError("Association contract returned versions for another plant or drawing")

    issues = mapping.get("issues", [])
    result_index = {
        "schema_version": "association-1",
        "mapping_id": mapping_id,
        "status": mapping_status,
        "drawing_version": drawing_version,
        "device_version": device_version,
    }
    progress = {
        "phase": "completed",
        "drawing_job_id": drawing_job_id,
        "drawing_version": drawing_version,
        "device_version": device_version,
        "mapping_id": mapping_id,
        "issues": issues,
    }
    record = {
        "mapping_id": mapping_id,
        "owner": owner,
        "plant_id": plant_id,
        "drawing_job_id": drawing_job_id,
        "drawing_version": drawing_version,
        "device_version": device_version,
        "drawing_index": drawing_index,
        "device_payload": dict(device_payload),
        "component_ids": component_ids,
        "payload": dict(mapping),
    }
    _check_owner(lease)
    accepted = repository.finish_association(
        run_id,
        attempt,
        str(mapping_status),
        progress,
        mapping=record,
        index=result_index,
    )
    if not accepted:
        latest = repository.get(run_id)
        return {"job_id": run_id, "status": latest["status"] if latest else "cancelled"}
    return {
        "job_id": run_id,
        "status": mapping_status,
        "mapping_id": mapping_id,
        "drawing_version": drawing_version,
        "device_version": device_version,
    }


__all__ = [
    "AssociationInputError",
    "AssociationIdempotencyConflict",
    "AssociationInvestigationContext",
    "AssociationInvestigator",
    "DeviceAuthorizationError",
    "DeviceFetcher",
    "DeviceProviderUnavailable",
    "associate_mapping",
    "bind_components",
    "canonical_plant_id",
    "fetch_devices",
    "get_component",
    "lookup_module_mapping",
    "project_mapping",
    "read_device_snapshot",
    "run_association",
    "validate_mapping_contract",
]
