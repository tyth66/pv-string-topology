"""Reconcile a published drawing, device mapping and actual projection against withheld member sets."""

from collections import Counter
import json
from pathlib import Path
from math import dist, isfinite
from typing import Any

from pv_topology.contracts.association import project, project_space
from pv_topology.evaluation.association import evaluate_association


def _reference(spec, sources):
    if not isinstance(spec, dict) or not isinstance(spec.get("original_code"), str) or not spec["original_code"].strip():
        raise ValueError("Missing original_code in delivery truth")
    if spec.keys() - {"original_code", "page", "layout", "source_sha256", "centers", "tolerance"}:
        raise ValueError("Unknown delivery truth fields")
    source = spec.get("source_sha256")
    if source is None and len(sources) == 1:
        source = next(iter(sources.values()))
    if source not in sources.values():
        raise ValueError("Delivery truth must identify a drawing source")
    page, layout = spec.get("page"), spec.get("layout")
    if not ((type(page) is int and page > 0 and layout is None) or
            (page is None and isinstance(layout, str) and layout.strip())):
        raise ValueError("Delivery truth needs one page or layout")
    points = spec.get("centers")
    if not isinstance(points, list) or not points or not all(
        isinstance(p, list) and len(p) == 2 and all(type(x) in (int, float) and isfinite(x) for x in p)
        for p in points
    ) or len(set(map(tuple, points))) != len(points):
        raise ValueError("Invalid or repeated delivery centers")
    tolerance = spec.get("tolerance", 0)
    if type(tolerance) not in (int, float) or not isfinite(tolerance) or tolerance < 0:
        raise ValueError("Invalid delivery truth tolerance")
    return (source, page, layout), points, tolerance


def validate_delivery_truth(truth, inventory, input_digests):
    if not isinstance(truth, dict) or not truth:
        raise ValueError("Expected delivery truth keyed by active device string")
    active = {s["id"] for inv in inventory.inverters for m in inv["mppts"] for s in m["strings"] if s["isMain"]}
    if not truth.keys() <= active:
        raise ValueError("Delivery truth must reference active device strings")
    for spec in truth.values():
        _reference(spec, input_digests)


def _score(snapshot, ports, truth, rows):
    sources = {s["uid"]: s["sha256"] for s in snapshot.evidence["sources"]}
    frames = {u["frame_uid"]: (sources[u["source_uid"]], u["page"], u["layout"])
              for u in snapshot.evidence["units"]}
    geometry = {m["uid"]: m["geometry"] for m in snapshot.topology["modules"]}
    wrong, missing = [], []
    for target, spec in sorted(truth.items()):
        unit, expected, tolerance = _reference(spec, sources)
        if unit not in frames.values():
            raise ValueError("Unknown original page or layout in delivery truth")
        link = ports[target]["association"]
        if not link["module_uids"]:
            missing.append(target)
            if link["status"] == "confirmed":
                rows[link["drawing_string_uid"]]["independent_result"] = "missing"
            continue
        hits: Counter[int] = Counter()
        for mid in link["module_uids"]:
            g = geometry[mid]
            if not g or frames[g["coordinate_frame_uid"]] != unit:
                continue
            center = tuple(sum(axis)/len(axis) for axis in zip(*g["polygon"]))
            matches = [index for index, p in enumerate(expected) if dist(center, p) <= tolerance]
            if len(matches) == 1:
                hits[matches[0]] += 1
        exact = (link["original_code"] == spec["original_code"] and len(link["module_uids"]) == len(expected)
                 and len(hits) == len(expected))
        rows[link["drawing_string_uid"]]["independent_result"] = "correct" if exact else "wrong"
        if not exact:
            wrong.append(target)
    return dict(expected=len(truth), correct=len(truth) - len(wrong) - len(missing), wrong=wrong, missing=missing,
                unscored_attachments=sum(bool(p["association"]["module_uids"]) for k, p in ports.items() if k not in truth))


