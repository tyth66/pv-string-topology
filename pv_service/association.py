"""Job-backed device association orchestration for published drawing snapshots."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
from typing import Any

from .errors import AttemptLost


DeviceFetcher = Callable[[str, str], dict[str, Any]]
RevisionEnqueuer = Callable[[str], Any]
MAX_AUTOMATIC_DRAWING_REVISIONS = 1


class DeviceProviderUnavailable(RuntimeError):
    """No server-side device provider has been configured for this deployment."""


class DeviceAuthorizationError(PermissionError):
    """The authenticated owner is not authorized to read this plant's devices."""


class AssociationIdempotencyConflict(RuntimeError):
    """An idempotency key was reused with a different request digest."""


class DrawingPlantMismatch(ValueError):
    """A drawing may be reused only for its original plant."""


class AssociationInputError(ValueError):
    """The drawing or association contract is not usable for publication."""


def canonical_plant_id(value: str) -> str:
    text = value.strip()
    if text.isascii() and text.isdigit():
        return str(int(text))
    return text


def _string_list(value: Any) -> bool:
    return (
        isinstance(value, list)
        and bool(value)
        and all(isinstance(item, str) and bool(item.strip()) for item in value)
        and len(value) == len(set(value))
    )


def _exact_revision_finding(finding: Mapping[str, Any], drawing_version: str, mapping: Mapping[str, Any]) -> bool:
    from pv_topology.contracts.association_drawing import drawing_discrepancy

    if finding.get("source_version") != drawing_version:
        return False
    if not all(_string_list(finding.get(key)) for key in (
        "drawing_uids", "target_uids", "evidence_uids",
    )):
        return False
    discrepancy = finding.get("discrepancy")
    if len(finding["drawing_uids"]) != 1 or not isinstance(discrepancy, Mapping):
        return False
    row = mapping["strings"].get(finding["drawing_uids"][0])
    return (row is not None and drawing_discrepancy(row, discrepancy) == discrepancy
            and bool(set(finding["evidence_uids"]).intersection(row["evidence_refs"])))


def _revision_job_id(
    run_id: str,
    drawing_job_id: str,
    drawing_version: str,
    depth: int,
    finding: Mapping[str, Any],
) -> str:
    payload = json.dumps(
        {
            "run_id": run_id,
            "drawing_job_id": drawing_job_id,
            "drawing_version": drawing_version,
            "depth": depth,
            "finding": dict(finding),
        },
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()[:32]


def fetch_devices(owner: str, plant_id: str) -> dict[str, Any]:
    """Server-side device boundary; deployments inject an authorized implementation."""
    raise DeviceProviderUnavailable(
        "Association device provider is not configured; inject fetch_devices(owner, plant_id)"
    )


def device_directory_provider(directory: str | Path) -> DeviceFetcher:
    """Load one raw device response for a plant from a local JSON directory.

    Each JSON file must be an object whose ``plant_id`` identifies the plant. This
    provider is for local and container deployments where an operator mounts the
    device exports. It does not implement per-owner access control.
    """
    root = Path(directory)

    def fetch(owner: str, plant_id: str) -> dict[str, Any]:
        if not root.is_dir():
            raise DeviceProviderUnavailable(
                "Device provider is not configured: PV_DEVICE_DIR must name an existing directory"
            )
        target = canonical_plant_id(str(plant_id))
        matches = []
        for path in sorted(root.rglob("*.json")):
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, UnicodeError, json.JSONDecodeError):
                continue
            if isinstance(raw, dict) and "plant_id" in raw and canonical_plant_id(str(raw["plant_id"])) == target:
                matches.append(raw)
        if not matches:
            raise DeviceProviderUnavailable(f"Device provider found no JSON for plant {target}")
        if len(matches) > 1:
            raise DeviceProviderUnavailable(f"Device provider found multiple JSON files for plant {target}")
        return matches[0]

    return fetch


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
    preview: Callable[[Mapping[str, Any]], dict[str, Any]]
    original_files: Mapping[str, bytes]
    review_checkpoint: Mapping[str, Any]
    save_review: Callable[[dict[str, Any]], None]
    save_experiment: Callable[[Path], dict[str, Any]]
    save_workspace: Callable[[Path], str]
    restore_workspace: Callable[[str, Path], None]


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


