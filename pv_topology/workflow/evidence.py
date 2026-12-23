"""Validate claims against original non-overlay booklet views."""

import json
from math import isfinite

from shapely import box, union_all

from pv_topology.workflow.units import view_matches_unit


VIEW_REF_FIELDS = ("source_id", "unit_id", "page", "layout", "coordinate_frame", "bbox")
REVERSE_COVERAGE_ISSUE_TYPES = frozenset({
    "original_path_review", "original_path_ambiguous", "original_path_boundary", "unexplained_wiring",
    "original_label_review", "unexplained_access", "cross_page_review", "duplicate_view_review",
})


def _view_records(ledger):
    return [view for view in ledger.get("views") or [] if isinstance(view, dict)]


def _reference_unit(ledger, reference):
    unit_id = reference.get("unit_id")
    region_id = reference.get("region_id")
    region_unit = next((region.get("unit_id") for region in ledger.get("regions") or []
                        if region.get("region_id") == region_id), None) if region_id is not None else None
    if region_id is not None and region_unit is None:
        return None
    if unit_id is not None:
        if not any(unit["unit_id"] == unit_id for unit in ledger["units"]):
            return None
        return unit_id if region_id is None or region_unit == unit_id else None
    page, layout = reference.get("page"), reference.get("layout")
    source_id = reference.get("source_id", "main")
    for unit in ledger["units"]:
        source = unit["source_ref"]
        if source.get("source_id", "main") != source_id:
            continue
        if page is not None and source.get("page") == page:
            return unit["unit_id"] if region_id is None or region_unit == unit["unit_id"] else None
        if layout is not None and source.get("layout") == layout:
            return unit["unit_id"] if region_id is None or region_unit == unit["unit_id"] else None
    return region_unit


def _source_matches(view, reference):
    actual = view.get("source_ref") or {}
    fields = [field for field in VIEW_REF_FIELDS if reference.get(field) is not None]
    return bool(fields) and all(reference[field] == actual.get(field) for field in fields)


def _nonoverlay_view_matches(ledger, reference):
    unit_id = _reference_unit(ledger, reference)
    return (unit_id is not None and reference.get("bbox") is not None
            and reference.get("coordinate_frame") is not None and any(
        view_matches_unit(ledger, view, unit_id)
        and view.get("overlay") is False and not view.get("overview") and _source_matches(view, reference)
        for view in _view_records(ledger)))


def _bbox_distance(left, right):
    if not (isinstance(left, (list, tuple)) and isinstance(right, (list, tuple))
            and len(left) == len(right) == 4):
        return None
    try:
        pairs = [(float(a), float(b)) for a, b in zip(left, right)]
    except (TypeError, ValueError):
        return None
    if not all(isfinite(a) and isfinite(b) for a, b in pairs):
        return None
    return sum(abs(a - b) for a, b in pairs)


def _view_reference_hint(ledger, reference):
    """Select one stored source_ref for an error hint. It is never used to accept a reference."""
    if not isinstance(reference, dict) or reference.get("coordinate_frame") is None:
        return None
    unit_id = _reference_unit(ledger, reference)
    if unit_id is None:
        return None
    fields = [field for field in VIEW_REF_FIELDS if field != "bbox" and reference.get(field) is not None]
    candidates = []
    for index, view in enumerate(_view_records(ledger)):
        source = view.get("source_ref")
        if (not isinstance(source, dict) or view.get("overlay") is not False
                or not view_matches_unit(ledger, view, unit_id)
                or source.get("coordinate_frame") != reference["coordinate_frame"]
                or source.get("bbox") is None
                or any(reference[field] != source.get(field) for field in fields)
                or not _nonoverlay_view_matches(ledger, source)):
            continue
        distance = _bbox_distance(reference.get("bbox"), source.get("bbox"))
        candidates.append(((distance if distance is not None else float("inf")),
                           0 if view.get("full") is True else 1, index, source))
    return min(candidates, key=lambda item: item[:3])[3] if candidates else None


def _view_reference_error(ledger, message, reference, location):
    hint = _view_reference_hint(ledger, reference)
    detail = f"{message} (failed at {location}."
    if hint is not None:
        detail += (" Stored non-overlay source_ref on the same page and coordinate_frame: "
                   f"{hint}.")
    return detail + ")"


def _same_original_area(reference, issue_reference):
    reference_box, issue_box = reference.get("bbox"), issue_reference.get("bbox")
    if reference_box is None or issue_box is None:
        return True
    return not (reference_box[2] < issue_box[0] or reference_box[0] > issue_box[2]
                or reference_box[3] < issue_box[1] or reference_box[1] > issue_box[3])


def _electrical_references(item):
    references = []
    if item.get("source_ref") is not None:
        references.append(("source_ref", item["source_ref"]))
    if "source_refs" in item:
        source_refs = item["source_refs"]
        if not isinstance(source_refs, list) or not source_refs:
            raise ValueError("electrical source_refs must be a non-empty list of view references.")
        references.extend((f"source_refs[{index}]", reference)
                          for index, reference in enumerate(source_refs))
    return references


