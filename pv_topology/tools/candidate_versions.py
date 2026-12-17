"""Inspect, compare, select and finally freeze isolated station candidates."""

from __future__ import annotations

from copy import deepcopy
from pathlib import Path
import re
from shutil import rmtree

from pv_topology.extract.region_extraction import fingerprint
from pv_topology.workspace import TaskStore
from pv_topology.workspace.artifacts import ArtifactCache
from pv_topology.workspace.io import read_json

from .candidates import _candidate_state, _invalidations, _require_stable_config, _stage
from .evidence import _nonoverlay_view_matches, _view_reference_error
from .trials import selected_observations


_ID = re.compile(r"[a-f0-9]{32}")
_VALID_STATUSES = frozenset({"completed", "completed_with_unresolved"})
_STAGES = ("merged", "connected", "compiled", "validated")


def _generated_ids(root: Path) -> list[str]:
    if root.is_symlink() or not root.is_dir():
        return []
    return sorted(path.name for path in root.iterdir()
                  if _ID.fullmatch(path.name) and not path.is_symlink() and path.is_dir())


def _is_generated_dir(path: Path, marker: str) -> bool:
    if not _ID.fullmatch(path.name) or path.is_symlink() or not path.is_dir():
        return False
    marker_path = path / marker
    return (marker_path.is_file() and not marker_path.is_symlink()
            and path.resolve().parent == path.parent.resolve())


def _load_candidate(store: TaskStore, task_id: str, candidate_id: str) -> dict:
    directory = store.task_directory(task_id)
    root, plan, inputs = _candidate_state(store, task_id, candidate_id)
    _require_stable_config(inputs)
    stages = {}
    for name in _STAGES:
        if (root / f"{name}.json").is_file():
            stages[name] = _stage(root, name)
    validated = stages.get("validated")
    status = validated["result"]["status"] if validated else None
    invalidations = _invalidations(plan, inputs)
    stage = next((name for name in reversed(_STAGES) if name in stages), None)
    digest = fingerprint({"inputs": inputs, "stage": stage, "data": stages.get(stage)}) if stage else None
    return {
        "directory": directory,
        "root": root,
        "plan": plan,
        "inputs": inputs,
        "stages": stages,
        "stage": stage,
        "validated": validated,
        "validation_status": status,
        "invalidations": invalidations,
        "valid": validated is not None and status in _VALID_STATUSES and not invalidations,
        "digest": digest,
        "modern": inputs.get("schema_version", 1) >= 2,
    }


def _candidate_entry(data: dict, *, selected: bool) -> dict:
    validated = data["validated"]
    topology = validated["topology"] if validated else data["stages"].get("compiled")
    summary = topology.get("summary") if isinstance(topology, dict) else None
    return {
        "candidate_id": data["root"].name,
        "valid": data["valid"],
        "status": data["stage"] or "missing",
        "stage": data["stage"],
        "validation_status": data["validation_status"],
        "invalidations": data["invalidations"],
        "selections": data["inputs"].get("selections"),
        "evidence": data["inputs"].get("evidence"),
        "artifact_digests": data["inputs"].get("artifacts") or {},
        "snapshot_digest": data["inputs"].get("snapshot_digest"),
        "revision": data["inputs"].get("revision"),
        "string_count": summary.get("string_count") if isinstance(summary, dict) else None,
        "selected": selected,
        "error": None,
    }


def _invalid_entry(candidate_id: str, exc: Exception, *, selected: bool) -> dict:
    text = str(exc).lower()
    stale = "stale" in text or "source changed" in text or "changed after" in text
    return {
        "candidate_id": candidate_id,
        "valid": False,
        "status": "stale" if stale else "invalid",
        "stage": None,
        "validation_status": None,
        "invalidations": [],
        "selections": None,
        "evidence": None,
        "artifact_digests": {},
        "snapshot_digest": None,
        "revision": None,
        "string_count": None,
        "selected": selected,
        "error": str(exc),
    }


def _selection_digest(record: dict) -> str:
    return fingerprint({key: value for key, value in record.items() if key != "selection_digest"})


def _freeze_digest(record: dict) -> str:
    return fingerprint({key: value for key, value in record.items()
                        if key not in ("freeze_digest", "cleanup_complete")})