def link_component(
    repository: Any,
    owner: str,
    plant_id: str,
    component_id: str,
    kind: str,
    version: str,
    reference_id: str,
    evidence: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    from pv_service.components import ComponentRegistry

    return ComponentRegistry(repository.engine).link(
        owner, plant_id, component_id, kind, version, reference_id, evidence
    )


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
    result = {"job_id": run_id, "status": status, "error": error}
    if extra:
        result.update(extra)
    return result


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
    revision_enqueue: RevisionEnqueuer | None = None,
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
    if drawing_job.get("plant_id") != plant_id:
        return _fail(
            repository, run_id, attempt, lease,
            error="Drawing is not bound to this plant", drawing_job_id=drawing_job_id,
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
        current_progress = current.get("progress")
        progress = dict(current_progress) if isinstance(current_progress, Mapping) else {}
        if (
            drawing_status == "queued"
            and isinstance(progress.get("revision"), Mapping)
            and progress.get("revision_enqueued") is False
            and revision_enqueue is not None
        ):
            revision_enqueue(drawing_job_id)
            repository.mark_association_revision_enqueued(run_id, attempt, drawing_job_id)
            progress["revision_enqueued"] = True
        _check_owner(lease)
        waiting_progress = {
            **progress,
            "phase": "waiting_inputs",
            "drawing_job_id": drawing_job_id,
            "drawing_status": drawing_status,
        }
        repository.progress(run_id, attempt, "waiting_inputs", waiting_progress)
        result = {
            "job_id": run_id,
            "status": "waiting_inputs",
            "drawing_job_id": drawing_job_id,
        }
        for key in ("drawing_revision", "revision"):
            if key in waiting_progress:
                result[key] = waiting_progress[key]
        return result

    try:
        drawing_index = _published_index(drawing_job, drawing_job_id)
        drawing_version = str(drawing_index["version"])
    except AssociationInputError as error:
        return _fail(
            repository, run_id, attempt, lease,
            error=str(error), drawing_job_id=drawing_job_id,
        )

    revisions = inputs.get("drawing_revisions")
    if isinstance(revisions, list) and revisions and isinstance(revisions[-1], Mapping):
        revision = revisions[-1]
        if (
            revision.get("drawing_job_id") == drawing_job_id
            and revision.get("source_version") == drawing_version
        ):
            extra: dict[str, Any] = {"drawing_version": drawing_version}
            if "finding" in revision:
                extra["drawing_revision"] = revision["finding"]
            return _fail(
                repository, run_id, attempt, lease,
                status="incomplete",
                error="Drawing revision did not produce a new drawing version",
                drawing_job_id=drawing_job_id,
                extra=extra,
            )

    _check_owner(lease)
    checkpoint = (current.get("progress") or {}).get("review_checkpoint", {})
    loading = {
        "phase": "loading_inputs",
        "drawing_job_id": drawing_job_id,
        "drawing_version": drawing_version,
        "review_checkpoint": checkpoint,
    }
    repository.progress(run_id, attempt, "running", loading)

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
    if revisions:
        finding = revisions[-1]["finding"]
        difference = finding["discrepancy"]
        row = mapping["strings"].get(finding["drawing_uids"][0])
        if row is None or row[difference["field"]] != difference["observed"]:
            return _fail(
                repository, run_id, attempt, lease, status="incomplete",
                error="Drawing revision did not establish the observed value on the original path",
                drawing_job_id=drawing_job_id,
                extra={"drawing_version": drawing_version, "drawing_revision": finding},
            )

    experiment = None
    if investigator is not None:
        from pv_agent.association_review import DrawingRevision, ReviewIncomplete

        def save_workspace(path: Path) -> str:
            _check_owner(lease)
            return storage.store_association_workspace(run_id, path)

        def save_review(state: dict[str, Any]) -> None:
            nonlocal experiment, checkpoint
            experiment = state.get("experiment")
            _check_owner(lease)
            data = {**loading, "phase": "investigating", "review_checkpoint": state}
            if not repository.progress(run_id, attempt, "running", data):
                raise AttemptLost("Association review no longer owns this attempt")
            old = checkpoint.get("workspace")
            checkpoint = state
            if old and old != state.get("workspace"):
                storage.discard_association_workspace(run_id, old)

        baseline = mapping.get("observations", {})

        def preview(facts: Mapping[str, Any]) -> dict[str, Any]:
            return solve({**baseline, **facts})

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
            preview=preview,
            original_files=original_files,
            review_checkpoint=checkpoint,
            save_review=save_review,
            save_experiment=lambda folder: storage.store_association_experiment(run_id, folder),
            save_workspace=save_workspace,
            restore_workspace=lambda digest, path: storage.restore_association_workspace(run_id, digest, path),
        )
        try:
            observations = investigator(context)
        except DrawingRevision as error:
            finding = dict(error.finding)
            source_version = finding.get("source_version")
            if source_version is not None and source_version != drawing_version:
                return _fail(
                    repository, run_id, attempt, lease,
                    status="incomplete",
                    error="Drawing revision finding belongs to another drawing version",
                    drawing_job_id=drawing_job_id,
                    extra={"drawing_version": drawing_version, "drawing_revision": finding},
                )
            finding["source_version"] = drawing_version
            depth = inputs.get("revision_depth", 0)
            if isinstance(depth, bool) or not isinstance(depth, int) or depth < 0:
                raise AssociationInputError("Association run has an invalid revision depth")
            next_depth = depth + 1
            if not _exact_revision_finding(finding, drawing_version, mapping):
                return _fail(
                    repository, run_id, attempt, lease,
                    status="incomplete",
                    error="Drawing revision requires exact discrepancy evidence",
                    drawing_job_id=drawing_job_id,
                    extra={"drawing_version": drawing_version, "drawing_revision": finding},
                )
            if next_depth > MAX_AUTOMATIC_DRAWING_REVISIONS:
                return _fail(
                    repository, run_id, attempt, lease,
                    status="incomplete",
                    error="Automatic drawing revision budget is exhausted",
                    drawing_job_id=drawing_job_id,
                    extra={"drawing_version": drawing_version, "drawing_revision": finding},
                )
            try:
                revision_job_id = _revision_job_id(
                    run_id, drawing_job_id, drawing_version, next_depth, finding,
                )
            except (TypeError, ValueError):
                return _fail(
                    repository, run_id, attempt, lease,
                    status="incomplete",
                    error="Drawing revision finding is not serializable",
                    drawing_job_id=drawing_job_id,
                    extra={"drawing_version": drawing_version, "drawing_revision": finding},
                )
            from .drawing_revision import clone_inputs

            cloned_inputs = clone_inputs(storage, drawing_job_id, revision_job_id)
            binding = repository.begin_association_revision(
                run_id,
                attempt,
                owner=owner,
                plant_id=plant_id,
                source_drawing_job_id=drawing_job_id,
                source_version=drawing_version,
                revision_job_id=revision_job_id,
                cloned_inputs=cloned_inputs,
                finding=finding,
                depth=next_depth,
                max_revisions=MAX_AUTOMATIC_DRAWING_REVISIONS,
            )
            if binding is None:
                latest = repository.get(run_id)
                return {"job_id": run_id, "status": latest["status"] if latest else "cancelled"}
            if binding.get("budget_exhausted"):
                return _fail(
                    repository, run_id, attempt, lease,
                    status="incomplete",
                    error="Automatic drawing revision budget is exhausted",
                    drawing_job_id=drawing_job_id,
                    extra={"drawing_version": drawing_version, "drawing_revision": finding},
                )
            active_drawing = str(binding["drawing_job_id"])
            if binding.get("created") and revision_enqueue is not None:
                revision_enqueue(active_drawing)
                repository.mark_association_revision_enqueued(
                    run_id, attempt, active_drawing,
                )
            return {
                "job_id": run_id,
                "status": "waiting_inputs",
                "drawing_job_id": active_drawing,
                "drawing_version": drawing_version,
                "drawing_revision": finding,
                "revision": binding["revision"],
            }
        except ReviewIncomplete as error:
            return _fail(repository, run_id, attempt, lease, status="incomplete", error=str(error),
                         drawing_job_id=drawing_job_id, extra={"drawing_version": drawing_version})
        if observations is not None:
            if not isinstance(observations, Mapping):
                raise AssociationInputError("Association investigator must return a mapping or None")
            mapping = preview(observations)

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
    if experiment is not None:
        progress["experiment"] = experiment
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
    "MAX_AUTOMATIC_DRAWING_REVISIONS",
    "RevisionEnqueuer",
    "associate_mapping",
    "bind_components",
    "canonical_plant_id",
    "device_directory_provider",
    "fetch_devices",
    "get_component",
    "link_component",
    "lookup_module_mapping",
    "project_mapping",
    "read_device_snapshot",
    "run_association",
    "validate_mapping_contract",
]
