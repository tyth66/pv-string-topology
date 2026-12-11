"""Compare reviewed regions and independent samples with this extraction."""

import json
from collections import Counter, defaultdict

from compile_topology import nonempty
from drawing_regions import cad_regions, ordered_box, overlap, pdf_regions
from evidence_refs import is_locator, matches_ref, matches_rounded_pdf_ref, source_locator
from source_locators import SourceLocators, contains, same_location


def pdf_page_decisions(regions):
    """Collapse reviewed regions to the role of each original PDF page."""
    if not isinstance(regions, list):
        return None
    priority = {"exclude": 0, "reference": 1, "extract": 2}
    decisions = {}
    for region in regions:
        if not isinstance(region, dict) or region.get("decision") not in ("exclude", "reference", "extract"):
            return None
        pages, decision = region.get("pages"), region["decision"]
        if not isinstance(pages, list) or not pages or any(type(page) is not int or page < 1 for page in pages):
            return None
        for page in pages:
            decisions[page] = max((decisions.get(page, decision), decision), key=priority.__getitem__)
    return [{"page": page, "decision": decision} for page, decision in sorted(decisions.items())]


def pdf_scope_issues(profile, discovery, regions, *, compare_geometry):
    from shapely.geometry import box
    from shapely.ops import unary_union

    known = {page["page"]: page["bounds_pt"] for page in discovery.get("pages", [])}
    if not known:
        return ["Run --discover in this output directory before --profile so review can read the page inventory."]
    if any(not r.get("pages") or set(r["pages"]) - known.keys() for r in regions):
        return ["Each PDF decision needs a page from the source inventory."]
    calibration = profile.get("calibration", {})
    selected, issues = set(), []
    reviewed = {page for r in regions for page in r["pages"]}
    tables = calibration.get("access_tables", [calibration["access_table"]] if "access_table" in calibration else [])
    table_pages = set()
    source_sha = profile["source_sha256"]
    for table in tables:
        if not isinstance(table, dict) or type(table.get("page")) is not int:
            issues.append("Each access table needs a source page.")
            continue
        if table.get("source_sha256", source_sha) == source_sha:
            table_pages.add(table["page"])
    evidence_refs = [row["source_ref"] for row in profile.get("reviewed_access", [])]
    evidence_refs.extend(row["access_ref"] for row in profile.get("reviewed_labels", []) if row.get("access_ref"))
    for ref in evidence_refs:
        if type(ref.get("page")) is int and ref.get("sha256", None if "file" in ref else source_sha) == source_sha:
            table_pages.add(ref["page"])
    if outside := sorted(table_pages - known.keys()):
        issues.append(f"PDF access evidence refers to pages outside the source inventory: {outside}.")
    missing = sorted(known.keys() - reviewed)
    if missing:
        issues.append(f"PDF pages still need a decision: {missing}.")
    geometry_candidates = discovery.get("topology_geometry_page_candidates", discovery.get("topology_page_candidates", []))
    topology_candidates = set(discovery.get("topology_title_page_candidates", [])) | set(geometry_candidates)
    for page in sorted(reviewed):
        frame = known[page]
        decisions = [r for r in regions if page in r["pages"]]
        if page in topology_candidates and all(r["decision"] != "extract" for r in decisions):
            if not any(isinstance(ref, dict) and type(ref.get("page")) is int and ref["page"] == page
                       and ref.get("sha256", source_sha) == source_sha
                       and ref.get("coordinate_frame", "pdf_display_pt") == "pdf_display_pt"
                       and ordered_box(ref.get("bbox")) and box(*frame).covers(box(*ref["bbox"]))
                       for r in decisions if isinstance(r.get("source_refs"), list) for ref in r["source_refs"]):
                issues.append(f"Page {page}: discovery marked a topology candidate. Extract this page or locate the original "
                              "evidence for its reference/exclusion decision using source_refs with page and bbox.")
        prior, remainder = [], []
        for region in decisions:
            decision = region["decision"]
            if region.get("remainder"):
                if decision == "extract" or "bounds_pt" in region:
                    issues.append(f"Page {page}: remainder must be a reference or exclusion without an explicit box.")
                else:
                    remainder.append(decision)
                continue
            bounds = region.get("bounds_pt", frame)
            if not ordered_box(bounds) or not box(*frame).covers(box(*bounds)):
                issues.append(f"Page {page}: review bounds must be inside the original page.")
                continue
            if any(overlap(bounds, before) for before in prior):
                issues.append(f"Page {page}: reviewed regions overlap.")
            prior.append(bounds)
            if decision == "extract":
                selected.add((page, tuple(bounds)))
        if len(remainder) > 1:
            issues.append(f"Page {page}: more than one decision covers the remaining area.")
        if not remainder and box(*frame).difference(unary_union([box(*r) for r in prior])).area > 0.001:
            issues.append(f"Page {page}: unreviewed area outside the recorded regions.")
        if page in table_pages and all(r["decision"] == "exclude" for r in decisions):
            issues.append(f"Page {page}: configured access-table page was entirely excluded.")
    if compare_geometry and selected != {(r["page"], tuple(r["bounds_pt"])) for r in pdf_regions(calibration)}:
        issues.append("Selected PDF boxes do not match the calibrated extraction regions.")
    return issues