def _read_selection(directory: Path) -> dict | None:
    path = directory / "candidates" / "selection.json"
    if not path.is_file():
        return None
    record = read_json(path)
    if not isinstance(record, dict) or record.get("schema_version") != 1:
        raise ValueError("Candidate selection record is invalid.")
    if record.get("selection_digest") != _selection_digest(record):
        raise ValueError("Candidate selection record changed after it was written.")
    return record


def _read_frozen(directory: Path) -> dict | None:
    path = directory / "candidates" / "frozen.json"
    if not path.is_file():
        return None
    record = read_json(path)
    if not isinstance(record, dict) or record.get("schema_version") != 1:
        raise ValueError("Frozen candidate record is invalid.")
    if record.get("freeze_digest") != _freeze_digest(record):
        raise ValueError("Frozen candidate record changed after it was written.")
    return record


def require_unfrozen(directory: Path) -> None:
    """Reject workspace mutations once a candidate has been formally frozen."""
    if _read_frozen(directory) is not None:
        raise ValueError("Task is frozen to a delivered candidate; further workspace modifications are not allowed.")


def _competition(store: TaskStore, task_id: str) -> list[dict]:
    directory = store.task_directory(task_id)
    entries = []
    for candidate_id in _generated_ids(directory / "candidates"):
        try:
            data = _load_candidate(store, task_id, candidate_id)
        except (OSError, ValueError, TypeError, KeyError):
            continue
        if data["valid"]:
            entries.append({
                "candidate_id": candidate_id,
                "digest": data["digest"],
                "validation_status": data["validation_status"],
                "schema_version": data["inputs"].get("schema_version", 1),
            })
    return sorted(entries, key=lambda item: item["candidate_id"])


def _validate_evidence_refs(ledger: dict, evidence_refs: list[dict]) -> None:
    if not isinstance(evidence_refs, list) or not evidence_refs:
        raise ValueError("Provide at least one viewed original source_ref as selection evidence.")
    for index, item in enumerate(evidence_refs):
        if not isinstance(item, dict):
            raise ValueError("Selection evidence_refs must contain objects.")
        reference = item.get("source_ref") if isinstance(item.get("source_ref"), dict) else item
        if not _nonoverlay_view_matches(ledger, reference):
            raise ValueError(_view_reference_error(
                ledger,
                f"evidence_refs[{index}] must match a non-overlay view_unit source_ref",
                reference,
                f"evidence_refs[{index}]",
            ))


def _verify_selection(selection: dict, data: dict, competition: list[dict] | None = None) -> None:
    if selection.get("candidate_id") != data["root"].name:
        raise ValueError("Selected candidate does not match the requested candidate.")
    if selection.get("candidate_digest") != data["digest"]:
        raise ValueError("Candidate changed after selection. Compare and select again.")
    if selection.get("snapshot_digest") != data["inputs"].get("snapshot_digest"):
        raise ValueError("Candidate inputs changed after selection. Compare and select again.")
    if selection.get("revision") != data["inputs"].get("revision"):
        raise ValueError("Candidate revision changed after selection. Compare and select again.")
    if selection.get("validation_status") != data["validation_status"]:
        raise ValueError("Candidate validation changed after selection. Compare and select again.")
    evidence_refs = selection.get("evidence_refs")
    _validate_evidence_refs(data["plan"].ledger, evidence_refs)
    if selection.get("evidence_digest") != fingerprint(evidence_refs):
        raise ValueError("Candidate selection evidence changed after it was recorded.")
    if competition is not None:
        if (selection.get("competition") != competition
                or selection.get("competition_digest") != fingerprint(competition)):
            raise ValueError("Candidate competition changed after selection. Compare and select again.")


def _verify_frozen(frozen: dict, data: dict, selection: dict | None) -> None:
    if frozen.get("candidate_id") != data["root"].name:
        raise ValueError("Task is frozen to a different candidate.")
    if frozen.get("candidate_digest") != data["digest"]:
        raise ValueError("Frozen candidate changed after freeze.")
    if frozen.get("snapshot_digest") != data["inputs"].get("snapshot_digest"):
        raise ValueError("Frozen candidate inputs changed after freeze.")
    if frozen.get("revision") != data["inputs"].get("revision"):
        raise ValueError("Frozen candidate revision changed after freeze.")
    if frozen.get("validation_status") != data["validation_status"]:
        raise ValueError("Frozen candidate validation changed after freeze.")
    expected_selection = frozen.get("selection_digest")
    if expected_selection is None:
        if selection is not None:
            raise ValueError("Frozen single-candidate task has an unexpected selection record.")
        return
    if selection is None or selection.get("selection_digest") != expected_selection:
        raise ValueError("Frozen candidate selection record is missing or changed.")
    _verify_selection(selection, data)


