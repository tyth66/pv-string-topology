"""Evidence checks for the optional guided MCP whole-book workflow."""

from collections import defaultdict
from hashlib import sha256
import json
from pathlib import Path

from compile_topology import arr, nonempty
from evidence_refs import is_locator, matches_ref, matches_rounded_pdf_ref
from review_workflow import prepared_holdout_refs
from source_locators import contains
from topology_contract import TaskError, fields


SECTIONS = ("wiring", "access", "continuations")


def revision(data):
    return sha256(json.dumps(data, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def page_key(ref):
    return ref["source_id"], ref.get("page"), ref.get("layout")


def merge_checks(saved, changes, key):
    records = {key(row): row for row in saved}
    seen = set()
    for row in arr(changes, "review checks"):
        if not isinstance(row, dict) or not nonempty(row.get("revision")):
            raise TaskError("invalid_book_review", "Each batch record needs its current revision.")
        item = key(row)
        if item in seen:
            raise TaskError("invalid_book_review", "Each target may appear once per batch.")
        seen.add(item)
        records[item] = row
    return [records[item] for item in sorted(records, key=repr)]


def view_request(ref):
    source = ref["source_id"]
    if "page" in ref:
        crop = {key: ref[key] for key in ("page", "bbox") if key in ref}
        return {"kind": "pdf_crops", "source_id": source, "crops": [crop]}
    if "layout" in ref:
        request = {"kind": "cad_view", **{key: ref[key] for key in ("source_id", "layout", "bbox") if key in ref}}
        if "bbox" not in request and 0 < len(ref.get("entity_handles", [])) <= 20:
            request["handles"] = ref["entity_handles"]
        return request
    return {"kind": "bitmap", **{key: ref[key] for key in ("source_id", "bbox") if key in ref}}


def next_review_work(result, report):
    if result["status"] in ("completed", "completed_with_unresolved", "failed"):
        return None
    if "guided_blocker" in report:
        return {"kind": "blocked", "section": ["guided_blocker"]}
    pages = report.get("guided_pages", [])
    queue = [
        ("pages", "guided_pages", [row for row in pages if row["status"] == "unreviewed"]),
        ("page_checks", "guided_pages", [row for row in pages if row["status"] not in ("checked", "unreviewed")]),
        ("continuations", "continuation_gaps", report.get("continuation_gaps", [])),
        ("census", "census_gaps", report.get("census_gaps", [])),
        ("access_checks", "access_gaps", report.get("access_gaps", [])),
        ("access", "unregistered_access_blocks", report.get("unregistered_access_blocks", [])),
    ]
    for kind, section, items in queue:
        if items:
            return {"kind": kind, "remaining": len(items), "section": [section], "items": items[:4]}
    strings = [row for row in report.get("guided_strings", []) if row["status"] != "checked"]
    if strings:
        first = strings[0]
        batch = [row for row in strings if row["zone_ref"] == first["zone_ref"]][:12]
        items = [{key: row[key] for key in ("string_id", "revision", "status")} for row in batch]
        refs = [first["zone_ref"], *(ref for row in batch for ref in row.get("expected", {}).get("mppt_refs", []))]
        requests = {revision(request): request for request in map(view_request, filter(None, refs))}
        return {"kind": "string_checks", "remaining": len(strings), "section": ["guided_strings"],
                "requests": list(requests.values())[:4], "items": items}
    return {"kind": "configuration", "fields": (result["next_action"] or {}).get("fields", [])}


def page_checks(book, review, report):
    initial = {book.anchor(row["source_ref"]): row for row in review.get("pages", [])}
    submitted = {page_key(row["target"]): row for row in review.get("page_checks", [])}
    by_page = defaultdict(list)
    for region in book.regions:
        anchors = ([(book.primary, number, None) for number in region["pages"]] if "pages" in region
                   else [(book.primary, None, region.get("layout"))])
        for anchor in anchors:
            by_page[anchor].append(region)

    items = []
    for target in report["targets"]:
        anchor = page_key(target)
        row = initial.get(anchor)
        item = {"target": target, "request": view_request(target)}
        items.append(item)
        if row is None:
            item["status"] = "unreviewed"
            continue
        fingerprint = revision([book.evidence.sources[anchor[0]]["sha256"], target, row, by_page[anchor]])
        item.update(revision=fingerprint, status="pending")
        check = submitted.get(anchor)
        if check is None:
            continue
        if check["revision"] != fingerprint:
            item["status"] = "stale"
            continue
        fields(check, "page_checks[]", ("target", "revision", "source_ref", "reason", *SECTIONS),
               ("target", "revision", "source_ref", "reason", *SECTIONS))
        ref = check["source_ref"]
        if book.anchor(ref) != anchor or not nonempty(check["reason"]):
            raise TaskError("invalid_book_review", "A page recheck needs its original page or layout and reason.")
        if anchor[2] is None:
            location = book.locate(ref)
            path = Path(book.evidence.sources[anchor[0]]["file"]).resolve()
            if anchor[1] is None:
                from PIL import Image

                with Image.open(path) as original:
                    frame = [0, 0, *original.size]
            else:
                frame = book.locators.pages[path, anchor[1]][0]
            if location["bbox"] != frame:
                raise TaskError("invalid_book_review", "Second review must cite the full original page or image.")
        elif ref.get("bbox") is not None or ref.get("entity_handles"):
            raise TaskError("invalid_book_review", "Second review must cite the full CAD layout.")

        differences = {}
        for kind in SECTIONS:
            first = {book.location_key(ref): ref for ref in row.get(kind, [])}
            second = {book.location_key(ref): ref for ref in arr(check[kind], f"page_checks[].{kind}")}
            if first.keys() != second.keys():
                differences[kind] = {
                    "first_only": [ref for key, ref in first.items() if key not in second],
                    "second_only": [ref for key, ref in second.items() if key not in first],
                }
        item.update(status="different" if differences else "checked", differences=differences)

    registered = defaultdict(list)
    for ref in report["wiring"]:
        registered[book.anchor(ref)].append(book.locate(ref))
    gaps = []
    for ref in report["continuations"]:
        location = book.locate(ref)
        if not any(area == location or
                   (area["bbox"] is not None and location["bbox"] is not None
                    and contains(area["bbox"], location["bbox"]))
                   for area in registered[book.anchor(ref)]):
            gaps.append(ref)
    return items, gaps


def string_checks(book, review, report, topology, rows, manifest, config, zones):
    """Compare independent reads with the current string and its evidence dependencies."""
    submitted = {row["string_id"]: row for row in review.get("string_checks", [])}
    source_first = review.get("source_first", False)
    inventory = topology["modules"]
    point_rows = [check for check in submitted.values() if "ordered_module_points" in check]
    resolved_points = {}
    if source_first and point_rows:
        by_region = defaultdict(list)
        for module in inventory.values():
            if ref := module.get("source_ref"):
                by_region[ref.get("region_id")].append(module)
        prepared = {"regions": [{**region, "modules": by_region[region["region_id"]]}
                               for region in manifest["source"].get("regions", [])]}
        problems = []
        results = prepared_holdout_refs(prepared, {"holdouts": point_rows}, issues=problems)["holdouts"]
        resolved_points = {check["string_id"]: check.get("ordered_module_refs", []) for check in results}
    routes = {row["string_id"]: row for row in manifest["routes"]}
    strings = {row["string_id"]: row for row in topology["strings"]}
    source_pages = {page_key(item["target"]): item.get("revision") for item in report["guided_pages"]}
    connections = topology["electrical_topology"]
    ports = defaultdict(list)
    for port in connections["mppts"]:
        ports[port["inverter_id"]].append(port)
    ports = {key: revision(value) for key, value in ports.items()}

    table_rows = defaultdict(list)
    for row in rows:
        for claim in row["connection"]["claims"]:
            if ref := claim.get("access_block_ref") or claim.get("source_ref"):
                table_rows[book.anchor(ref)].append([row["string_id"], claim])
    unlocated_changes = []
    for entry in config.get("review", {}).get("access", []):
        if ref := entry.get("access_block_ref") or entry.get("source_ref"):
            table_rows[book.anchor(ref)].append(entry)
        else:
            unlocated_changes.append(entry)
    table_revisions = {key: revision(values) for key, values in table_rows.items()}
    extraction = config["extraction"]
    shared_parameters = revision([extraction.get("mode"), extraction.get("access"), extraction.get("calibration"),
                                  config.get("cable_acceptance"), unlocated_changes])
    module_revisions = {mid: revision(module) for mid, module in topology["modules"].items()}
    parameter_revisions = {}
    parameters = extraction.get("parameters", {})
    glyph_map = config.get("glyph_map", {}).get("sha256")
    group_members = defaultdict(list)
    for row in rows:
        printed = row.get("original_string_id") or row.get("label_text")
        if printed:
            group_members[printed].append([row["string_id"], row["route_ref"], row["group_id"]])
    printed_revisions = {key: revision(value) for key, value in group_members.items()}

    items = []
    for row in rows:
        sid = row["string_id"]
        string = strings[sid]
        connection = row["connection"]
        decision = report["mppt"].get(sid, {})
        mppt = connection["mppt"] or decision.get("mppt")
        if connection["mppt"]:
            mppt_refs = [claim.get("mppt_source_ref") or claim["source_ref"] for claim in connection["claims"]
                         if claim.get("mppt") == mppt and claim.get("source_ref")]
            mppt_status = "confirmed"
        elif decision.get("constraints"):
            mppt_refs = [*decision["candidates"].values(),
                         *(ref for constraint in decision["constraints"] for ref in constraint["source_refs"])]
            mppt_status = decision["status"]
        elif decision:
            mppt_refs, mppt_status = decision.get("source_refs", []), decision["status"]
        else:
            mppt_refs, mppt_status = [], "pending"
        mppt_refs = [book.evidence.output(ref) for ref in mppt_refs]
        mppt_refs = list({revision(ref): ref for ref in mppt_refs}.values())
        modules = string["ordered_module_ids"] or string.get("raster_trace", {}).get("observed_module_ids", [])
        expected = {"label_ref": row["label_ref"], "route_ref": row["route_ref"], "module_ids": modules,
                    "inverter_id": connection["inverter_id"], "inverter_refs": connection["inverter_refs"],
                    "mppt": mppt, "mppt_status": mppt_status, "mppt_refs": mppt_refs}
        refs = [ref for ref in (row["label_ref"], row["route_ref"], *connection["inverter_refs"], *mppt_refs) if ref]
        access_refs = [*mppt_refs, *(ref for claim in connection["claims"]
                       if (ref := claim.get("access_block_ref") or claim.get("source_ref")))]
        zone = book.evidence.output(zones[sid]) if sid in zones else None
        if zone:
            key = revision(zone)
            if key not in parameter_revisions:
                regions = [book.regions[i] for i in book.matching_regions(zone, book.locate(zone))
                           if book.regions[i]["decision"] == "extract"]
                if len(regions) == 1 and (preset := parameters.get(regions[0].get("parameters"))) is not None:
                    native = preset.get("label", {}).get("style") == "native_text"
                    parameter_revisions[key] = revision([preset, None if native else glyph_map])
                else:
                    parameter_revisions[key] = revision([parameters, glyph_map])
            region_parameters = parameter_revisions[key]
        else:
            region_parameters = revision([parameters, glyph_map])
        fingerprint = revision([row, routes.get(sid), string, decision, zone, expected,
                                [module_revisions[mid] for mid in modules],
                                [source_pages.get(book.anchor(ref)) for ref in refs],
                                [table_revisions.get(book.anchor(ref)) for ref in access_refs],
                                [ports.get(iid) for iid in [connection["inverter_id"],
                                                            *connection["candidate_inverter_ids"]]],
                                shared_parameters, region_parameters,
                                printed_revisions.get(row.get("original_string_id") or row.get("label_text"))])
        item = {"string_id": sid, "revision": fingerprint, "status": "pending",
                "zone_ref": zone}
        if source_first:
            item.update(label_ref=row["label_ref"], route_ref=row["route_ref"])
        else:
            item["expected"] = expected
        items.append(item)
        if mppt_status == "pending" or not modules or not connection["inverter_id"]:
            item["status"] = "needs_evidence"
            continue
        check = submitted.get(sid)
        if check is None:
            continue
        if check["revision"] != fingerprint:
            item["status"] = "stale"
            continue
        keys = ("string_id", "revision", "reason", *(key for key in expected if key != "module_ids"))
        member_key = "module_ids"
        if source_first:
            member_key = "ordered_module_points" if "ordered_module_points" in check else "ordered_module_refs"
        fields(check, "string_checks[]", (*keys, member_key), (*keys, member_key))
        if not nonempty(check["reason"]):
            raise TaskError("invalid_book_review", "A string recheck needs a reason from the original drawing.")
        differences = []
        for key in ("label_ref", "route_ref", "inverter_refs", "mppt_refs"):
            given, proposed = check[key], expected[key]
            if key.endswith("_refs"):
                a = {book.location_key(ref) for ref in arr(given, key)}
                b = {book.location_key(ref) for ref in proposed}
            else:
                a = book.location_key(given) if given is not None else None
                b = book.location_key(proposed) if proposed is not None else None
            matches = a == b
            if source_first and key.endswith("_refs") and b:
                matches = bool(a) and a <= b
            if not matches:
                differences.append(key)
        if source_first:
            seen = (resolved_points[sid] if member_key == "ordered_module_points"
                    else arr(check[member_key], member_key))
            proposed = [inventory[mid].get("source_ref") for mid in modules]
            orders = (proposed, proposed[::-1]) if row["direction_basis"] == "canonical" else (proposed,)
            actual = book.evidence.input(seen)
            if not any(len(actual) == len(order) and all(
                    _same_module_ref(book, actual_ref, expected_ref)
                    for actual_ref, expected_ref in zip(actual, order)) for order in orders):
                differences.append(member_key)
                if member_key == "ordered_module_points":
                    item["observation_issues"] = [problem for problem in problems if problem.startswith(f"{sid}:")]
        elif check["module_ids"] != modules and not (
                row["direction_basis"] == "canonical" and check["module_ids"] == modules[::-1]):
            differences.append("module_ids")
        for key in ("inverter_id", "mppt", "mppt_status"):
            if check[key] != expected[key]:
                differences.append(key)
        item.update(status="different" if differences else "checked", differences=differences)
    return items


def _same_module_ref(book, observed, expected):
    if not is_locator(observed) or not is_locator(expected):
        return False
    canonical = book.evidence.input(expected)
    return matches_ref(observed, canonical) or matches_rounded_pdf_ref(observed, canonical)