def pdf_page_coverage(discovery, decisions, extracted):
    declared, actual = defaultdict(list), defaultdict(list)
    for region in decisions:
        for page in region["pages"]:
            if region["decision"] not in declared[page]:
                declared[page].append(region["decision"])
    for region in extracted:
        actual[region["page"]].append(region["region_id"])
    return [{"page": row["page"], "decisions": declared[row["page"]], "extracted_region_ids": actual[row["page"]]}
            for row in discovery["pages"]]


def cad_scope_issues(profile, discovery, regions, *, compare_geometry):
    layouts = {layout["layout"]: layout for layout in discovery.get("layouts", [])}
    if not layouts:
        return ["Run --discover in this output directory before --profile so review can compare the layout inventory."]
    if any(r.get("layout") not in layouts or ("bounds" in r and not ordered_box(r["bounds"])) for r in regions):
        return ["Reviewed CAD regions need a source layout and ordered WCS bounds when cropped."]
    selected = [r for r in regions if r["decision"] == "extract"]
    if any("bounds" not in r or r.get("remainder") for r in selected):
        return ["Each selected CAD region needs its calibrated WCS bounds."]
    if compare_geometry:
        configured = {(r.get("layout", "Model"), tuple(r["bounds"])) for r in cad_regions(profile)}
        if {(r["layout"], tuple(r["bounds"])) for r in selected} != configured or len(selected) != len(configured):
            return ["Selected CAD boxes do not match the calibrated extraction regions."]
    missing = sorted(layouts.keys() - {r["layout"] for r in regions})
    issues = [f"CAD layouts still need a decision: {missing}."] if missing else []
    for name, layout in layouts.items():
        decisions = [r for r in regions if r["layout"] == name]
        if not decisions:
            continue
        remaining = [r for r in decisions if r.get("remainder")]
        if len(remaining) > 1 or any("bounds" in r or r["decision"] == "extract" for r in remaining):
            issues.append(f"{name}: record at most one reference or exclusion for the area outside explicit regions.")
            continue
        anchors = layout.get("string_anchors", [])
        if not anchors:
            anchors = [hit for repeat in layout["repeated_string_examples"] for hit in repeat["matches"]]
        missed = []
        for hit in anchors:
            x, y = hit["anchor_xy"]
            matches = [r for r in decisions if not r.get("remainder") and
                       ((b := r.get("bounds")) is None or b[0] <= x <= b[2] and b[1] <= y <= b[3])]
            if not matches:
                matches = remaining
            if not matches or len({r["decision"] for r in matches}) != 1:
                missed.append(hit["handle"])
        if missed:
            issues.append(f"{name}: {len(missed)} string anchors lack a unique review decision; handles {', '.join(missed[:20])}.")
    return issues


def scope_issues(profile, discovery, *, compare_geometry=True):
    regions = profile["scope"].get("regions", [])
    if not isinstance(regions, list) or not regions or any(not isinstance(r, dict) for r in regions):
        return ["Record selected, reference and excluded drawing regions with original evidence."]
    if any(r.get("decision") not in ("extract", "reference", "exclude") or not r.get("reason") for r in regions):
        return ["Each reviewed region needs a decision and source-grounded reason."]
    if any("evidence" in region for region in regions) and (issues := scope_evidence_issues(profile["scope"])):
        return issues
    return (pdf_scope_issues if profile["mode"] == "pdf" else cad_scope_issues)(
        profile, discovery, regions, compare_geometry=compare_geometry)