def _keyed_records(records, key: str, fallback: str | None = None) -> dict[str, dict]:
    keyed = {}
    for record in records or []:
        if not isinstance(record, dict):
            continue
        identity = record.get(key)
        if identity is None and fallback is not None:
            identity = record.get(fallback)
        if identity is not None:
            keyed[str(identity)] = record
    return keyed


def _compare_records(left, right, key: str, fallback: str | None = None) -> dict:
    identity_key = key if any(isinstance(record, dict) and record.get(key) is not None
                              for record in [*(left or []), *(right or [])]) else (fallback or key)
    left_map = _keyed_records(left, identity_key, fallback)
    right_map = _keyed_records(right, identity_key, fallback)
    changed = []
    for identity in sorted(left_map.keys() & right_map.keys()):
        if left_map[identity] == right_map[identity]:
            continue
        fields = {
            name: {"a": left_map[identity].get(name), "b": right_map[identity].get(name)}
            for name in sorted(set(left_map[identity]) | set(right_map[identity]))
            if left_map[identity].get(name) != right_map[identity].get(name)
        }
        changed.append({identity_key: identity, "fields": fields})
    return {
        "added": [right_map[identity] for identity in sorted(right_map.keys() - left_map.keys())],
        "removed": [left_map[identity] for identity in sorted(left_map.keys() - right_map.keys())],
        "changed": changed,
    }


def _compare_maps(left: dict, right: dict) -> dict:
    changed = []
    for identity in sorted(left.keys() & right.keys()):
        if left[identity] == right[identity]:
            continue
        fields = {
            name: {"a": left[identity].get(name), "b": right[identity].get(name)}
            for name in sorted(set(left[identity]) | set(right[identity]))
            if left[identity].get(name) != right[identity].get(name)
        }
        changed.append({"module_id": identity, "fields": fields})
    return {
        "added": [right[key] for key in sorted(right.keys() - left.keys())],
        "removed": [left[key] for key in sorted(left.keys() - right.keys())],
        "changed": changed,
    }


def list_candidates(store: TaskStore, task_id: str) -> dict:
    """List candidate snapshots, their validation state and the current selection."""
    with store.lock(task_id):
        directory = store.task_directory(task_id)
        selection = _read_selection(directory)
        frozen = _read_frozen(directory)
        selected_id = selection.get("candidate_id") if selection else None
        if selected_id is None and frozen:
            selected_id = frozen.get("candidate_id")
        candidates = []
        valid_ids = []
        for candidate_id in _generated_ids(directory / "candidates"):
            try:
                entry = _candidate_entry(_load_candidate(store, task_id, candidate_id),
                                         selected=candidate_id == selected_id)
            except (OSError, ValueError, TypeError, KeyError) as exc:
                entry = _invalid_entry(candidate_id, exc, selected=candidate_id == selected_id)
            candidates.append(entry)
            if entry["valid"]:
                valid_ids.append(candidate_id)
        return {
            "task_id": task_id,
            "candidates": candidates,
            "valid_candidate_ids": valid_ids,
            "selection": selection,
            "frozen": frozen,
        }