def _issue_unit(ledger, reference):
    unit_id = reference.get("unit_id")
    if unit_id is not None and any(unit["unit_id"] == unit_id for unit in ledger["units"]):
        return unit_id
    return _reference_unit(ledger, reference)


def requires_full_coverage(issue):
    return (bool(issue.get("table_handle")) or issue.get("reason") == "plan_table_agree_trace_differs"
            or issue.get("type") in REVERSE_COVERAGE_ISSUE_TYPES)


def _validate_evidence(ledger, item, issue=None):
    if item["type"] == "unresolved":
        issue_reference = (issue or {}).get("source_ref") or {}
        locatable = any(issue_reference.get(field) for field in ("unit_id", "page", "layout", "region_id"))
        issue_unit = _issue_unit(ledger, issue_reference) if locatable else None
        related = False
        for index, reference in enumerate(item["checked_refs"]):
            if not _nonoverlay_view_matches(ledger, reference):
                location = f"checked_refs[{index}]"
                issue_id = (issue or {}).get("issue_id")
                if issue_id:
                    location += f" for issue {issue_id}"
                raise ValueError(_view_reference_error(
                    ledger, f"checked_refs must match a non-overlay view_unit result: {reference}",
                    reference, location))
            related = related or (_reference_unit(ledger, reference) == issue_unit
                                  and _same_original_area(reference, issue_reference))
        if locatable and (issue_unit is None or not related):
            raise ValueError(f"checked_refs needs a view of the issue source: {issue_reference}")
        if requires_full_coverage(issue or {}):
            for source in issue.get("source_refs") or [issue_reference]:
                uid = _issue_unit(ledger, source)
                areas = [box(*ref["bbox"]) for ref in item["checked_refs"] if _reference_unit(ledger, ref) == uid]
                if not areas or not union_all(areas).buffer(1e-6).covers(box(*source["bbox"])):
                    raise ValueError(f"checked_refs must cover the complete original evidence area: {source}")
        if (issue or {}).get("type") == "module_membership_unresolved":
            for source in issue["source_refs"]:
                if not any(_reference_unit(ledger, ref) == _issue_unit(ledger, source)
                           and _same_original_area(ref, source) for ref in item["checked_refs"]):
                    raise ValueError("Review each unassigned module on the original drawing.")
    elif item["type"] == "electrical":
        for location, reference in _electrical_references(item):
            if not isinstance(reference, dict) or not _nonoverlay_view_matches(ledger, reference):
                raise ValueError(_view_reference_error(
                    ledger, f"electrical {location} must match a non-overlay view_unit result: {reference}",
                    reference if isinstance(reference, dict) else {}, f"electrical {location}"))
    elif item["type"] == "route":
        reference = item.get("source_ref")
        if reference and not _nonoverlay_view_matches(ledger, reference):
            raise ValueError(_view_reference_error(
                ledger, f"route source_ref must match a non-overlay view_unit result: {reference}",
                reference, "route source_ref"))
    elif item["type"] == "access_row":
        reference = item.get("source_ref")
        if reference and not _nonoverlay_view_matches(ledger, reference):
            raise ValueError(_view_reference_error(
                ledger, f"access_row source_ref must match a non-overlay view_unit result: {reference}",
                reference, "access_row source_ref"))


def _validate_declared_total_source(config, ledger):
    totals = config.get("declared_totals")
    if not totals:
        return
    reference = totals.get("source_ref")
    if not reference:
        raise ValueError("declared_totals.source_ref must be the source_ref from a view_unit call.")
    if not _nonoverlay_view_matches(ledger, reference):
        raise ValueError(_view_reference_error(
            ledger,
            f"declared_totals.source_ref must match a non-overlay view_unit result of the original: "
            f"{reference}", reference, "declared_totals.source_ref"))


def _access_table_source_error(ledger, region):
    from pv_topology.extract.access.pdf_tables import explicit_access_rows

    if region.get("role") != "access":
        return None
    access = region.get("access") or {}
    if access.get("rows") is None:
        return None
    try:
        rows = explicit_access_rows(region)["rows"]
    except ValueError as error:
        return str(error)
    references = []
    if access.get("source_ref") is not None:
        references.append(("access.source_ref", "access.source_ref", access["source_ref"]))
    references.extend(("source_ref", f"rows[{index}].source_ref", row.get("source_ref"))
                      for index, row in enumerate(rows) if row.get("source_ref"))
    seen = set()
    for field, location, reference in references:
        identity = json.dumps(reference, sort_keys=True, ensure_ascii=False)
        if identity in seen:
            continue
        seen.add(identity)
        if not _nonoverlay_view_matches(ledger, reference):
            return _view_reference_error(
                ledger, f"{field} must match a non-overlay view_unit result: {reference}",
                reference, location)
    return None


def _validate_access_table_sources(ledger, regions):
    for region in regions:
        if error := _access_table_source_error(ledger, region):
            raise ValueError(f"{region['region_id']}: {error}")