def scope_evidence_issues(scope):
    issues = []
    for index, region in enumerate(scope["regions"], 1):
        evidence = region.get("evidence", {})
        if region["decision"] == "exclude" and evidence is None:
            continue
        extracting = region["decision"] == "extract"
        if (not isinstance(evidence, dict) or evidence.keys() - {"labels", "series_wiring", "string_access"}
                or any(status not in ("present", "absent", "unchecked") for status in evidence.values())):
            issues.append(f"Scope region {index}: record labels, series_wiring and string_access as present, absent or unchecked.")
        elif extracting and evidence.get("series_wiring", "present") != "present":
            issues.append(f"Scope region {index}: select a traceable wiring region for vector extraction; "
                          "record label-only or untraceable areas as references with their source evidence.")
        elif (extracting or "present" in evidence.values() or "absent" in evidence.values()) and (
            not isinstance(region.get("source_refs"), list) or not region["source_refs"]
            or not all(is_locator(ref) for ref in region["source_refs"])
        ):
            issues.append(f"Scope region {index}: locate the original evidence or searched area in source_refs.")
    return issues


def scope_locator_issues(regions, locators):
    if not isinstance(regions, list) or any(not isinstance(region, dict) for region in regions):
        return ["Scope regions must be an array of objects."]
    issues = []
    for index, region in enumerate(regions):
        refs = region.get("source_refs", [])
        field = f"scope.regions[{index}].source_refs"
        if not isinstance(refs, list):
            issues.append(f"{field}: provide an array of original evidence locators.")
            continue
        for position, ref in enumerate(refs):
            location = f"{field}[{position}]"
            if not is_locator(ref):
                issues.append(f"{location}: provide an original evidence locator.")
                continue
            try:
                locators.resolve(ref)
            except (OSError, ValueError) as exc:
                issues.append(f"{location}: invalid original evidence: {exc}")
    return issues


def reviewed_source_issues(profile):
    records = profile.get("reviewed_source_issues", [])
    if not isinstance(records, list):
        raise ValueError("reviewed_source_issues must be an array")
    issues = []
    for record in records:
        if not isinstance(record, dict) or not nonempty(record.get("description")):
            raise ValueError("Each reviewed source issue needs a description")
        refs = record.get("source_refs")
        if not isinstance(refs, list) or not refs or not all(is_locator(ref) for ref in refs):
            raise ValueError("Each reviewed source issue needs original page boxes or CAD entity locators")
        issue = {"description": record["description"], "source_refs": refs}
        if "candidate_string_ids" in record:
            candidates = record["candidate_string_ids"]
            if not isinstance(candidates, list) or not all(nonempty(sid) for sid in candidates):
                raise ValueError("Reviewed issue candidate_string_ids must be a list of string IDs.")
            issue["candidate_string_ids"] = list(dict.fromkeys(candidates))
        issues.append(issue)
    return issues


def confirmed_claims(row):
    connection = row["connection"]
    if connection.get("status") != "confirmed":
        return []
    return [claim for claim in connection["claims"] if claim.get("mppt") == connection["mppt"]]


def access_blocks(claims):
    return {json.dumps(ref, ensure_ascii=False, sort_keys=True) for claim in claims
            if (ref := claim.get("access_block_ref"))}


def _access_locator_matches(expected, observed, source_sha256):
    if not matches_ref(expected, observed):
        return False
    identity = ("file", "sha256")
    return (not any(observed.get(key) for key in identity)
            or any(expected.get(key) for key in identity)
            or (source_sha256 is not None and observed.get("sha256") == source_sha256))


def _declared_access_block_matches(declared, observed, source_sha256):
    handles = observed.get("entity_handles", [])
    if handles and set(handles) <= set(declared.get("entity_handles", [])):
        # A CAD table reader uses its header as the block anchor; a scope can cite the whole table.
        observed = {**observed, "entity_handles": declared["entity_handles"]}
    return _access_locator_matches(declared, observed, source_sha256)