def diff_candidates(store: TaskStore, task_id: str, candidate_a: str, candidate_b: str) -> dict:
    """Compare two candidate snapshots by stable string, module and issue identity."""
    with store.lock(task_id):
        left, right = _load_candidate(store, task_id, candidate_a), _load_candidate(store, task_id, candidate_b)

        def view(data: dict):
            validated = data["validated"]
            topology = validated["topology"] if validated else data["stages"].get("compiled")
            if not isinstance(topology, dict):
                raise ValueError(f"Candidate {data['root'].name} has no compiled topology to compare.")
            issues = validated["issues"]["issues"] if validated else topology.get("unresolved") or []
            return topology, issues

        topology_a, issues_a = view(left)
        topology_b, issues_b = view(right)
        summary_a, summary_b = topology_a.get("summary") or {}, topology_b.get("summary") or {}
        connections_a = (topology_a.get("electrical_topology") or {}).get("string_connections") or []
        connections_b = (topology_b.get("electrical_topology") or {}).get("string_connections") or []
        selections_a = left["inputs"].get("selections") or {}
        selections_b = right["inputs"].get("selections") or {}
        changed_regions = [
            {"region_id": region_id, "a": selections_a.get(region_id), "b": selections_b.get(region_id)}
            for region_id in sorted(set(selections_a) | set(selections_b))
            if selections_a.get(region_id) != selections_b.get(region_id)
        ]
        summary_diff = {
            key: {"a": summary_a.get(key), "b": summary_b.get(key)}
            for key in sorted(set(summary_a) | set(summary_b))
            if summary_a.get(key) != summary_b.get(key)
        }
        strings = _compare_records(topology_a.get("strings"), topology_b.get("strings"),
                                   "string_uid", "string_id")
        connections = _compare_records(connections_a, connections_b, "string_uid", "string_id")
        modules = _compare_maps(topology_a.get("modules") or {}, topology_b.get("modules") or {})
        issues = _compare_records(issues_a, issues_b, "issue_id")
        inputs = {
            "revision_changed": left["inputs"].get("revision") != right["inputs"].get("revision"),
            "snapshot_changed": left["inputs"].get("snapshot_digest") != right["inputs"].get("snapshot_digest"),
            "evidence_changed": left["inputs"].get("evidence") != right["inputs"].get("evidence"),
            "changed_regions": changed_regions,
        }
        changed = bool(
            left["validation_status"] != right["validation_status"]
            or left["invalidations"] != right["invalidations"]
            or any(inputs.values())
            or summary_diff
            or any(section["added"] or section["removed"] or section["changed"]
                   for section in (strings, connections, modules, issues))
        )
        return {
            "task_id": task_id,
            "candidate_a": candidate_a,
            "candidate_b": candidate_b,
            "stage_a": left["stage"],
            "stage_b": right["stage"],
            "validation": {"a": left["validation_status"], "b": right["validation_status"]},
            "invalidations": {"a": left["invalidations"], "b": right["invalidations"]},
            "inputs": inputs,
            "summary": summary_diff,
            "strings": strings,
            "connections": connections,
            "modules": modules,
            "issues": issues,
            "changed": changed,
            "equal": not changed,
        }


def _build_selection(store: TaskStore, task_id: str, candidate_id: str, *, rationale: str,
                     evidence_refs: list[dict]) -> dict:
    if not isinstance(rationale, str) or not rationale.strip():
        raise ValueError("Provide a non-empty rationale for the candidate selection.")
    if not isinstance(evidence_refs, list) or not evidence_refs:
        raise ValueError("Provide at least one viewed original source_ref as selection evidence.")
    directory = store.task_directory(task_id)
    if _read_frozen(directory) is not None:
        raise ValueError("Candidate selection is already frozen.")
    data = _load_candidate(store, task_id, candidate_id)
    if not data["valid"]:
        if data["invalidations"]:
            raise ValueError("Candidate has unresolved revision invalidations.")
        raise ValueError("Only a validated candidate with completed or completed_with_unresolved status can be selected.")
    _validate_evidence_refs(data["plan"].ledger, evidence_refs)
    selected_observations(directory, data["plan"], data["inputs"]["selections"])
    competition = _competition(store, task_id)
    if candidate_id not in {item["candidate_id"] for item in competition}:
        raise ValueError("Candidate is not in the current valid competition set.")
    record = {
        "schema_version": 1,
        "task_id": task_id,
        "candidate_id": candidate_id,
        "rationale": rationale.strip(),
        "evidence_refs": deepcopy(evidence_refs),
        "evidence_digest": fingerprint(evidence_refs),
        "candidate_digest": data["digest"],
        "snapshot_digest": data["inputs"].get("snapshot_digest"),
        "revision": data["inputs"].get("revision"),
        "validation_status": data["validation_status"],
        "competition": competition,
        "competition_digest": fingerprint(competition),
    }
    record["selection_digest"] = _selection_digest(record)
    return record


