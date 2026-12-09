"""Attach source-located string labels reviewed by the agent."""
from pathlib import Path

from evidence_refs import is_locator, matches_ref, route_ref
from inspect_source import source_info
from source_locators import SourceLocators, independent_device_location
from string_ids import rename_issue_ids


REVIEWED_PDF_BBOX_TOLERANCE_PT = 0.001


def verify_reviewed_labels(profile, base=None):
    rows = profile.get("reviewed_labels", [])
    if not isinstance(rows, list):
        raise ValueError("reviewed_labels must be a list")
    seen = set()
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("Each reviewed label must be an object")
        for key in ("string_id", "label_text", "association_basis"):
            if not isinstance(row.get(key), str) or not row[key].strip():
                raise ValueError(f"Reviewed label needs a nonempty {key}")
        sid = row["string_id"].strip()
        if sid in seen:
            raise ValueError(f"Duplicate reviewed label string_id: {sid}")
        seen.add(sid)
        if row.get("group_id") is not None and (not isinstance(row["group_id"], str) or not row["group_id"].strip()):
            raise ValueError("Reviewed label group_id must be a nonempty string or null")
        count = row.get("count", row.get("expected_count"))
        if count is not None and (type(count) is not int or count < 1):
            raise ValueError("Reviewed label count must be a positive integer")
        for key in ("mppt", "terminal", "inverter_id"):
            if row.get(key) is not None and (not isinstance(row[key], str) or not row[key].strip()):
                raise ValueError(f"Reviewed label {key} must be a nonempty string or null")
        if not row.get("route_string_id") and not isinstance(row.get("route_ref"), dict):
            raise ValueError("Reviewed label needs route_string_id or route_ref")
        if isinstance(row.get("route_ref"), dict) and not is_locator(row["route_ref"]):
            raise ValueError("Reviewed label route_ref needs a source locator")
        for name in ("access_ref", "device_ref"):
            if row.get(name) is not None and not is_locator(row[name]):
                raise ValueError(f"Reviewed label {name} needs a page/bbox or CAD handles")
        if isinstance(row.get("access_block_ref"), dict) and not is_locator(row["access_block_ref"]):
            raise ValueError("Reviewed label access_block_ref needs a page/bbox or CAD handles")
        ref = row.get("source_ref")
        if not isinstance(ref, dict) or not is_locator(ref):
            raise ValueError("Reviewed label source_ref needs a page/bbox, CAD handles, or image crop")
        for name in ("source_ref", "route_ref", "access_ref", "access_block_ref", "device_ref"):
            candidate = row.get(name)
            if not isinstance(candidate, dict) or "file" not in candidate:
                continue
            if not isinstance(candidate["file"], str) or not candidate["file"].strip():
                raise ValueError(f"Reviewed label {name}.file must be a nonempty path")
            path = Path(candidate["file"])
            if base is not None:
                path = (base / path).resolve()
            identity = source_info(path)
            recorded = candidate.get("sha256")
            if recorded is not None and recorded != identity["sha256"]:
                raise ValueError(f"Reviewed label source has changed: {path}. "
                                 "Review it and apply --profile again.")
            candidate.update(identity)


def _find_route(manifest, row):
    route_id = row.get("route_string_id")
    if route_id:
        for route in manifest["routes"]:
            if route.get("string_id") == route_id:
                return route
    expected = row.get("route_ref")
    if isinstance(expected, dict):
        for route in manifest["routes"]:
            observed = route_ref(route, manifest["source"])
            if observed and matches_ref(expected, observed):
                return route
    return None


def _drop_route_issue(issue, route, manifest):
    description = issue.get("description")
    if not description or "no uniquely matched string label" not in description:
        return False
    observed = issue.get("source_ref")
    expected = route_ref(route, manifest["source"])
    if not observed or not expected:
        return False
    return matches_ref(expected, observed)


def _reviewed_repeat(issue, row, route_string_id):
    return ("repeats on separate cable paths" in issue.get("description", "")
            and issue.get("string_id") == route_string_id
            and bool(row.get("group_id")))


def _drop_label_issue(issue, row, route_string_id, source):
    description = issue.get("description", "")
    if "label or cable match requires review" not in description and not _reviewed_repeat(issue, row, route_string_id):
        return False
    observed = issue.get("source_ref")
    reviewed = row["source_ref"]
    if not isinstance(observed, dict):
        return False
    if "page" in observed and "page" in reviewed:
        identity = ("file", "sha256")
        if any(ref.get(key) not in (None, source.get(key)) for ref in (reviewed, observed) for key in identity):
            return False
        observed = {key: value for key, value in observed.items() if key not in identity}
        reviewed = {key: value for key, value in reviewed.items() if key not in identity}
    return (matches_ref(reviewed, observed, bbox_tolerance=REVIEWED_PDF_BBOX_TOLERANCE_PT)
            or matches_ref(observed, reviewed, bbox_tolerance=REVIEWED_PDF_BBOX_TOLERANCE_PT))