def filter_excluded_access_rows(manifest, access):
    excluded_groups = set(access.get("exclude_groups") or [])
    excluded_ids = set(access.get("exclude_string_ids") or [])
    if not excluded_groups and not excluded_ids:
        return
    kept = []
    for issue in manifest.get("unresolved", []):
        description = issue.get("description", "")
        table_only = description.startswith("PDF access-table row") and "no matched plan claim" in description
        sid = issue.get("string_id") or ""
        group = sid.split("-", 1)[0]
        if table_only and (sid in excluded_ids or group in excluded_groups):
            continue
        kept.append(issue)
    manifest["unresolved"] = kept


def confirm_reviewed_label_completeness(manifest, reviewed_complete):
    if reviewed_complete is None:
        return
    if not isinstance(reviewed_complete, bool):
        raise ValueError("profile.reviewed_labels_complete must be a boolean")
    if reviewed_complete and manifest.get("source", {}).get("label_completeness") == "partial":
        manifest["source"]["label_completeness"] = "complete"
    if reviewed_complete:
        manifest["unresolved"] = [
            issue for issue in manifest.get("unresolved", [])
            if "has no label glyph runs" not in issue.get("description", "")
        ]


def record_holdout_plan(scope, prior_plan, legacy_scope=None):
    calibration = scope.get("calibration_string_ids", [])
    selected = scope.get("preselected_holdout_ids", [])
    for name, ids in (("calibration_string_ids", calibration), ("preselected_holdout_ids", selected)):
        if not isinstance(ids, list) or not all(nonempty(sid) for sid in ids):
            raise ValueError(f"scope.{name} must be an array of nonempty string IDs")
    if prior_plan is None:
        samples = _declared_holdouts(scope) if legacy_scope is None else {}
        prior_plan = {
            "initial_calibration_string_ids": calibration if legacy_scope is None else None,
            "calibration_string_ids": (legacy_scope or {}).get("calibration_string_ids", []),
            "preselected_holdout_ids": list(dict.fromkeys([*selected, *samples])) if legacy_scope is None else [],
            "initial_holdouts": samples,
            "unrecorded_holdout_ids": list(_declared_holdouts(legacy_scope)) if legacy_scope is not None else [],
        }
    return {**prior_plan, "calibration_string_ids": list(dict.fromkeys([*prior_plan["calibration_string_ids"], *calibration]))}


def _declared_holdouts(scope):
    samples = scope.get("holdouts", [])
    return {sample["string_id"]: sample for sample in samples
            if isinstance(sample, dict) and nonempty(sample.get("string_id"))} if isinstance(samples, list) else {}


def holdout_evidence_issues(scope):
    issues = []
    for sid, sample in _declared_holdouts(scope).items():
        refs = sample.get("access_refs", [sample.get("access_ref")])
        if sample.get("mppt") is not None and (
            not isinstance(refs, list) or not refs or not all(is_locator(ref) for ref in refs)
        ):
            issues.append(f"{sid}: record the original access row for the expected MPPT in access_ref or access_refs.")
    return issues


def pdf_holdout_access_blocks(profile, tables):
    """List parsed table blocks and find samples by original access row and MPPT."""
    rows = [row for table in tables for row in table["rows"]]
    rows.extend(row for row in profile.get("reviewed_access", [])
                if row.get("status") not in ("unresolved", "empty") and row.get("mppt") and row.get("access_block_ref"))
    samples = _declared_holdouts(profile["scope"])
    reasons = [ref for issue in reviewed_source_issues(profile) for ref in issue["source_refs"]]
    blocks = {}
    for row in rows:
        ref = row["access_block_ref"]
        # Reviewed tables can inherit the source identity from their row locator.
        ref = {**{key: row["source_ref"][key] for key in ("file", "sha256") if key in row["source_ref"]}, **ref}
        key = json.dumps(ref, ensure_ascii=False, sort_keys=True)
        block = blocks.setdefault(key, {"source_ref": ref, "candidate_rows": [], "sample_ids": [],
                                        "unresolved_reason_recorded": False})
        block["unresolved_reason_recorded"] = any(
            _access_locator_matches(reason, ref, profile["source_sha256"]) for reason in reasons)
        block["candidate_rows"].append({key: row[key] for key in ("string_id", "label_text", "mppt", "source_ref")
                                        if key in row})
        for sid, sample in samples.items():
            if row.get("string_id") and row["string_id"] not in (sid, sid.partition("@")[0]):
                continue
            access_refs = sample.get("access_refs", [sample.get("access_ref")])
            if (sample.get("mppt") == row["mppt"] and sid not in block["sample_ids"] and
                    isinstance(access_refs, list) and
                    any(_access_locator_matches(sample_ref, row["source_ref"], profile["source_sha256"])
                        for sample_ref in access_refs)):
                block["sample_ids"].append(sid)
    return list(blocks.values())


