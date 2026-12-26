"""Convert verified extraction-engine artifacts into editable drawing facts."""
from __future__ import annotations

from collections import defaultdict
from copy import deepcopy
from math import isfinite
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from typing import Any, TypeGuard

from pv_topology.contracts.artifacts import fingerprint
from pv_topology.contracts.units import UNIT_DECISIONS, UNIT_ROLES
from pv_topology.engineering.access_prefix import copied_prefixes, reconcile_duplicate
from .engine_proofs import build_engine_proof


def _load_engine_inputs(store, task_id: str, candidate_id: str | None = None):
    from pv_topology.tools.candidates import candidate_artifacts
    from pv_topology.workspace.fact_sources import task_inventory

    task = store.read_task(task_id)
    ledger = store.read_artifact(task_id, "units")
    if candidate_id is None:
        artifacts = {role: store.read_artifact(task_id, role)
                     for role in ("topology", "manifest", "issues", "result")}
        decisions = dict(ledger.get("decisions") or {})
    else:
        if not isinstance(candidate_id, str) or not candidate_id.strip():
            raise ValueError("candidate_id must be a non-empty string")
        record = candidate_artifacts(store, task_id, candidate_id)
        artifacts = record["artifacts"]
        decisions = record["decisions"]
    return task, artifacts, decisions, task_inventory(task)


def export_engine_facts(store, task_id: str, candidate_id: str | None = None) -> dict:
    """Build a drawing-facts/1 draft with a worker-owned engine provenance proof."""
    from pv_topology.workspace.engine_proofs import save_engine_proof

    result, proof = prepare_engine_facts(store, task_id, candidate_id)
    save_engine_proof(store.root / "facts", proof)
    return result


def prepare_engine_facts(store, task_id: str, candidate_id: str | None = None) -> tuple[dict, dict]:
    from pv_topology.extract.sources import clear_source_caches

    try:
        task, artifacts, decisions, inventory = _load_engine_inputs(store, task_id, candidate_id)
        result = build_engine_facts(task=task, artifacts=artifacts, decisions=decisions, inventory=inventory)
    finally:
        clear_source_caches()
    from .fact_replay import fact_bindings, fact_targets

    fields = fact_targets(result["facts"])
    all_bindings = fact_bindings(result["facts"])
    bindings = {path: all_bindings[path] for path in fields}
    snapshot = None
    if candidate_id is not None:
        from pv_topology.workspace.io import read_json

        snapshot = read_json(store.task_directory(task_id) / "candidates" / candidate_id / "inputs.json")["snapshot"]
    proof_id, proof = build_engine_proof(task_id=task_id, context=inventory, candidate_id=candidate_id,
                                         artifacts=artifacts, decisions=decisions, fields=fields,
                                         bindings=bindings, candidate_snapshot=deepcopy(snapshot))
    result["facts"]["computations"] = [{
        "id": "engine",
        "source": "engine",
        "proof_id": proof_id,
        "fact_paths": sorted(fields),
    }]
    result["proof_id"] = proof_id
    return result, proof


def verify_engine_proof_state(store, task_id: str, proof: dict) -> str | None:
    """Recheck that the proof still matches the current engine artifacts and decisions."""
    try:
        task, artifacts, decisions, inventory = _load_engine_inputs(store, task_id, proof.get("candidate_id"))
    except (OSError, ValueError, KeyError, TypeError) as exc:
        return f"Engine artifacts unavailable: {str(exc)[:200]}"
    if proof.get("inputs") != inventory.hashes:
        return "Original inputs changed"
    if proof.get("artifacts_digest") != fingerprint(artifacts):
        return "Engine artifacts changed"
    if proof.get("decisions_digest") != fingerprint(decisions):
        return "Engine decisions changed"
    from .fact_replay import fact_bindings, fact_targets

    current = build_engine_facts(task=task, artifacts=artifacts, decisions=decisions, inventory=inventory)
    current_fields = fact_targets(current["facts"])
    if proof.get("fields") != current_fields:
        return "Engine computation differs"
    current_bindings = fact_bindings(current["facts"])
    if proof.get("bindings") != {path: current_bindings[path] for path in current_fields}:
        return "Engine fact identity differs"
    try:
        fields, bindings = _independent_engine_facts(store, task_id, proof.get("candidate_id"), inventory,
                                                     proof.get("candidate_snapshot"))
    except (OSError, ValueError, KeyError, TypeError, RuntimeError) as exc:
        return f"Independent engine replay failed: {str(exc)[:200]}"
    if fields != proof.get("fields"):
        return "Independent engine recomputation differs"
    if bindings != proof.get("bindings"):
        return "Independent engine fact identity differs"
    return None


def _copy_task_inputs(store, task_id: str, target: Path):
    from pv_topology.workspace.store import TaskStore

    temp_store = TaskStore(target)
    directory = temp_store.task_directory(task_id, create=True)
    source = store.task_directory(task_id)
    task = deepcopy(store.read_task(task_id))
    # Replay reads the copy, while access-table evidence and issue IDs retain the original locator.
    task.setdefault("recorded_sources", deepcopy(task["sources"]))
    copied: dict[str, str] = {}

    def local(path_value):
        path = Path(path_value).resolve()
        if str(path) not in copied:
            destination = target / "originals" / f"{len(copied)}{path.suffix}"
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(path.read_bytes())
            copied[str(path)] = str(destination)
        return copied[str(path)]

    for info in task["sources"].values():
        for field in ("source", "drawing"):
            info[field] = local(info[field])
    main = task["sources"]["main"]
    task["source"] = main["source"]
    task["drawing"] = main["drawing"]
    temp_store.write_artifact(task_id, "task", task)
    for name in ("units.json", "settings.json", "discovery.json"):
        path = source / name
        if path.is_file():
            (directory / name).write_bytes(path.read_bytes())
    station = store.root / ".station-inputs.json"
    if station.is_file():
        (target / ".station-inputs.json").write_bytes(station.read_bytes())
    return temp_store, task