def assess_delivery(snapshot, inventory, mapping, projection, *, drawing_version, truth=None):
    """Measure the same string through each stage without promoting declarations or candidate paths."""
    if mapping["drawing_version"] != drawing_version or project(mapping, snapshot, inventory) != projection:
        raise ValueError("Delivery version or device projection mismatch")
    coverage = evaluate_association(mapping, projection)["coverage"]
    ports = {s["id"]: s for inv in projection["inverters"] for m in inv["mppts"] for s in m["strings"]}
    reverse = project_space(mapping, snapshot)["modules"]
    relations = snapshot.topology["relations"]
    connections = {c["string_uid"]: c for c in relations["string_connections"]}
    rows: dict[str, Any] = {}
    for series in relations["series"]:
        sid = series["string_uid"]
        row = mapping["strings"][sid]
        link = connections[sid]
        parent = mapping["inverters"].get(row["drawing_inverter_uid"])
        target = row["device_string_id"]
        attached = (ports[target]["association"]["module_uids"] or []) if target else []
        if any(reverse[m]["drawing_string_uid"] != sid or reverse[m]["device_string_id"] != target
               for m in attached):
            raise ValueError(f"Reverse attachment mismatch for {sid}")
        checks = {**series.get("source_checks", {}), **link.get("source_checks", {})}
        verified = (checks.get("membership") == series.get("membership_reverse_status") == "supported"
                    and series["membership"]["status"] == "confirmed")
        owner = (checks.get("inverter") == "supported" and link["inverter"]["status"] == "confirmed"
                 and link["inverter"]["target_uid"] == row["drawing_inverter_uid"])
        unique = bool(parent and parent["status"] == "confirmed")
        gaps = []
        if not verified:
            gaps.append("membership_" + checks.get("membership", "not_checked"))
        if not row["drawing_inverter_uid"]:
            gaps.append("drawing_inverter_unassigned")
        elif not owner:
            gaps.append("drawing_inverter_" + checks.get("inverter", "not_checked"))
        if not unique:
            gaps.append("device_inverter_unresolved")
        if not target:
            gaps.append("device_string_" + row["status"])
        if not attached:
            gaps.append("no_attachment")
        rows[sid] = dict(
            original_code=row["original_code"], declared_membership=series["membership"]["status"],
            declared_parent=link["inverter"]["status"], source_checks=checks, supported_membership=verified,
            supported_parent=owner, drawing_inverter_uid=row["drawing_inverter_uid"],
            device_inverter_id=parent["device_inverter_id"] if parent else None, device_inverter_unique=unique,
            device_string_id=target, device_mppt_no=row.get("device_mppt_no"), candidate_paths=len(row["candidates"]),
            method=row.get("method"), drawing_string_no=row["drawing_string_no"], active_rank=row.get("active_rank"),
            connection_order=row["connection_order"], mppt_connection_order=row["mppt_connection_order"],
            first_gap=next(iter(gaps), None), gaps=gaps, attached_module_uids=attached,
            independent_result="unscored",
        )
    scored = None
    if truth is not None:
        validate_delivery_truth(truth, inventory, {s["uid"]: s["sha256"] for s in snapshot.evidence["sources"]})
        scored = _score(snapshot, ports, truth, rows)
    return dict(
        drawing_version=drawing_version, mapping_id=mapping["mapping_id"], device_version=inventory.version,
        drawing_status=snapshot.report["status"], mapping_status=mapping["status"],
        drawing=dict(total=len(rows), supported_membership=sum(r["supported_membership"] for r in rows.values()),
                     supported_parent=sum(r["supported_parent"] for r in rows.values()),
                     supported_without_parent=sum(r["supported_membership"] and not r["drawing_inverter_uid"]
                                                  for r in rows.values()),
                     unique_device_parent=sum(r["device_inverter_unique"] for r in rows.values())),
        devices=dict(active=coverage["active_strings"], idle=coverage["idle_strings"],
                     confirmed=coverage["confirmed_strings"], attached_modules=coverage["attached_modules"],
                     strings_with_members=sum(bool(r["attached_module_uids"]) for r in rows.values())),
        first_gaps=dict(Counter(r["first_gap"] for r in rows.values() if r["first_gap"])),
        all_gaps=dict(Counter(gap for r in rows.values() for gap in r["gaps"])),
        strings=rows, score=scored,
    )


def main():
    """Audit saved downloads without starting a model or fetching device data."""
    import argparse
    from pv_topology.contracts.bundle import read_bundle
    from pv_topology.contracts.device_snapshot import read_devices

    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("bundle", "devices", "mapping", "projection"):
        parser.add_argument(name, type=Path)
    parser.add_argument("--truth", type=Path, help="Cold-start truth document with a delivery section")
    args = parser.parse_args()
    bundle = json.loads(args.bundle.read_bytes())
    raw = json.loads(args.devices.read_bytes())
    report = assess_delivery(
        read_bundle(bundle), read_devices(raw, str(raw["plant_id"])),
        json.loads(args.mapping.read_bytes()), json.loads(args.projection.read_bytes()),
        drawing_version=bundle["manifest.json"]["version"],
        truth=json.loads(args.truth.read_bytes())["delivery"] if args.truth else None,
    )
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