def original_holdout_issues(scope, *, valid_samples=None):
    samples = _declared_holdouts(scope)
    issues = holdout_evidence_issues(scope)
    declared = scope.get("holdouts")
    if not isinstance(declared, list) or not samples or len(samples) != len(declared):
        issues.append("Register original-drawing samples with one distinct ID per record.")
    calibration = scope.get("calibration_string_ids", [])
    if isinstance(calibration, list) and any(sid in calibration for sid in samples):
        issues.append("Sample IDs used for calibration cannot be registered as independent holdouts.")
    for sid, sample in samples.items():
        start = len(issues)
        refs = sample.get("ordered_module_refs")
        if (not all(is_locator(sample.get(key)) for key in ("label_ref", "route_ref"))
                or not isinstance(refs, list) or not refs or not all(is_locator(ref) for ref in refs)
                or "ordered_module_ids" in sample or "inverter_id" not in sample or "mppt" not in sample):
            issues.append(f"{sid}: record the original label, route, ordered component locators, inverter and MPPT.")
        if any(sample.get(key) is not None and not nonempty(sample[key]) for key in ("inverter_id", "mppt", "terminal")):
            issues.append(f"{sid}: inverter, MPPT and terminal must be nonempty strings or null.")
        if sample.get("terminal") is not None and sample.get("mppt") is None:
            issues.append(f"{sid}: a terminal expectation needs its MPPT and access evidence.")
        if (valid_samples is not None and len(issues) == start
                and not (isinstance(calibration, list) and sid in calibration)
                and not holdout_evidence_issues({"holdouts": [sample]})):
            valid_samples.append(sample)
    return issues


def holdout_registration_issues(scope, original, base, *, missing_regions=None, parsed_blocks=()):
    valid_samples = []
    issues = original_holdout_issues(scope, valid_samples=valid_samples)
    return [*issues, *holdout_preflight({**scope, "holdouts": valid_samples}, original, base,
                                       missing_regions=missing_regions, parsed_blocks=parsed_blocks)]