def select_candidate(store: TaskStore, task_id: str, candidate_id: str, *, rationale: str,
                     evidence_refs: list[dict]) -> dict:
    """Record an evidence-backed choice among current valid candidates without deleting anything."""
    with store.lock(task_id):
        directory = store.task_directory(task_id)
        record = _build_selection(
            store, task_id, candidate_id, rationale=rationale, evidence_refs=evidence_refs)
        store.write_json(directory / "candidates" / "selection.json", record)
        return record


def _publish_selection(store: TaskStore, task_id: str, candidate_id: str, *,
                       rationale: str | None, evidence_refs: list[dict] | None) -> tuple[dict | None, bool]:
    """Build the selection change to install in the same transaction as a publication."""
    with store.lock(task_id):
        directory = store.task_directory(task_id)
        require_unfrozen(directory)
        if rationale is None and evidence_refs is None:
            selection = _read_selection(directory)
            return None, selection is not None and selection.get("candidate_id") != candidate_id
        if (rationale is None) != (evidence_refs is None):
            raise ValueError("Provide both rationale and evidence_refs, or neither.")
        return _build_selection(
            store, task_id, candidate_id, rationale=rationale, evidence_refs=evidence_refs), False


_PUBLISHED_ROLES = ("result", "topology", "manifest", "issues", "labels")


def _normalized_published(role: str, document):
    if not isinstance(document, dict):
        return document
    value = {key: item for key, item in document.items() if key != "schema_version"}
    if role == "result":
        value.pop("glyph_review", None)
        if isinstance(value.get("region_results"), dict):
            value["region_results"] = {
                key: {**item, "reused": False} if isinstance(item, dict) else item
                for key, item in value["region_results"].items()
            }
    return value


def _verify_published_candidate(store: TaskStore, task_id: str, data: dict) -> None:
    validated = data.get("validated")
    if not isinstance(validated, dict):
        raise ValueError("Selected candidate has no validated artifacts to compare with the publication.")
    for role in _PUBLISHED_ROLES:
        if role not in validated:
            raise ValueError(f"Selected candidate is missing validated {role} artifacts.")
        try:
            published = store.read_artifact(task_id, role)
        except (OSError, ValueError) as exc:
            raise ValueError(f"Published {role} artifact is missing or invalid: {exc}") from exc
        if (fingerprint(_normalized_published(role, published))
                != fingerprint(_normalized_published(role, validated[role]))):
            raise ValueError(
                "Published artifacts do not match the selected candidate. Commit the selected candidate before delivery.")
    try:
        corrections = store.read_artifact(task_id, "corrections")
    except (OSError, ValueError) as exc:
        raise ValueError(f"Published corrections artifact is missing or invalid: {exc}") from exc
    if not isinstance(corrections, dict) or corrections.get("corrections") != data["plan"].changes:
        raise ValueError(
            "Published corrections do not match the selected candidate. Commit the selected candidate before delivery.")


def require_candidate_selection(store: TaskStore, task_id: str, candidate_id: str, *,
                                require_published: bool = False) -> dict | None:
    """Verify the selected candidate, its evidence, competition and optionally the publication."""
    with store.lock(task_id):
        directory = store.task_directory(task_id)
        data = _load_candidate(store, task_id, candidate_id)
        if not data["valid"]:
            if data["invalidations"]:
                raise ValueError("Candidate has unresolved revision invalidations.")
            raise ValueError("Candidate is not currently valid for delivery.")
        selected_observations(directory, data["plan"], data["inputs"]["selections"])
        selection = _read_selection(directory)
        frozen = _read_frozen(directory)
        if frozen is not None:
            if frozen.get("task_id") != task_id:
                raise ValueError("Frozen candidate record belongs to another task.")
            _verify_frozen(frozen, data, selection)
            if require_published:
                _verify_published_candidate(store, task_id, data)
            return selection if frozen.get("selection_digest") is not None else None
        competition = _competition(store, task_id)
        if selection is None:
            if len(competition) > 1:
                raise ValueError("Multiple valid candidates require an evidence-backed selection.")
            if require_published:
                _verify_published_candidate(store, task_id, data)
            return None
        _verify_selection(selection, data, competition)
        if require_published:
            _verify_published_candidate(store, task_id, data)
        return selection