def _independent_engine_facts(store, task_id: str, candidate_id, inventory, snapshot=None):
    from contextlib import ExitStack
    from pv_topology.extract.sources import clear_source_caches
    from pv_topology.tools.candidates import _plan_from_snapshot
    from pv_topology.tools.extraction import extract
    from pv_topology.tools.regions import run_regions
    from pv_topology.tools.station import compile_topology, match_access, merge_wiring
    from pv_topology.tools.validation import validate_station
    from pv_topology.workspace.io import read_json
    from .fact_replay import fact_bindings, fact_targets

    clear_source_caches()
    with TemporaryDirectory(prefix="pv-engine-replay-") as work_value, ExitStack() as cleanup:
        cleanup.callback(clear_source_caches)
        work = Path(work_value)
        temp_store, task = _copy_task_inputs(store, task_id, work)
        directory = temp_store.task_directory(task_id)
        if candidate_id is None:
            temp_store.write_artifact(task_id, "corrections", {"corrections": []})
            extract(temp_store, task_id, use_cache=False)
            corrections_path = store.task_directory(task_id) / "corrections.json"
            original = read_json(corrections_path).get("corrections") if corrections_path.is_file() else []
            manual = [item for item in (original or []) if not (
                isinstance(item, dict) and isinstance(item.get("auto_repair"), dict))]
            if manual:
                # Only the cold run above populated this isolated workspace. Reuse its
                # unchanged region measurements while recomputing the corrected topology.
                extract(temp_store, task_id, {"corrections": deepcopy(manual)}, use_cache=True)
            artifacts = {role: temp_store.read_artifact(task_id, role)
                         for role in ("topology", "manifest", "issues", "result")}
            decisions = dict(temp_store.read_artifact(task_id, "units").get("decisions") or {})
        else:
            if snapshot is None:
                snapshot = read_json(store.task_directory(task_id) / "candidates" / candidate_id
                                     / "inputs.json")["snapshot"]
            if not isinstance(snapshot, dict):
                raise ValueError("Candidate snapshot is invalid")
            ledger = temp_store.read_artifact(task_id, "units")
            station_inputs = temp_store.station_inputs(task_id, task)
            plan = _plan_from_snapshot(directory, task_id, task, ledger, snapshot, station_inputs)
            trial_root = work / "trial"
            trial_root.mkdir()
            observations = run_regions(trial_root, plan.task, plan.ledger, plan.regions, plan.config,
                                       use_cache=False)
            merged = merge_wiring(plan, observations)
            connected = match_access(plan, merged)
            topology = compile_topology(connected["manifest"])
            artifacts = validate_station(plan, connected, topology)
            decisions = dict(plan.ledger.get("decisions") or {})
        facts = build_engine_facts(task=task, artifacts=artifacts, decisions=decisions,
                                   inventory=inventory)["facts"]
        fields = fact_targets(facts)
        all_bindings = fact_bindings(facts)
        return fields, {path: all_bindings[path] for path in fields}


def _number(value) -> TypeGuard[int | float]:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and isfinite(value)


def _mapping(value) -> dict:
    return value if isinstance(value, dict) else {}


def _list(value) -> list:
    return value if isinstance(value, list) else []


def _box(value):
    if isinstance(value, (list, tuple)) and len(value) == 4 and all(_number(v) for v in value):
        box = [float(v) for v in value]
        if box[0] < box[2] and box[1] < box[3]:
            return box
    return None


def _clip(box, frame):
    if box is None:
        return list(frame)
    clipped = [max(box[0], frame[0]), max(box[1], frame[1]), min(box[2], frame[2]), min(box[3], frame[3])]
    if clipped[0] >= clipped[2] or clipped[1] >= clipped[3]:
        return list(frame)
    return clipped


def _contains(outer, inner):
    return outer[0] <= inner[0] and outer[1] <= inner[1] and outer[2] >= inner[2] and outer[3] >= inner[3]


def _points(value):
    if not isinstance(value, list) or len(value) < 3:
        return None
    result = []
    for point in value:
        if not isinstance(point, (list, tuple)) or len(point) < 2 or not _number(point[0]) or not _number(point[1]):
            return None
        result.append([float(point[0]), float(point[1])])
    if result[0] == result[-1]:
        result = result[:-1]
    return result if len(result) >= 3 else None


def _bounds(points):
    xs = [p[0] for p in points]
    ys = [p[1] for p in points]
    return [min(xs), min(ys), max(xs), max(ys)]


def _method(value, fallback="computed"):
    return value if value in {"observed", "computed", "reasoned"} else fallback


def _judgment(value, status, method, basis, refs):
    return {"value": value, "status": status, "method": method, "basis": basis, "refs": refs}


def _remaining_trace(row, route, members, cells, assigned, tables):
    """Propose the final unassigned set only if the original line crosses every cell."""
    from shapely import LineString, Polygon

    if not members or row.get("membership_reverse_status") != "insufficient" or route.get("status") != "traced":
        return None
    rows = [item for item in tables if "".join(item["string_id"].split()) == row["string_id"]]
    if (len(rows) != 1 or rows[0].get("count") != len(members)
            or row.get("declared_module_count") != len(members)):
        return None
    free = {obj["id"]: obj["polygon"] for obj in cells if obj["id"] not in assigned}
    if len(free) == len(cells) or set(free) != set(members):
        return None
    line = LineString(route["source_polyline_pt"])
    if line.is_simple and all(Polygon(points).buffer(-.05).intersects(line) for points in free.values()):
        return rows[0]
    return None


def _copied_access_rows(manifest, strings, device_code, parent_uid):
    """Propose a copied-prefix correction only for a complete, uniquely identified port grid."""
    suspects = {
        (row.get("group_id"), row.get("terminal"), row.get("observed_text"))
        for row in manifest.get("unresolved", ())
        if row.get("reason") == "raster_access_string_unresolved"
        and row.get("observed_candidates") and set(row["observed_candidates"]) == {row.get("observed_text")}
    }
    if not suspects:
        return {}
    slots = defaultdict(list)
    for row in manifest["source"]["terminal_inventory"]:
        slots[row["inverter_id"]].append(row)
    blocks = {owner: [(row["mppt"], row["terminal"], row.get("usage_marker"))
                      for row in rows if row["usage_status"] != "unused"]
              for owner, rows in slots.items()}
    labels = [item["string_id"] for item in strings if item.get("label_status") != "inferred"]
    corrections = copied_prefixes(blocks, labels)
    terminals = defaultdict(list)
    for uid, parent in parent_uid.items():
        if parent in parent_uid:
            terminals[device_code[parent_uid[parent]], device_code[parent], device_code[uid]].append(uid)
    result = {}
    for owner, replacements in corrections.items():
        rows = slots[owner]
        numbered = [(int(m[1]), row) for row in rows
                    if (m := re.fullmatch(r"(?:PV|DC)0*([1-9]\d*)", row["terminal"]))]
        if sorted(i for i, _ in numbered) != list(range(1, len(rows) + 1)):
            continue
        pending: dict[str, dict] = {}
        for _, row in sorted(numbered):
            if row["usage_status"] == "unused":
                continue
            printed = row["usage_marker"]
            candidates = terminals[owner, row["mppt"], row["terminal"]]
            if (owner, row["terminal"], printed) not in suspects or len(candidates) != 1:
                break
            terminal, = candidates
            mppt = parent_uid[terminal]
            code = replacements[printed]
            pending[code] = dict(inverter=parent_uid[mppt], mppt=mppt, terminal=terminal,
                                 rank=len(pending) + 1, original=printed, ref=row["usage_source_ref"])
        else:
            result.update(pending)
    return result


def _duplicate_access_rows(manifest, strings, device_code, parent_uid):
    tables = defaultdict(list)
    for row in manifest.get("access_rows") or []:
        if row.get("inverter_id") and row.get("string_id"):
            tables[row["inverter_id"]].append(row)
    result = {}
    for owner, rows in tables.items():
        if len({row["string_id"] for row in rows}) == len(rows):
            continue
        terminals = [r for r in manifest["source"].get("terminal_inventory", ()) if r["inverter_id"] == owner]
        if (not terminals or any(not str(r["terminal"]).isdecimal() for r in terminals)
                or sorted(int(r["terminal"]) for r in terminals) != list(range(1, len(terminals) + 1))
                or any(r["usage_status"] != "used" and r.get("usage_marker") != "/" for r in terminals)):
            continue
        slots = {(r["mppt"], r["terminal"]) for r in terminals if r["usage_status"] == "used"}
        if len(slots) != len(rows) or slots != {(r["mppt"], r["terminal"]) for r in rows}:
            continue
        rows.sort(key=lambda r: int(r["terminal"]))
        annotations = defaultdict(list)
        for string in strings:
            if string["string_id"].startswith(owner + "-"):
                if string.get("label_binding_status") != "supported" or string.get("label_status") == "inferred":
                    break
                annotations[string["string_id"]].append((string["label_text"], len(string["member_ids"])))
        else:
            ports = [(row["string_id"], row["mppt"], row["count"]) for row in rows]
            codes = reconcile_duplicate(owner, ports, annotations)
            if not codes or any(len(values) != 1 for values in annotations.values()):
                continue
            pending = {}
            for rank, (row, code) in enumerate(zip(rows, codes), 1):
                hits = [uid for uid, parent in parent_uid.items() if parent in parent_uid
                        and (device_code[parent_uid[parent]], device_code[parent], device_code[uid])
                        == (owner, row["mppt"], row["terminal"])]
                if len(hits) != 1 or not row.get("label_source_ref"):
                    break
                terminal, = hits
                mppt = parent_uid[terminal]
                pending[code] = dict(inverter=parent_uid[mppt], mppt=mppt, terminal=terminal, rank=rank,
                                     original=row["string_id"], ref=row["label_source_ref"], duplicate=True)
            else:
                result.update(pending)
    return result