def holdout_preflight(scope, original, base, *, missing_regions=None, parsed_blocks=()):
    locator = SourceLocators(original, base)
    resolved, issues, sampled_ports = [], [], []

    def locate(ref, field, sid):
        try:
            return locator.resolve(ref)
        except (OSError, ValueError) as exc:
            issues.append(f"{sid}: invalid {field}: {exc}")
            return None

    for sid, sample in _declared_holdouts(scope).items():
        label = locate(sample["label_ref"], "label_ref", sid)
        route = locate(sample["route_ref"], "route_ref", sid)
        modules = [locate(ref, f"component {index}", sid)
                   for index, ref in enumerate(sample["ordered_module_refs"], 1)]
        if all(modules):
            for i, module in enumerate(modules):
                if any(same_location(module, earlier) for earlier in modules[:i]):
                    issues.append(f"{sid}: component {i + 1} repeats an original component locator.")
                    break
        if label and route and all(modules):
            if any((ref["sha256"], ref["anchor"]) != (original["sha256"], label["anchor"])
                   for ref in (label, route, *modules)):
                issues.append(f"{sid}: label, line and components must belong to the same original page or layout.")
            else:
                resolved.append((label, modules))
        if sample["mppt"] is not None:
            for ref in sample.get("access_refs", [sample.get("access_ref")]):
                if port := locate(ref, "access reference", sid):
                    sampled_ports.append(port)
    decisions = scope.get("regions", [])
    if not isinstance(decisions, list) or not all(isinstance(region, dict) for region in decisions):
        return [*issues, "Record the selected extraction regions before registering holdouts."]
    extract_regions = [region for region in decisions if region.get("decision") == "extract"]
    if not extract_regions:
        issues.append("Record the selected extraction regions before registering holdouts.")
    for region in extract_regions:
        bounds = region.get("bounds_pt", region.get("bounds"))
        anchors = region.get("pages", [region.get("layout")])
        if (not isinstance(anchors, list) or not anchors or any(anchor is None for anchor in anchors)
                or (bounds is not None and not ordered_box(bounds))):
            issues.append("Each selected region needs a source page or layout and valid bounds when cropped.")
            continue
        for anchor in anchors:
            if not any(label["anchor"] == anchor and (bounds is None or
                       all(ref["bbox"] is not None and contains(bounds, ref["bbox"]) for ref in modules))
                       for label, modules in resolved):
                issues.append(f"{anchor}, bounds {bounds}: register a source sample in this extraction region.")
                if missing_regions is not None:
                    missing_regions.add((anchor, tuple(bounds or ())))
    blocks = scope.get("holdout_access_blocks", [])
    if not isinstance(blocks, list) or not all(is_locator(ref) for ref in blocks):
        issues.append("holdout_access_blocks must list original access block locators.")
    else:
        for number, ref in enumerate(blocks, 1):
            block = locate(ref, "block reference", f"Access block {number}")
            parsed = [item for item in parsed_blocks
                      if _access_locator_matches(ref, item["source_ref"], original["sha256"])]
            if block and parsed:
                # The parser's header identifies the block. Membership is given by its source rows.
                if not any(item["sample_ids"] for item in parsed):
                    issues.append(f"Access block {number}: register a sample with an explicit access claim in this block.")
                continue
            if block and not any(
                (port["sha256"], port["anchor"]) == (block["sha256"], block["anchor"])
                and ((block["bbox"] is not None and port["bbox"] is not None and contains(block["bbox"], port["bbox"]))
                     or (block["ids"] and set(port["ids"]) <= set(block["ids"]) and port["ids"]))
                for port in sampled_ports
            ):
                issues.append(f"Access block {number}: register a sample with an explicit access claim in this block.")
    return issues


def holdout_provenance(scope, plan):
    selected = plan["preselected_holdout_ids"]
    samples = _declared_holdouts(scope)
    initial = plan["initial_holdouts"]
    unrecorded = plan["unrecorded_holdout_ids"]
    return {"initial_calibration_string_ids": plan["initial_calibration_string_ids"],
            "current_calibration_string_ids": scope.get("calibration_string_ids", []),
            "all_declared_calibration_string_ids": plan["calibration_string_ids"],
            "registration": plan.get("registration"),
            "preselected_holdout_ids": selected,
            "predeclared_expectation_ids": [sid for sid, sample in samples.items() if initial.get(sid) == sample
                                            and all(field in sample for field in (
                                                "label_ref", "route_ref", "inverter_id", "mppt"))
                                            and (sample.get("ordered_module_refs") or sample.get("ordered_module_ids"))],
            "revised_expectation_ids": [sid for sid, sample in samples.items() if sid in initial and initial[sid] != sample],
            "post_review_holdout_ids": [sid for sid in samples if sid not in selected and sid not in unrecorded],
            "unrecorded_holdout_ids": [sid for sid in samples if sid in unrecorded]}


def holdout_locator_matches(expected, ref, identity):
    observed = source_locator(ref, identity)
    return matches_ref(expected, observed) or (
        observed is not None and observed.get("coordinate_frame") == "pdf_display_pt"
        and matches_rounded_pdf_ref(expected, observed))