_CLAIM_ROOT = ".cleanup-claims"
_GENERATED_NAMES = {
    "candidate": frozenset({"inputs.json", "merged.json", "connected.json", "compiled.json", "validated.json"}),
    "trial": frozenset({"digests.json", "regions"}),
}


def _claims_root(directory: Path) -> Path:
    root = directory / _CLAIM_ROOT
    if root.is_symlink() or (root.exists() and not root.is_dir()):
        raise ValueError(f"Refusing to use a non-system cleanup claim directory: {root}")
    return root


def _claim_path(directory: Path, label: str, name: str) -> Path:
    return _claims_root(directory) / f"{label}-{name}.json"


def _claim_matches(directory: Path, frozen: dict, label: str, name: str) -> bool:
    path = _claim_path(directory, label, name)
    if path.is_symlink() or not path.is_file():
        return False
    try:
        claim = read_json(path)
    except (OSError, TypeError, ValueError):
        return False
    return (isinstance(claim, dict) and claim.get("schema_version") == 1
            and claim.get("task_id") == frozen.get("task_id")
            and claim.get("freeze_digest") == frozen.get("freeze_digest")
            and claim.get("label") == label and claim.get("name") == name)


def _partial_generated_dir(target: Path, parent: Path, allowed: frozenset[str]) -> bool:
    if target.is_symlink() or parent.is_symlink() or not target.is_dir():
        return False
    if target.resolve().parent != parent.resolve():
        return False
    try:
        return all(entry.name in allowed for entry in target.iterdir())
    except OSError:
        return False


def _remove_generated(store: TaskStore, directory: Path, frozen: dict, names: list[str], marker: str,
                      *, label: str) -> None:
    root = directory / ("candidates" if label == "candidate" else "trials")
    if root.is_symlink() or (root.exists() and not root.is_dir()):
        if names:
            raise ValueError(f"Refusing to clean a non-system {label} root: {root}")
        return
    allowed = _GENERATED_NAMES[label]
    claims_root = _claims_root(directory)
    for name in names:
        if not isinstance(name, str) or not _ID.fullmatch(name):
            raise ValueError(f"Refusing to clean an invalid {label} id.")
        target = root / name
        claim = _claim_path(directory, label, name)
        claim_exists = claim.exists() or claim.is_symlink()
        if claim_exists and not _claim_matches(directory, frozen, label, name):
            raise ValueError(f"Refusing to clean a non-system {label} cleanup claim: {claim}")
        if not target.exists() and not target.is_symlink():
            if claim_exists:
                claim.unlink()
            continue
        if _is_generated_dir(target, marker):
            if not claims_root.exists():
                claims_root.mkdir()
            store.write_json(claim, {
                "schema_version": 1,
                "task_id": frozen.get("task_id"),
                "freeze_digest": frozen.get("freeze_digest"),
                "label": label,
                "name": name,
            })
        elif not (_claim_matches(directory, frozen, label, name)
                  or (not frozen.get("cleanup_claims") and _partial_generated_dir(target, root, allowed))):
            raise ValueError(f"Refusing to clean a non-system {label} directory: {target}")
        elif not _partial_generated_dir(target, root, allowed):
            raise ValueError(f"Refusing to clean a non-system {label} directory: {target}")
        rmtree(target)
        if claim.exists() or claim.is_symlink():
            claim.unlink()
    if claims_root.is_dir() and not claims_root.is_symlink():
        try:
            claims_root.rmdir()
        except OSError:
            pass


def _prune_cache(directory: Path, inputs: dict) -> dict:
    snapshots = inputs.get("cache") if isinstance(inputs.get("cache"), dict) else {}
    selections = [snapshots[name] for name in sorted(snapshots) if isinstance(snapshots[name], dict)]
    if not selections:
        return {"pruned": False, "reason": "no_cache_selection"}
    cache = ArtifactCache(directory)
    prune = getattr(cache, "prune", None)
    if not callable(prune):
        return {"pruned": False, "reason": "cache_prune_unavailable"}
    prune(*selections)
    return {"pruned": True, "selections": len(selections)}


def _freeze_result(frozen: dict, cache: dict) -> dict:
    return {
        "task_id": frozen["task_id"],
        "candidate_id": frozen["candidate_id"],
        "selection_digest": frozen.get("selection_digest"),
        "kept_trials": frozen.get("kept_trials") or [],
        "removed_candidates": frozen.get("removed_candidates") or [],
        "removed_trials": frozen.get("removed_trials") or [],
        "cleanup_complete": frozen.get("cleanup_complete", False),
        "freeze_digest": frozen.get("freeze_digest"),
        "cache": cache,
    }