def build_engine_facts(*, task, artifacts, decisions, inventory) -> dict:
    topology = artifacts.get("topology")
    manifest = artifacts.get("manifest")
    issue_doc = artifacts.get("issues")
    if not isinstance(topology, dict) or not isinstance(manifest, dict) or not isinstance(issue_doc, dict):
        raise ValueError("Engine artifacts are incomplete; run the engine before exporting facts")
    units = inventory.units()
    if not units:
        raise ValueError("Drawing inventory has no units")

    conversion_issues: list[str] = []
    used_ids: set[str] = set()
    evidence_rows: list[dict] = []
    evidence_by_id: dict[str, dict] = {}
    evidence_index: dict[tuple, str] = {}
    unit_evidence: dict[str, str] = {}

    def claim(desired, fallback):
        base = desired.strip() if isinstance(desired, str) and desired.strip() else fallback
        candidate = base
        index = 1
        while candidate in used_ids:
            index += 1
            candidate = f"{base}#{index}"
        used_ids.add(candidate)
        return candidate

    def add_evidence(unit, box, seqnos, handles, observation):
        key = (unit, tuple(box), tuple(seqnos or ()), tuple(handles or ()), observation)
        current = evidence_index.get(key)
        if current:
            return current
        identifier = claim(f"EV{len(evidence_rows) + 1}", "EV")
        row = {"id": identifier, "unit_id": unit, "bbox": list(box), "observation": observation}
        if seqnos:
            row["seqnos"] = seqnos
        if handles:
            row["entity_handles"] = handles
        evidence_rows.append(row)
        evidence_by_id[identifier] = row
        evidence_index[key] = identifier
        return identifier

    for unit_id in sorted(units):
        frame = _box(units[unit_id].get("bbox")) or [0.0, 0.0, 1.0, 1.0]
        unit_evidence[unit_id] = add_evidence(unit_id, frame, None, None, "原图页面或布局")

    positions = {name: index for index, name in enumerate(task.get("sources") or {})}
    engine_units = {}
    locator_index = {}
    for unit_id, row in units.items():
        source_id = row.get("source_id")
        prefix = "" if source_id == "main" else f"ref{positions[source_id]}-"
        unit = "P" + str(row["page"]) if "page" in row else row["unit_id"].split("-")[-1]
        engine_units[prefix + unit] = unit_id
        if "page" in row:
            locator_index[(source_id, "page", row["page"])] = unit_id
        else:
            locator_index[(source_id, "layout", row["layout"])] = unit_id

    def resolve_unit(ref):
        if not isinstance(ref, dict):
            return None
        key = ref.get("unit_id")
        if key in engine_units:
            return engine_units[key]
        if key in units:
            return key
        source_id = ref.get("source_id")
        if "page" in ref:
            return locator_index.get((source_id, "page", ref["page"]))
        if "layout" in ref:
            return locator_index.get((source_id, "layout", ref["layout"]))
        return None

    pdf_cache: dict[str, Any] = {}
    pdf_shapes: dict[tuple, dict] = {}
    dxf_entities: dict[tuple, dict] = {}

    def normalize_primitives(unit, frame, box, seqnos, handles):
        unit_row = units[unit]
        if handles and "layout" in unit_row:
            from ezdxf import bbox as ezbbox
            from pv_topology.extract.sources import load_dxf_document

            source_id = unit_row["source_id"]
            key = (source_id, unit_row["layout"])
            if key not in dxf_entities:
                document, _ = load_dxf_document(inventory.layouts[source_id])
                dxf_entities[key] = {obj.dxf.handle: obj for obj in document.layout(unit_row["layout"])}
            entities = dxf_entities[key]
            kept = []
            for handle in handles:
                if handle.startswith("cad:"):
                    # Nested occurrences are checked against the reloaded scene, not the top-level handle map.
                    kept.append(handle)
                    continue
                entity = entities.get(handle)
                if entity is None:
                    continue
                extent = ezbbox.extents([entity], fast=True)
                if not extent.has_data:
                    continue
                bounds = [extent.extmin.x, extent.extmin.y, extent.extmax.x, extent.extmax.y]
                if not _contains(frame, bounds):
                    continue
                kept.append(handle)
                box = [min(box[0], bounds[0]), min(box[1], bounds[1]),
                       max(box[2], bounds[2]), max(box[3], bounds[3])]
            handles = sorted(set(kept)) or None
        elif seqnos and "page" in unit_row:
            import pymupdf

            source_id = unit_row["source_id"]
            if source_id not in pdf_cache:
                pdf_cache[source_id] = pymupdf.open(stream=inventory.originals[source_id], filetype="pdf")
            shape_key = (source_id, unit_row["page"])
            if shape_key not in pdf_shapes:
                page = pdf_cache[source_id][unit_row["page"] - 1]
                rotation = page.rotation_matrix
                pdf_shapes[shape_key] = {row["seqno"]: pymupdf.Rect(row["rect"]) * rotation
                                         for row in page.get_cdrawings()}
            shapes = pdf_shapes[shape_key]
            kept = []
            for seqno in seqnos:
                rect = shapes.get(seqno)
                if rect is None:
                    continue
                bounds = [rect.x0, rect.y0, rect.x1, rect.y1]
                if not _contains(frame, bounds):
                    continue
                kept.append(seqno)
                box = [min(box[0], bounds[0]), min(box[1], bounds[1]),
                       max(box[2], bounds[2]), max(box[3], bounds[3])]
            seqnos = sorted(set(kept)) or None
        return box, seqnos, handles

    def add_ref(ref, observation, fallback_unit=None):
        if not isinstance(ref, dict):
            return None
        unit = resolve_unit(ref) or fallback_unit
        if unit is None:
            return None
        frame = _box(units[unit].get("bbox")) or [0.0, 0.0, 1.0, 1.0]
        box = _clip(_box(ref.get("bbox")), frame)
        seqnos = None
        handles = None
        raw_seqnos = ref.get("seqnos")
        if isinstance(raw_seqnos, list) and "layout" not in units[unit]:
            seqnos = sorted({int(v) for v in raw_seqnos if isinstance(v, int) and not isinstance(v, bool) and v >= 0})
            seqnos = seqnos or None
        raw_handles = ref.get("entity_handles")
        if isinstance(raw_handles, list) and "page" not in units[unit]:
            handles = sorted({str(v) for v in raw_handles if isinstance(v, str) and v.strip()})
            handles = handles or None
        box, seqnos, handles = normalize_primitives(unit, frame, box, seqnos, handles)
        text = observation.strip() if isinstance(observation, str) and observation.strip() else "引擎提取产物"
        return add_evidence(unit, box, seqnos, handles, text)

    def refs_from(row, observation, fallback_unit=None):
        raw = []
        if isinstance(row, dict):
            source_refs = row.get("source_refs")
            if isinstance(source_refs, list):
                raw.extend(source_refs)
            single = row.get("source_ref")
            if isinstance(single, dict):
                raw.append(single)
        refs = []
        for ref in raw:
            identifier = add_ref(ref, observation, fallback_unit)
            if identifier and identifier not in refs:
                refs.append(identifier)
        if refs:
            return refs
        unit = fallback_unit
        if not unit and isinstance(row, dict):
            unit = resolve_unit(row.get("source_ref"))
        unit = unit or sorted(units)[0]
        return [unit_evidence[unit]]

    def ensure_polygon_ref(refs, polygon, unit):
        bounds = _bounds(polygon)
        if any(_contains(evidence_by_id[ref]["bbox"], bounds) for ref in refs):
            return refs
        identifier = unit_evidence.get(unit or sorted(units)[0], unit_evidence[sorted(units)[0]])
        if identifier not in refs:
            refs.append(identifier)
        return refs

    issue_rows = [row for row in (issue_doc.get("issues") or []) if isinstance(row, dict)]

    def issue_reason(*, string_id=None, module_id=None, fields=(), fallback):
        for row in issue_rows:
            if string_id is not None and row.get("string_id") != string_id:
                continue
            if module_id is not None and row.get("module_id") != module_id:
                continue
            text = row.get("resolution") or row.get("description") or row.get("question")
            if not isinstance(text, str) or not text.strip():
                continue
            kind = str(row.get("type") or "")
            field = str(row.get("field") or "")
            if fields and not any(name in kind or name == field for name in fields):
                continue
            return text.strip()
        return fallback

    topology_system = [row for row in topology.get("system_inverters") or [] if isinstance(row, dict)]
    inline_labels = [label for label in manifest.get("labels", ()) if label.get("mppt_basis") == "inline_label"]
    diagram_access_units = {resolve_unit(label["source_ref"]) for label in inline_labels}
    diagram_row_refs = defaultdict(list)
    diagram_note_refs = defaultdict(list)
    for row in topology_system:
        inverter_code = str(row.get("inverter_id") or "").strip().upper()
        for track in row.get("tracks") or []:
            if not isinstance(track, dict):
                continue
            source_ref = track.get("source_ref")
            if not isinstance(source_ref, dict):
                continue
            track_code = str(track.get("code") or "").strip().upper()
            ref = add_ref(source_ref, f"接入说明 {inverter_code} 的 {track_code} 行")
            if not ref:
                continue
            for label in track.get("strings") or []:
                if inverter_code and label:
                    diagram_note_refs[(inverter_code, str(label).strip().upper())].append(ref)
        for diagram_row in row.get("diagram_rows") or []:
            if not isinstance(diagram_row, dict):
                continue
            source_ref = diagram_row.get("source_ref")
            unit = resolve_unit(source_ref)
            if unit in units and "page" in units[unit]:
                diagram_access_units.add(unit)
            string_code = str(diagram_row.get("code") or "").strip().upper()
            if inverter_code and string_code and isinstance(source_ref, dict):
                ref = add_ref(source_ref, f"系统图 {inverter_code} 的 {string_code} 行")
                if ref:
                    diagram_row_refs[(inverter_code, string_code)].append(ref)

    survey = []
    for unit_id in sorted(units):
        engine_unit = next((engine for engine, unit in engine_units.items() if unit == unit_id), unit_id)
        decision = decisions.get(engine_unit) or decisions.get(unit_id)
        if not isinstance(decision, dict):
            decision = {}
            conversion_issues.append(f"{unit_id} 缺少引擎分类决定，按 reference 导出")
        roles = [role for role in (decision.get("roles") or []) if role in UNIT_ROLES]
        if not roles:
            roles = ["drawing"]
        if unit_id in diagram_access_units and "access" not in roles:
            roles.append("access")
        value = decision.get("decision")
        if value not in UNIT_DECISIONS:
            value = "reference"
        basis = decision.get("reason") or decision.get("basis") or "引擎分类"
        if not isinstance(basis, str) or not basis.strip():
            basis = "引擎分类"
        survey.append({"unit_id": unit_id, "roles": roles, "decision": value, "basis": basis,
                       "refs": [unit_evidence[unit_id]]})

    access_units = [row["unit_id"] for row in survey if "access" in row["roles"] and row["decision"] != "ignore"]
    if access_units:
        claims = [{"field": "access_diagram", "value": "present",
                   "refs": [unit_evidence[unit_id] for unit_id in access_units],
                   "basis": "引擎分类包含接入图纸单元"}]
    else:
        claims = [{"field": "access_diagram", "value": "absent",
                   "refs": [unit_evidence[survey[0]["unit_id"]]],
                   "basis": "引擎分类未包含接入图纸单元"}]

    topology_source: dict = _mapping(topology.get("source"))
    regions_by_id: dict = {}
    regions_by_unit = defaultdict(list)
    for row in topology_source.get("regions") or []:
        if not isinstance(row, dict):
            continue
        if row.get("region_id"):
            regions_by_id[row["region_id"]] = row
        if row.get("unit_id"):
            regions_by_unit[row["unit_id"]].append(row)
    regions_by_inventory_unit = defaultdict(list)
    for engine_unit, unit in engine_units.items():
        regions_by_inventory_unit[unit].extend(regions_by_unit.get(engine_unit, []))

    def module_outline(row, source_ref, unit):
        points = _points(row.get("polygon"))
        if points is None:
            return None
        if source_ref.get("coordinate_frame") == "pdf_display_pt":
            region: dict = _mapping(regions_by_id.get(source_ref.get("region_id")))
            if not region:
                candidates = regions_by_inventory_unit.get(unit) or []
                region = _mapping(candidates[0]) if candidates else {}
            frame = _box((units.get(unit) or {}).get("bbox"))
            page_height = region.get("page_height_pt", frame[3] if frame else None)
            if _number(page_height):
                offset = region.get("offset_x_pt", 0)
                offset = float(offset) if _number(offset) else 0.0
                points = [[x - offset, float(page_height) - y] for x, y in points]
        return points

    object_rows = []
    module_uid_to_local = {}
    module_id_to_local = {}
    module_raw = {}
    modules = topology.get("modules") or {}
    module_items = list(modules.values()) if isinstance(modules, dict) else modules if isinstance(modules, list) else []
    module_items = [row for row in module_items if isinstance(row, dict)]
    module_items.sort(key=lambda row: str(row.get("module_id") or row.get("module_uid") or ""))
    for row in module_items:
        raw_id = row.get("module_id") or row.get("module_uid")
        source_ref = row.get("source_ref") if isinstance(row.get("source_ref"), dict) else {}
        unit = resolve_unit(source_ref)
        polygon = module_outline(row, source_ref, unit)
        if polygon is None:
            conversion_issues.append(f"组件 {raw_id} 缺少有效多边形，未导出")
            continue
        original = row.get("original_code")
        observation = "光伏组件轮廓" + (f"，原图编号 {original}" if isinstance(original, str) and original else "")
        refs = refs_from(row, observation, unit)
        # A detail view can corroborate a module, but its coordinates belong to a different frame.
        unit = unit or evidence_by_id[refs[0]]["unit_id"]
        refs = [ref for ref in refs if evidence_by_id[ref]["unit_id"] == unit]
        ensure_polygon_ref(refs, polygon, unit)
        local = claim(str(raw_id) if raw_id else "module", "module")
        obj = {"id": local, "kind": "module", "refs": refs, "polygon": polygon}
        if isinstance(original, str) and original.strip():
            obj["original_code"] = original
        object_rows.append(obj)
        if row.get("module_uid"):
            module_uid_to_local[row["module_uid"]] = local
        if row.get("module_id"):
            module_id_to_local[row["module_id"]] = local
        module_raw[local] = raw_id

    strings = topology.get("strings") or []
    strings = [row for row in strings if isinstance(row, dict)]
    strings.sort(key=lambda row: str(row.get("string_id") or ""))
    string_metadata = []
    string_id_to_local = {}
    for row in strings:
        raw_id = row.get("string_id")
        if not isinstance(raw_id, str) or not raw_id.strip():
            conversion_issues.append("引擎组串缺少 string_id，未导出")
            continue
        source_ref = row.get("source_ref") if isinstance(row.get("source_ref"), dict) else {}
        unit = resolve_unit(source_ref)
        inferred = row.get("label_status") == "inferred"
        observation = row.get("label_evidence") or row.get("label_text") or "组串走线与标注"
        refs = refs_from(row, str(observation), unit)
        local = claim(raw_id, "string")
        obj = {"id": local, "kind": "string", "refs": refs}
        if inferred:
            inferred_code = raw_id.split("@", 1)[0]
            original = row.get("original_code")
            if isinstance(original, str) and original.strip():
                obj["original_code"] = original
            basis = row.get("label_evidence") or row.get("order_basis") or "引擎根据原图走线与接入关系推断"
            obj.update(label_status="inferred", inferred_code=inferred_code, label_basis=str(basis))
        else:
            original = row.get("original_code")
            if not isinstance(original, str) or not original.strip():
                original = raw_id if row.get("label_text") else None
            if original:
                obj["original_code"] = original
            if row.get("label_status") == "observed":
                obj["label_status"] = "observed"
        count = row.get("declared_module_count")
        if isinstance(count, int) and not isinstance(count, bool) and count > 0:
            obj["declared_module_count"] = count
        elif count is not None:
            conversion_issues.append(f"组串 {raw_id} 的声明块数 {count!r} 不是正整数，未导出")
        object_rows.append(obj)
        string_id_to_local[raw_id] = local
        string_metadata.append((row, obj))

    devices_doc: dict = _mapping(topology.get("devices"))
    device_rows = []
    for list_key, kind in (("inverters", "inverter"), ("mppts", "mppt"), ("terminals", "terminal")):
        items = devices_doc.get(list_key) or []
        if isinstance(items, list):
            for device in sorted((d for d in items if isinstance(d, dict)), key=lambda d: str(d.get("uid") or "")):
                if isinstance(device.get("uid"), str) and device["uid"].strip():
                    device_rows.append((kind, device))
    device_code = {device["uid"]: device.get("original_code") or device.get("code")
                   for _, device in device_rows}
    engine_relations: dict = _mapping(topology.get("relations"))
    parent_uid: dict = {}
    for name in ("mppt_inverters", "terminal_mppts"):
        for link in engine_relations.get(name) or []:
            if not isinstance(link, dict):
                continue
            target = _mapping(link.get("target"))
            if isinstance(link.get("source_uid"), str) and isinstance(target.get("target_uid"), str):
                parent_uid[link["source_uid"]] = target["target_uid"]

    manifest_source: dict = _mapping(manifest.get("source"))
    access_rows: list = _list(manifest.get("access_rows"))
    copied = _copied_access_rows(manifest, strings, device_code, parent_uid)
    copied.update(_duplicate_access_rows(manifest, strings, device_code, parent_uid))

    def equipment_refs(kind, device, code, parent_code, grandparent_code):
        codes = {str(value) for value in (device.get("original_code"), device.get("code"), code)
                 if isinstance(value, str) and value.strip()}
        raw: list = []
        if kind == "inverter":
            raw.extend(r["source_ref"] for r in inline_labels if r["inverter_id"] in codes)
            for row in manifest_source.get("device_inventory") or []:
                if isinstance(row, dict) and row.get("kind") == "inverter" and (
                        str(row.get("original_code")) in codes or str(row.get("key")) in codes):
                    raw.append(row.get("source_ref"))
            for row in manifest_source.get("inverter_groups") or []:
                if isinstance(row, dict) and str(row.get("inverter_id")) in codes:
                    raw.append(row.get("source_ref"))
            for row in manifest_source.get("system_inverters") or []:
                if isinstance(row, dict) and str(row.get("inverter_id")) in codes:
                    raw.extend(row.get("source_refs") or [])
            for row in topology_system:
                if str(row.get("inverter_id")) in codes:
                    raw.extend(row.get("source_refs") or [])
            for row in access_rows:
                if isinstance(row, dict) and str(row.get("inverter_id")) in codes:
                    raw.extend([row.get("source_ref"), row.get("inverter_source_ref"), row.get("block_source_ref")])
            for row in manifest_source.get("mppt_inventory") or []:
                if isinstance(row, dict) and str(row.get("inverter_id")) in codes:
                    raw.append(row.get("source_ref"))
        elif kind == "mppt":
            raw.extend(r["source_ref"] for r in inline_labels if r["inverter_id"] == parent_code and r["mppt"] in codes)
            for row in manifest_source.get("device_inventory") or []:
                if isinstance(row, dict) and row.get("kind") == "mppt" and str(row.get("original_code")) in codes:
                    if parent_code is None or parent_code in str(row.get("parent_key") or ""):
                        raw.append(row.get("source_ref"))
            for row in manifest_source.get("mppt_inventory") or []:
                if isinstance(row, dict) and str(row.get("mppt")) in codes and (
                        parent_code is None or str(row.get("inverter_id")) == parent_code):
                    raw.append(row.get("source_ref"))
            for row in topology_system:
                if parent_code is not None and str(row.get("inverter_id")) != parent_code:
                    continue
                for track in row.get("tracks") or []:
                    if isinstance(track, dict) and str(track.get("code")) in codes:
                        raw.extend([track.get("source_ref"), track.get("system_ref")])
            for row in access_rows:
                if isinstance(row, dict) and str(row.get("mppt")) in codes and (
                        parent_code is None or str(row.get("inverter_id")) == parent_code):
                    raw.extend([row.get("mppt_source_ref"), row.get("block_source_ref"), row.get("source_ref")])
        else:
            for row in manifest_source.get("device_inventory") or []:
                if isinstance(row, dict) and row.get("kind") == "terminal" and str(row.get("original_code")) in codes:
                    parent_key = str(row.get("parent_key") or "")
                    if parent_code is None or parent_key == parent_code or parent_key.endswith(parent_code):
                        raw.append(row.get("source_ref"))
            for row in manifest_source.get("terminal_inventory") or []:
                if isinstance(row, dict) and str(row.get("terminal")) in codes and (
                        parent_code is None or str(row.get("mppt")) == parent_code) and (
                        grandparent_code is None or str(row.get("inverter_id")) == grandparent_code):
                    raw.append(row.get("source_ref"))
            for row in access_rows:
                if isinstance(row, dict) and str(row.get("terminal")) in codes and (
                        parent_code is None or str(row.get("mppt")) == parent_code) and (
                        grandparent_code is None or str(row.get("inverter_id")) == grandparent_code):
                    raw.extend([row.get("terminal_source_ref"), row.get("usage_source_ref"),
                                row.get("label_source_ref"), row.get("source_ref")])
        observation = f"{kind} {code or ''}".strip()
        refs = []
        for ref in raw:
            identifier = add_ref(ref, observation)
            if identifier and identifier not in refs:
                refs.append(identifier)
        return refs

    device_local = {}
    device_meta = {}
    code_local = defaultdict(list)
    for kind, device in device_rows:
        uid = device["uid"]
        code = device.get("original_code") or device.get("code")
        parent_code = None
        grandparent_code = None
        parent = parent_uid.get(uid)
        if kind == "mppt":
            parent_code = device_code.get(parent)
        elif kind == "terminal":
            parent_code = device_code.get(parent)
            grandparent_code = device_code.get(parent_uid.get(parent)) if parent else None
        refs = equipment_refs(kind, device, code, parent_code, grandparent_code)
        if not refs:
            unit = sorted(units)[0]
            refs = [unit_evidence[unit]]
            conversion_issues.append(f"{kind} {code or uid} 缺少原图定位证据，已引用整页")
        local = claim(uid, kind)
        obj = {"id": local, "kind": kind, "refs": refs}
        if (device.get("code_source") != "generated" and isinstance(device.get("original_code"), str)
                and device["original_code"].strip()):
            obj["original_code"] = device["original_code"]
        if kind == "inverter":
            for field in ("name", "model"):
                value = device.get(field)
                if isinstance(value, str) and value.strip():
                    obj[field] = value
        usage = device.get("usage_status")
        if usage in {"used", "unused", "unknown"}:
            obj["usage_status"] = usage
        geometry = device.get("geometry")
        if isinstance(geometry, dict) and geometry.get("polygon") is not None:
            polygon = _points(geometry["polygon"])
            if polygon is None:
                conversion_issues.append(f"{kind} {code or uid} 的几何多边形无效，未导出")
            else:
                unit = evidence_by_id[refs[0]]["unit_id"]
                refs = [ref for ref in refs if evidence_by_id[ref]["unit_id"] == unit] or [refs[0]]
                ensure_polygon_ref(refs, polygon, unit)
                obj["refs"] = refs
                obj["polygon"] = polygon
        object_rows.append(obj)
        device_local[uid] = local
        device_meta[uid] = (kind, device, local)
        if isinstance(code, str) and code.strip():
            code_local[kind, code].append(local)

    object_refs = {row["id"]: row["refs"] for row in object_rows}
    object_by_id = {row["id"]: row for row in object_rows}
    relation_rows: list[dict] = []
    gap_rows = []
    gap_keys = set()

    def add_gap(target, field, refs, candidates, attempts, reason):
        key = (target, field)
        if key in gap_keys:
            return
        gap_keys.add(key)
        gap_rows.append({"target": target, "field": field, "refs": list(refs), "candidates": list(candidates),
                         "attempts": list(attempts), "reason": reason})

    def evidence_union(*groups):
        result = []
        for refs in groups:
            for ref in refs or []:
                if ref not in result:
                    result.append(ref)
        return result or [unit_evidence[sorted(units)[0]]]

    series_by_uid: dict[Any, dict] = {link.get("string_uid"): link for link in engine_relations.get("series") or []
                                      if isinstance(link, dict)}
    connection_by_uid: dict[Any, dict] = {
        link.get("string_uid"): link for link in engine_relations.get("string_connections") or []
        if isinstance(link, dict)}
    connection_rows: dict[Any, dict] = {
        row.get("string_id"): row for row in topology.get("connection_observations") or [] if isinstance(row, dict)}
    routes = {r["route_id"]: r for r in _list(manifest.get("routes")) if isinstance(r, dict) and r.get("route_id")}
    page_routes = defaultdict(list)
    for route in routes.values():
        unit = resolve_unit(route.get("source_ref"))
        if unit in units and "page" in units[unit] and route.get("source_polyline_pt"):
            page_routes[unit].append(route)
    directions = {}
    for unit, paths in page_routes.items():
        from pv_topology.engineering.wiring import endpoint_polarity
        from pv_topology.extract.sources import pdf_page

        source = units[unit]
        if source["source_id"] not in pdf_cache or not any(r.get("direction_basis") == "canonical" for r in paths):
            continue
        page = pdf_cache[source["source_id"]][source["page"] - 1]
        signs = endpoint_polarity(pdf_page(page, True, drawings=[]), [r["source_polyline_pt"] for r in paths])
        for i, r in enumerate(paths):
            directions[r["route_id"]] = signs[i]["direction"]
    count_conflicts = {issue["string_id"]: issue for issue in issue_rows
                       if issue.get("type") == "access_table_count_conflict" and issue.get("string_id")}
    capacity_conflicts = {entry["inverter_id"]: entry for issue in issue_rows
                          if issue.get("reason") == "inverter_capacity_disagreement" for entry in issue["capacities"]}
    claimed = {module_id_to_local[mid] for row in strings for mid in row.get("member_ids") or []
               if mid in module_id_to_local}
    supported = {module_id_to_local[mid] for row in strings if row.get("membership_reverse_status") == "supported"
                 for mid in row.get("member_ids") or [] if mid in module_id_to_local}
    by_unit = defaultdict(list)
    for obj in object_rows:
        if obj["kind"] == "module":
            by_unit[evidence_by_id[obj["refs"][0]]["unit_id"]].append(obj)

    for row, string_object in string_metadata:
        local = string_object["id"]
        raw_id = row["string_id"]
        route = routes.get(row.get("route_id"), {})
        unit = resolve_unit(route.get("source_ref"))
        canonical = route.get("direction_basis") == "canonical" and unit in units
        direction = directions.get(row.get("route_id")) if canonical else None
        # With signed endpoints a mismatched traversal must reach the independent edge check.
        unsigned = canonical and not direction
        string_refs = object_refs[local]
        member_ids = [module_id_to_local[mid] for mid in row.get("member_ids") or [] if mid in module_id_to_local]
        members = sorted(set(member_ids))
        relation = series_by_uid.get(row.get("string_uid")) or {}
        membership = _mapping(relation.get("membership"))
        membership_ok = membership.get("status") == "confirmed" and bool(members)
        registration = None
        conflict = count_conflicts.get(raw_id)
        if unsigned and "page" in units[unit] and not membership_ok and not conflict:
            table = _remaining_trace(row, route, members, by_unit[unit], supported, access_rows)
            if table:
                basis = (f"同页其余已核组件扣除后，唯一剩余的 {len(members)} 块均有原图走线穿过内部，"
                         "与接入表块数和提取成员一致。原先逐线反查未能单独判定归属。")
                membership_ok = True
                membership = dict(method="computed", basis=basis)
                string_refs = evidence_union(string_refs, refs_from(table, basis, unit))
        if (membership_ok and unsigned and "page" in units[unit] and conflict and len(conflict["candidate_counts"]) == 1
                and conflict.get("declared_count") in (None, conflict["candidate_counts"][0])):
            from shapely import Polygon
            from pv_topology.engineering.route_registration import register_serpentine

            cells = by_unit[unit]
            registration = register_serpentine(route["source_polyline_pt"], [Polygon(c["polygon"]) for c in cells],
                                               conflict["candidate_counts"][0])
            if registration:
                trace = [cells[i]["id"] for i in registration.indices]
                if not set(members) < set(trace) or (set(trace) - set(members)) & claimed:
                    registration = None
                else:
                    members = sorted(trace)
                    claimed.update(members)
                    dx, dy = registration.offset
                    basis = (f"接入表 {len(trace)} 块，原线直接穿过 {len(member_ids)} 块。"
                             f"端点及全部折点按组件中心唯一平移 ({dx:.3f}, {dy:.3f}) pt，"
                             f"校正后各组件中心至线最大距离 {registration.max_residual:.3f} pt")
                    membership = dict(membership, method="computed", basis=basis)
                    string_refs = evidence_union(string_refs, refs_from(conflict, basis, unit))
                    # Restore only the count printed in the uniquely located access row.
                    cells_by_id = [cell for cell in access_rows if "".join(cell["string_id"].split()) == raw_id]
                    if (len(cells_by_id) == 1 and cells_by_id[0].get("count") == len(trace)
                            and cells_by_id[0].get("count_source_ref") and "declared_module_count" not in string_object):
                        cell = cells_by_id[0]
                        count_ref = add_ref(cell["count_source_ref"], f"接入表 {raw_id} 的组件数量 {cell['count']}")
                        if count_ref:
                            string_object["declared_module_count"] = cell["count"]
                            string_object["refs"] = evidence_union(string_refs, [count_ref])
        if (membership_ok and not registration and conflict and len(conflict["candidate_counts"]) == 1
                and conflict.get("traced_count") == len(members) != conflict["candidate_counts"][0]):
            printed = f"接线图标注 {conflict['declared_count']} 块，" if conflict.get("declared_count") else ""
            basis = (f"接入表标注 {conflict['candidate_counts'][0]} 块，{printed}"
                     f"按连续走线实际穿越的 {len(members)} 块记录成员，保留数量差异。")
            membership = dict(membership, basis=basis)
            string_refs = evidence_union(string_refs, refs_from(conflict, basis, unit))
        member_refs = evidence_union(string_refs, *(object_refs[module] for module in members))
        member_basis = membership.get("basis") or "引擎组串成员"
        series_id = claim(f"series:{local}", "series")
        if membership_ok:
            membership_row = _judgment(members, "confirmed", _method(membership.get("method"), "computed"),
                                       member_basis, member_refs)
        else:
            membership_basis = issue_reason(string_id=raw_id, fields=("member", "route"), fallback=member_basis)
            membership_row = _judgment(None, "unresolved", _method(membership.get("method"), "computed"),
                                       membership_basis, member_refs)
            add_gap(series_id, "membership", member_refs, members,
                    ["引擎提取与反向走线核验"], membership_basis)
        ordered = [module_id_to_local[mid] for mid in row.get("ordered_module_ids") or []
                   if mid in module_id_to_local]
        order = _mapping(relation.get("order"))
        if registration:
            ordered = trace
        if direction == "reverse" and not unsigned:
            ordered.reverse()
        order_ok = (not unsigned and order.get("status") == "confirmed" and ordered
                    and set(ordered) == set(members) and len(ordered) == len(members))
        edges = []
        if membership_ok and not unsigned:
            for pair in row.get("edges") or []:
                if not isinstance(pair, (list, tuple)) or len(pair) != 2:
                    continue
                start, end = module_id_to_local.get(pair[0]), module_id_to_local.get(pair[1])
                if start is None or end is None:
                    continue
                if direction == "reverse":
                    start, end = end, start
                edges.append({"from": start, "to": end,
                              "refs": evidence_union(string_refs, object_refs[start], object_refs[end])})
        if order_ok and sorted((edge["from"], edge["to"]) for edge in edges) != sorted(zip(ordered, ordered[1:])):
            order_ok = False
        if order_ok:
            order_basis = order.get("basis") or "引擎组串走线顺序"
            if direction:
                order_basis = "依据原图走线两端唯一匹配的正、负极标记，按正极至负极排列"
            order_row = _judgment(ordered, "confirmed", _method(order.get("method"), "computed"),
                                  order_basis, member_refs)
        else:
            order_basis = issue_reason(string_id=raw_id, fields=("order", "sequence", "route"),
                                       fallback=order.get("basis") or "引擎未能确认完整串联顺序")
            if unsigned:
                order_basis = "原线的几何遍历方向未获端点正负极证实，保留无向候选路径"
            order_row = _judgment(None, "unresolved", _method(order.get("method"), "reasoned"),
                                  order_basis, member_refs)
            add_gap(series_id, "order", member_refs, ordered or members,
                    ["引擎提取与反向走线核验"], order_basis)
        relation_rows.append({"id": series_id, "kind": "series", "subject": local,
                              "membership": membership_row, "order": order_row, "edges": edges})

        link = connection_by_uid.get(row.get("string_uid")) or {}
        connection_row = connection_rows.get(raw_id, {})
        if (correction := copied.get(raw_id)) and all(
                _mapping(link.get(level)).get("target_uid") in (None, correction[level])
                for level in ("inverter", "mppt", "terminal")) and not _mapping(link.get("connection_order")).get("value"):
            basis = (f"接入表原印 {correction['original']}，整组前缀与其他逆变器重复。依据独立逆变器栏、"
                     f"接线图完整串号 {raw_id}、同组后缀及有效端子读序推断，原印差异保留。")
            if correction.get("duplicate"):
                basis = (f"接入表有重号，本行原印 {correction['original']}。按有效端子读序，逐行核对接线图"
                         f"独立标注的串号、MPPT 和块数，唯一对应 {raw_id}，有效排名 {correction['rank']}。")
            ref = add_ref(correction["ref"], basis)
            string_refs = evidence_union(string_refs, [ref])
            link = {level: dict(target_uid=correction[level], status="confirmed", method="reasoned", basis=basis)
                    for level in ("inverter", "mppt", "terminal")}
            link["connection_order"] = dict(value=correction["rank"], status="confirmed", method="reasoned", basis=basis)
        conn_id = claim(f"connection:{local}", "connection")
        judgments = {}
        for level, target_kind in (("inverter", "inverter"), ("mppt", "mppt"), ("terminal", "terminal")):
            source = _mapping(link.get(level)) or None
            basis = "引擎接入关系"
            method = "computed"
            confirmed_target: str | None = None
            candidates = []
            if source is not None:
                basis = source.get("basis") or basis
                method = _method(source.get("method"), "observed" if basis.startswith("access_table") else "computed")
                uid = source.get("target_uid")
                if source.get("status") == "confirmed" and isinstance(uid, str) and uid in device_meta:
                    kind, _, local_target = device_meta[uid]
                    if kind == target_kind:
                        confirmed_target = local_target
                for candidate in source.get("candidates") or []:
                    if isinstance(candidate, str) and candidate in device_meta:
                        kind, _, local_candidate = device_meta[candidate]
                        if kind == target_kind and local_candidate not in candidates:
                            candidates.append(local_candidate)
            else:
                code = connection_row.get(f"{level}_id")
                basis = connection_row.get(f"{level}_basis") or basis
                method = _method(None, "observed" if basis.startswith("access_table") else "reasoned")
                status = connection_row.get(f"{level}_status")
                if status == "confirmed" and isinstance(code, str):
                    matches = code_local.get((target_kind, code), [])
                    if len(matches) == 1:
                        confirmed_target = matches[0]
                if isinstance(code, str):
                    candidates = list(code_local.get((target_kind, code), []))
            if confirmed_target is not None:
                relation_refs = evidence_union(string_refs, object_refs.get(confirmed_target, []))
                if level == "inverter" and (discrepancy := capacity_conflicts.get(device_code.get(confirmed_target))):
                    basis += (f"。设计配置 {discrepancy['design_kwp']} kWp，系统图 {discrepancy['system_kwp']} kWp。"
                              "按接线图确认归属，容量差异保留。")
                    sources = dict(source_ref=discrepancy["design_ref"], source_refs=discrepancy["system_refs"])
                    relation_refs = evidence_union(relation_refs, refs_from(sources, basis))
                judgment = _judgment(confirmed_target, "confirmed", method, basis, relation_refs)
                candidates = []
            else:
                reason = issue_reason(string_id=raw_id, fields=(level,), fallback=basis)
                judgment = _judgment(None, "unresolved", method, reason, evidence_union(string_refs))
            judgments[level] = judgment
            if judgment["status"] == "unresolved":
                add_gap(conn_id, level, judgment["refs"], candidates,
                        ["引擎提取与接入表核对"], judgment["basis"])
        connection_payload = {"id": conn_id, "kind": "string_connections", "subject": local, **judgments}
        position = _mapping(link.get("connection_order")) or None
        if position is None and access_units:
            position = {"basis": "接入图未确定有效接入顺序", "method": "observed"}
        if position is not None:
            inverter_object = object_by_id.get(judgments["inverter"]["value"], {})
            inverter_code = str(
                inverter_object.get("original_code") or inverter_object.get("inferred_code") or ""
            ).strip().upper()
            string_code = str(
                string_object.get("original_code") or string_object.get("inferred_code")
                or raw_id.split("@", 1)[0]
            ).strip().upper()
            row_refs = diagram_row_refs.get((inverter_code, string_code), [])
            row_ref = row_refs[0] if len(row_refs) == 1 else None
            note_refs = diagram_note_refs.get((inverter_code, string_code), [])
            note_ref = note_refs[0] if len(note_refs) == 1 else None
            position_refs = evidence_union(
                string_refs, claims[0]["refs"], [row_ref] if row_ref else [],
                [note_ref] if note_ref else [],
            )
            pos_basis = position.get("basis") or "原图接入端读序"
            pos_method = _method(position.get("method"), "computed")
            pos_value = position.get("value") if position.get("status") == "confirmed" else None
            if (isinstance(pos_value, int) and not isinstance(pos_value, bool) and pos_value > 0
                    and judgments["inverter"]["status"] == "confirmed"):
                connection_payload["connection_order"] = {
                    "value": pos_value, "status": "confirmed", "method": pos_method, "basis": pos_basis,
                    "refs": position_refs, "direction": "按原图接入端读序"}
            else:
                reason = issue_reason(string_id=raw_id, fields=("connection_order", "access"), fallback=pos_basis)
                connection_payload["connection_order"] = {
                    "value": None, "status": "unresolved", "method": pos_method, "basis": reason,
                    "refs": position_refs}
                add_gap(conn_id, "connection_order", connection_payload["connection_order"]["refs"], [],
                        ["引擎提取与接入表核对"], reason)
        relation_rows.append(connection_payload)

    if copied:
        ports = {row["terminal"]["value"] for row in relation_rows
                 if row["kind"] == "string_connections" and row["subject"] in copied}
        for obj in object_rows:
            if obj["id"] in ports:
                obj["usage_status"] = "used"

    parent_links: dict[tuple[str, str], dict] = {}
    for name in ("mppt_inverters", "terminal_mppts"):
        for link in engine_relations.get(name) or []:
            if isinstance(link, dict) and isinstance(link.get("source_uid"), str):
                parent_links[name, link["source_uid"]] = link
    for uid, (kind, _device, local) in sorted(device_meta.items()):
        if kind not in {"mppt", "terminal"}:
            continue
        relation_kind = "mppt_inverters" if kind == "mppt" else "terminal_mppts"
        target_kind = "inverter" if kind == "mppt" else "mppt"
        link = parent_links.get((relation_kind, uid)) or {}
        target = _mapping(link.get("target"))
        relation_id = claim(f"{relation_kind}:{local}", relation_kind)
        subject_refs = object_refs[local]
        value = None
        uid_target = target.get("target_uid")
        if target.get("status") == "confirmed" and isinstance(uid_target, str) and uid_target in device_meta:
            kind_target, _, local_target = device_meta[uid_target]
            if kind_target == target_kind:
                value = local_target
        candidates = []
        for candidate in target.get("candidates") or []:
            if isinstance(candidate, str) and candidate in device_meta:
                kind_candidate, _, local_candidate = device_meta[candidate]
                if kind_candidate == target_kind and local_candidate not in candidates:
                    candidates.append(local_candidate)
        basis = target.get("basis") or ("引擎确认上级设备" if value else "引擎未确认上级设备")
        method = _method(target.get("method"), "computed" if value else "reasoned")
        if value is None:
            basis = issue_reason(fields=(target_kind, "parent"), fallback=basis)
        target_judgment = _judgment(value, "confirmed" if value is not None else "unresolved", method, basis,
                                    evidence_union(subject_refs, object_refs.get(value, []) if value else []))
        relation_rows.append({"id": relation_id, "kind": relation_kind, "subject": local,
                              "target": target_judgment})
        if value is None:
            add_gap(relation_id, "target", target_judgment["refs"], candidates,
                    ["引擎提取与原图上级核对"], basis)

    owned: set[str] = set()
    member_strings = defaultdict(list)
    for row, string_object in string_metadata:
        for module_id in row.get("member_ids") or []:
            if module_id in module_id_to_local:
                member_strings[module_id_to_local[module_id]].append(string_object["id"])
    for relation in relation_rows:
        if relation["kind"] == "series" and relation["membership"]["status"] == "confirmed":
            owned.update(relation["membership"]["value"] or [])
    for local, raw in sorted(module_raw.items(), key=lambda item: item[0]):
        if local in owned:
            continue
        candidates = []
        for string_local in member_strings.get(local, []):
            if string_local not in candidates:
                candidates.append(string_local)
        reason = issue_reason(module_id=raw, fallback="引擎未将组件归入组串") if isinstance(raw, str) else "引擎未将组件归入组串"
        add_gap(local, "membership", object_refs[local], candidates, ["引擎提取与组件归属核对"], reason)

    facts = {"schema": "drawing-facts/1", "inventory_id": inventory.inventory_id, "parent": None,
             "survey": survey, "evidence": evidence_rows, "objects": object_rows,
             "relations": relation_rows, "claims": claims, "gaps": gap_rows,
             "computations": []}
    summary = {
        "modules": sum(1 for row in object_rows if row["kind"] == "module"),
        "strings": sum(1 for row in object_rows if row["kind"] == "string"),
        "inverters": sum(1 for row in object_rows if row["kind"] == "inverter"),
        "mppts": sum(1 for row in object_rows if row["kind"] == "mppt"),
        "terminals": sum(1 for row in object_rows if row["kind"] == "terminal"),
        "evidence": len(evidence_rows),
    }
    return {"facts": facts, "summary": summary, "unresolved": len(gap_rows),
            "conversion_issues": conversion_issues}