def holdout_issues(scope, rows, region_ids=(), prior_calibration_ids=(), modules=None, *, source_sha256=None,
                   source_identity=None, require_coverage=True, scan_members=None, require_declared_blocks=False):
    sample_ids = scope.get("calibration_string_ids", [])
    samples = scope.get("holdouts", [])
    if "calibration_string_ids" not in scope:
        return ["Record the calibration string IDs used for this profile."]
    if not isinstance(samples, list) or not samples or any(
            not isinstance(sample, dict) or not sample.get("string_id") for sample in samples):
        return ["Record at least one independently reviewed holdout string."]
    actual = {row["string_id"]: row for row in rows}
    scan_members = scan_members or {}
    calibration_ids = set(sample_ids).union(prior_calibration_ids)
    identity = source_identity or {}
    issues, checked_regions, checked_blocks = [], set(), set()
    for sid in sample_ids:
        if sid not in actual:
            issues.append(f"Calibration string {sid} is absent from the extracted topology.")
    for sample in samples:
        sid = sample["string_id"]
        if sid in calibration_ids:
            issues.append(f"{sid} was used for calibration and cannot serve as an independent sample.")
            continue
        if sid not in actual:
            issues.append(f"Independent string {sid} is absent from the extracted topology.")
            continue
        row = actual[sid]
        member_order = row["ordered_module_ids"] or scan_members.get(sid)
        fields = [name for name in ("label_ref", "route_ref")
                  if not holdout_locator_matches(sample.get(name), row[name], identity)]
        direction = sample.get("direction_basis", "canonical")
        directed = direction in ("source_direction", "verified_polarity")
        if "direction_basis" in sample:
            if direction != row.get("direction_basis") or (directed and not nonempty(row.get("direction_evidence"))):
                fields.append("direction_basis")
        if "ordered_module_refs" in sample:
            expected = sample["ordered_module_refs"]
            observed = [modules[mid].get("source_ref") for mid in member_order or []] if modules else []
            orders = (observed,) if directed else (observed, observed[::-1])
            if not isinstance(expected, list) or not expected or not any(
                    len(order) == len(expected) and all(holdout_locator_matches(ref, seen, identity)
                                                       for ref, seen in zip(expected, order))
                    for order in orders):
                fields.append("ordered_module_refs")
        else:
            order = sample.get("ordered_module_ids", [])
            allowed_orders = (order,) if directed else (order, order[::-1])
            if not order or member_order not in allowed_orders:
                fields.append("ordered_module_ids")
        connection = row["connection"]
        for name in ("inverter_id", "mppt"):
            if name not in sample or connection.get(name) != sample[name]:
                fields.append(name)
        evidence = sample.get("access_refs", [sample.get("access_ref")])
        claims = [claim for claim in confirmed_claims(row)
                  if any(_access_locator_matches(ref, claim.get("source_ref"), source_sha256) for ref in evidence)]
        if sample.get("mppt") is not None and not claims:
            fields.append("access_ref")
        if "terminal" in sample:
            terminal = sample["terminal"]
            if connection.get("terminal") != terminal:
                fields.append("terminal")
            elif terminal is not None and not any(claim.get("terminal") == terminal for claim in claims):
                fields.append("terminal_access_ref")
        if fields:
            issues.append(f"{sid}: independent sample differs or lacks evidence for {', '.join(fields)}.")
        else:
            checked_regions.add(row["region_id"])
            checked_blocks.update(access_blocks(claims))
    if require_declared_blocks:
        observed_blocks = [json.loads(block) for block in sorted(checked_blocks)]
        declared = scope.get("holdout_access_blocks", [])
        covered = set()
        for block in observed_blocks:
            matches = [index for index, ref in enumerate(declared, 1)
                       if _declared_access_block_matches(ref, block, source_sha256)]
            if len(matches) == 1:
                covered.add(matches[0])
        for number in range(1, len(declared) + 1):
            if number not in covered:
                issues.append(f"Access block {number}: no passing sample cites a confirmed original row of this declared block.")
    if not require_coverage:
        return issues
    for rid in sorted(set(region_ids) - checked_regions):
        issues.append(f"{rid}: no passing independent sample for this extraction region.")
    required_blocks = {block for row in rows for block in access_blocks(confirmed_claims(row))}
    for block in sorted(required_blocks - checked_blocks):
        issues.append(f"No passing independent sample for access block {block}.")
    return issues