def _cleanup_frozen(store: TaskStore, directory: Path, data: dict, frozen: dict) -> dict:
    if frozen.get("cleanup_complete"):
        return _freeze_result(frozen, {"pruned": False, "reason": "already_complete"})
    cache = _prune_cache(directory, data["inputs"])
    _remove_generated(store, directory, frozen, frozen.get("removed_candidates") or [], "inputs.json",
                      label="candidate")
    _remove_generated(store, directory, frozen, frozen.get("removed_trials") or [], "digests.json", label="trial")
    updated = {**frozen, "cleanup_complete": True}
    store.write_json(directory / "candidates" / "frozen.json", updated)
    return _freeze_result(updated, cache)


def freeze_candidate_selection(store: TaskStore, task_id: str, candidate_id: str, *,
                               selection_digest: str | None = None) -> dict:
    """Idempotently freeze the chosen candidate and remove eliminated system-generated artifacts."""
    with store.lock(task_id):
        directory = store.task_directory(task_id)
        data = _load_candidate(store, task_id, candidate_id)
        if not data["valid"]:
            if data["invalidations"]:
                raise ValueError("Candidate has unresolved revision invalidations.")
            raise ValueError("Only a validated candidate with completed or completed_with_unresolved status can be frozen.")
        selected_observations(directory, data["plan"], data["inputs"]["selections"])
        selection = _read_selection(directory)
        frozen = _read_frozen(directory)
        if frozen is not None:
            if frozen.get("task_id") != task_id:
                raise ValueError("Frozen candidate record belongs to another task.")
            if frozen.get("candidate_id") != candidate_id:
                raise ValueError("Task is already frozen to another candidate.")
            if selection_digest is not None and frozen.get("selection_digest") != selection_digest:
                raise ValueError("Frozen candidate selection digest does not match.")
            _verify_frozen(frozen, data, selection)
            return _cleanup_frozen(store, directory, data, frozen)
        if selection_digest is not None:
            if selection is None or selection.get("selection_digest") != selection_digest:
                raise ValueError("Candidate selection digest does not match the recorded selection.")
        competition = _competition(store, task_id)
        if selection is not None:
            _verify_selection(selection, data, competition)
            selection_digest = selection["selection_digest"]
        elif len(competition) > 1:
            raise ValueError("Multiple valid candidates require an evidence-backed selection before freeze.")
        else:
            selection_digest = None

        candidates_root = directory / "candidates"
        selected_trials = set(data["inputs"]["selections"].values())
        removed_candidates, eliminated_trials = [], set()
        for other_id in _generated_ids(candidates_root):
            if other_id == candidate_id:
                continue
            root = candidates_root / other_id
            if not _is_generated_dir(root, "inputs.json"):
                continue
            try:
                other_inputs = read_json(root / "inputs.json")
            except (OSError, ValueError, TypeError):
                continue
            selections = other_inputs.get("selections") if isinstance(other_inputs, dict) else None
            if not isinstance(selections, dict):
                continue
            removed_candidates.append(other_id)
            eliminated_trials.update(trial for trial in selections.values() if isinstance(trial, str))
        removed_trials = sorted(
            trial_id for trial_id in eliminated_trials - selected_trials
            if _is_generated_dir(directory / "trials" / trial_id, "digests.json")
        )
        frozen = {
            "schema_version": 1,
            "task_id": task_id,
            "candidate_id": candidate_id,
            "candidate_digest": data["digest"],
            "snapshot_digest": data["inputs"].get("snapshot_digest"),
            "revision": data["inputs"].get("revision"),
            "validation_status": data["validation_status"],
            "selection_digest": selection_digest,
            "kept_trials": sorted(selected_trials),
            "removed_candidates": sorted(removed_candidates),
            "removed_trials": removed_trials,
            "cleanup_claims": True,
            "cleanup_complete": False,
        }
        frozen["freeze_digest"] = _freeze_digest(frozen)
        store.write_json(candidates_root / "frozen.json", frozen)
        return _cleanup_frozen(store, directory, data, frozen)