def apply_reviewed_labels(manifest, rows):
    if not rows:
        return manifest
    labels = {label["string_id"]: label for label in manifest["labels"]}
    locators = SourceLocators(manifest["source"])
    renames = {}
    for row in rows:
        sid = row["string_id"]
        route = _find_route(manifest, row)
        if route is None:
            existing = labels.get(sid)
            if existing and matches_ref(row.get("source_ref"), existing.get("source_ref")):
                continue
            raise ValueError(f"Reviewed label {sid} has no matching route")
        old_sid = route["string_id"]
        repeats = [issue for issue in manifest["unresolved"] if _reviewed_repeat(issue, row, old_sid)]
        device_ref = row.get("device_ref") or row.get("access_ref")
        if repeats:
            try:
                if (device_ref is None or not any(_drop_label_issue(issue, row, old_sid, manifest["source"])
                                                  for issue in repeats)):
                    raise ValueError("Record both the original printed label and an independent device locator.")
                printed = locators.resolve(row["source_ref"])
                corroborating = locators.resolve(device_ref)
                if not independent_device_location(printed, corroborating):
                    raise ValueError("Device locator must identify separate evidence from the printed label.")
            except (OSError, ValueError) as exc:
                for issue in repeats:
                    issue["ownership_candidate"] = {key: row[key] for key in ("string_id", "group_id", "association_basis")}
                    issue["device_evidence_issue"] = str(exc)
                continue
        old_label = None
        if old_sid != sid:
            if sid in labels:
                raise ValueError(f"Reviewed label {sid} duplicates an existing label")
            old_label = labels.pop(old_sid, None)
            if old_label is not None:
                manifest["labels"].remove(old_label)
            route["string_id"] = sid
            renames[old_sid] = sid
        label = labels.get(sid)
        if label is None:
            if old_label is not None:
                label = old_label
                label["string_id"] = sid
            else:
                label = {"string_id": sid}
            labels[sid] = label
            manifest["labels"].append(label)
        count = row.get("count", row.get("expected_count"))
        label.update({
            "string_id": sid,
            "label_text": row["label_text"],
            "evidence": row.get("evidence") or row["association_basis"],
            "source_ref": row["source_ref"],
            "reviewed": True,
        })
        if "group_id" in row:
            label["group_id"] = row["group_id"]
        if repeats:
            label["device_ref"] = device_ref
        if count is not None:
            source = row["source_ref"]
            counts = [claim for claim in label.get("count_claims", []) if claim.get("source_ref") != source]
            counts.append({"count": count, "label_text": row["label_text"], "source_ref": source})
            label["count_claims"] = counts
            order = route.get("ordered_module_ids")
            if any(claim["count"] != count for claim in counts) or (order is not None and len(order) != count):
                label["expected_count"] = None
                manifest["unresolved"].append({"description": "Reviewed label counts disagree with other source claims or the traced path.",
                                               "string_id": sid, "count_claims": counts,
                                               "traced_count": len(order) if order is not None else None})
            else:
                label["expected_count"] = count
        if row.get("mppt"):
            claim_ref = row.get("access_ref") or row["source_ref"]
            claim = {"mppt": row["mppt"], "terminal": row.get("terminal"),
                     "label_text": row["label_text"], "source_ref": claim_ref,
                     "association_basis": row["association_basis"]}
            if row.get("access_block_ref"):
                claim["access_block_ref"] = row["access_block_ref"]
            assignment = label.get("electrical_assignment") or {}
            claims = [existing for existing in assignment.get("claims", [])
                      if (existing.get("mppt"), existing.get("terminal"), existing.get("source_ref"))
                      != (claim["mppt"], claim["terminal"], claim_ref)]
            claims.append(claim)
            mppts = {existing.get("mppt") for existing in claims if existing.get("mppt")}
            if len(mppts) > 1:
                label["electrical_assignment"] = {"status": "conflict", "mppt": None,
                                                  "terminal": None, "claims": claims}
            else:
                terminals = {existing.get("terminal") for existing in claims
                             if existing.get("mppt") == claim["mppt"] and existing.get("terminal") is not None}
                terminal = next(iter(terminals)) if len(terminals) == 1 else None
                label["electrical_assignment"] = {"status": "confirmed", "mppt": claim["mppt"],
                                                  "terminal": terminal, "claims": claims}
        inverter_id, group_id, mppt = row.get("inverter_id"), row.get("group_id"), row.get("mppt")
        if inverter_id and group_id:
            groups = manifest["source"].setdefault("inverter_groups", [])
            if not any(group.get("group_id") == group_id and group.get("inverter_id") == inverter_id for group in groups):
                groups.append({"group_id": group_id, "inverter_id": inverter_id,
                               "source_refs": [device_ref if repeats else row["source_ref"]]})
        if inverter_id and mppt:
            mppts = manifest["source"].setdefault("mppt_inventory", [])
            if not any(port.get("inverter_id") == inverter_id and port.get("mppt") == mppt for port in mppts):
                mppts.append({"inverter_id": inverter_id, "mppt": mppt, "source_ref": row["source_ref"]})
        if row.get("ordered_module_ids") is not None:
            ordered = row["ordered_module_ids"]
            route_ordered = route.get("ordered_module_ids") or route.get("member_ids") or []
            if ordered not in (route_ordered, list(reversed(route_ordered))):
                raise ValueError(f"Reviewed label {sid} ordered_module_ids do not match its route")
        evidence = f"Reviewed source label {row['label_text']} at {row['source_ref']}."
        if evidence not in route.setdefault("trace_evidence", []):
            route["trace_evidence"].append(evidence)
        manifest["unresolved"] = [issue for issue in manifest["unresolved"]
                                  if not (("has no matched plan claim" in issue.get("description", "")
                                           and matches_ref(row.get("access_ref"), issue.get("source_ref"),
                                                           bbox_tolerance=REVIEWED_PDF_BBOX_TOLERANCE_PT))
                                          or _drop_label_issue(issue, row, old_sid, manifest["source"])
                                          or _drop_route_issue(issue, route, manifest))]
    if renames:
        manifest["unresolved"] = [rename_issue_ids(issue, renames) for issue in manifest["unresolved"]]
    return manifest