def delivery_coverage(profile, discovery, manifest, topology, report, plan, rows, sha):
    identity = manifest["source"]
    status = report["status"]
    summary = report["summary"]
    electrical = report.get("electrical_summary", {})
    expected = profile.get("expected", {})
    if not isinstance(expected, dict):
        raise ValueError("profile.expected must be an object of counts")
    if status != "invalid":
        for key, value in expected.items():
            if key not in summary or type(value) is not type(summary[key]):
                raise ValueError(f"profile.expected has an unknown count or incorrect type for {key!r}")
            if isinstance(value, dict) and any(type(count) is not int for count in value.values()):
                raise ValueError(f"profile.expected.{key} must map group IDs to integer counts")
    region_counts = {}
    if status != "invalid" and profile["mode"] == "pdf":
        observed = Counter(module["source_ref"]["region_id"] for module in manifest["inventory"]["modules"])
        region_counts = {region["region_id"]: {"expected": region["source_module_count"],
                                               "observed": observed[region["region_id"]]}
                         for region in identity["regions"]}
    scope_review = scope_issues(profile, discovery)
    coverage = {
        "source_sha256": sha,
        "source_diagnostic_count": len(identity.get("diagnostics", [])),
        "expected": expected,
        "observed": {key: summary.get(key) for key in (expected or ("module_count", "string_count"))},
        "electrical_summary": electrical,
        "source_count_pass": (status != "invalid" and all(summary[key] == value for key, value in expected.items())
                              if expected else None),
        "source_count_unchecked": [key for key in ("module_count", "string_count")
                                   if status == "invalid" or key not in expected],
        "region_module_counts": region_counts,
        "scope_pass": not scope_review,
        "scope_basis": ("pdf_pages_and_calibrated_regions" if profile["mode"] == "pdf"
                        else "cad_candidate_layouts_and_string_anchors"),
        "scope_review": scope_review,
        "holdout_pass": False,
        "holdout_review": [],
        "independent_holdout_pass": False,
        "independent_holdout_review": [],
        "holdout_provenance": holdout_provenance(profile["scope"], plan),
        "dc_pass": False,
        "electrical_pass": False,
    }
    if profile["mode"] == "pdf":
        coverage["pdf_scope_pages"] = pdf_page_coverage(discovery, profile["scope"]["regions"], identity["regions"])
    if status != "invalid":
        coverage["dc_pass"] = (summary["module_count"] > 0
                               and coverage["source_count_pass"] is not False
                               and all(counts["expected"] is None or counts["expected"] == counts["observed"]
                                       for counts in region_counts.values())
                               and summary["assigned_module_count"] == summary["module_count"]
                               and all(s["ordered_module_ids"] for s in topology["strings"]))
        string_count = summary["string_count"]
        coverage["electrical_pass"] = (string_count > 0
                                       and electrical.get("strings_with_confirmed_inverter") == string_count
                                       and electrical.get("strings_with_confirmed_mppt") == string_count
                                       and electrical["terminal_conflict_count"] == 0)
        region_ids = [
            region["region_id"] for region in identity.get("regions", []) if "region_id" in region
        ]
        scope = profile["scope"]
        review_args = (rows, region_ids, plan["calibration_string_ids"], topology["modules"])
        evidence_options = {"source_sha256": sha, "source_identity": identity,
                            "require_declared_blocks": profile.get("check_declared_access_blocks", False)}
        if profile.get("lean"):
            coverage["holdout_pass"] = None
            coverage["independent_holdout_pass"] = None
            coverage["holdout_review"] = []
            coverage["independent_holdout_review"] = []
            coverage["lean"] = True
        else:
            coverage["holdout_review"] = holdout_issues(scope, *review_args, **evidence_options)
            coverage["holdout_pass"] = not coverage["holdout_review"]
            independent_ids = coverage["holdout_provenance"]["predeclared_expectation_ids"]
            independent_scope = {**scope, "holdouts": [plan["initial_holdouts"][sid] for sid in independent_ids]}
            if plan.get("registration") != {"source_sha256": sha, "method": "before_extraction"}:
                coverage["independent_holdout_review"] = [
                    "No original-drawing holdout plan was locked with --register-holdouts before extraction."]
            elif independent_ids:
                coverage["independent_holdout_review"] = holdout_issues(independent_scope, *review_args, **evidence_options)
            else:
                coverage["independent_holdout_review"] = ["No unchanged, complete holdout expectations remain from registration."]
            coverage["independent_holdout_pass"] = not coverage["independent_holdout_review"]
    gates = ("scope_pass", "holdout_pass", "independent_holdout_pass", "dc_pass", "electrical_pass")
    required = (("scope_pass", "dc_pass", "electrical_pass", "source_count_pass") if profile.get("lean") else gates)
    coverage["status"] = "review_required" if status == "complete" and not all(coverage[key] for key in required) else status
    return coverage
