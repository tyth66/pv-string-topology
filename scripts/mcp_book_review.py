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

# Review-policy revisions are stored with the task. Version 1 is the legacy
# flow (no observation-first enforcement); version 2 is source-first with
# per-string original observations. A task created before this field existed
# keeps the legacy behaviour instead of silently switching under a new build.
POLICY_VERSION = 2


def observation_first_enabled(review):
    """Whether this task registered the observation-first review policy."""
    return bool(review.get("source_first")
                and review.get("observation_first")
                and review.get("policy_version", 1) >= 2)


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


WORK_META = {
    "pages": {
        "reason_code": "page_not_reviewed",
        "why": "Every page or layout of the booklet needs one reasoned original review before extraction may publish.",
        "submission": {"config_field": "review.whole_book.pages",
                       "shape": "one entry per page or layout with source_ref, reason and wiring/access/continuations"},
        "completion": "One entry per page or layout; advance then asks for page_checks or starts extraction.",
        "recovery": "A rejected entry reports error.field; resubmit it with the revision read from whole_book_review.",
    },
    "page_checks": {
        "reason_code": "page_not_rechecked",
        "why": "Each registered page or layout needs a second full read that contradicts or confirms the first one.",
        "submission": {"config_field": "review.whole_book.page_checks",
                       "shape": "target, revision, source_ref of the full page and the three area lists"},
        "completion": "Every guided page is checked or different; advance then moves to census and string checks.",
        "recovery": "Re-read the original page and resubmit with the current revision from guided_pages.",
    },
    "continuations": {
        "why": "A wiring area continues on another page or layout that is not registered yet.",
        "submission": {"config_field": "review.whole_book.pages[].continuations",
                       "shape": "locator of the destination area, registered under its own page"},
        "completion": "Every continuation locator falls inside a registered wiring area.",
        "recovery": "Register the missing page and resubmit the continuation list.",
    },
    "census": {
        "why": "The wiring areas must be recounted from the original and reconciled with the draft.",
        "submission": {"config_field": "review.whole_book.census",
                       "shape": "one entry per wiring area with source_ref and the string_ids seen there"},
        "completion": "Each wiring area has exactly one census entry matching the original count.",
        "recovery": "Re-open the area with view_evidence and resubmit its string list.",
    },
    "access_checks": {
        "why": "Every access table or schedule needs a second read of the printed rows.",
        "submission": {"config_field": "review.whole_book.access_checks",
                       "shape": "one entry per access area with source_ref and reason"},
        "completion": "Each registered access area has one reasoned second check.",
        "recovery": "Read the table again with view_evidence and resubmit the check.",
    },
    "access": {
        "why": "The draft cites access blocks that are not registered as an original area yet.",
        "submission": {"config_field": "review.whole_book.pages[].access",
                       "shape": "locator of the access block, registered under its own page"},
        "completion": "Every cited access block lies inside a registered access area.",
        "recovery": "Register the block with its page and resubmit the page entry.",
    },
    "string_checks": {
        "why": "Each string needs an independent original read before its electrical relation is settled.",
        "submission": {"config_field": "review.whole_book.string_checks",
                       "shape": "Use the assigned string_id and revision. Submit observed_string_id, original label, "
                                "route, component order and device evidence. Use member_refs and path_unresolved "
                                "for separately observed members without a provable route or order."},
        "completion": "Every listed string submits a check whose revision matches the current draft.",
        "recovery": "Read another original source or location. Record a located path or MPPT gap, or submit "
                    "review.whole_book.blocker when the required original area cannot be reviewed.",
    },
    "resolve_route": {
        "why": "The draft has no ordered members or traced route for this string, so nothing is reviewable yet.",
        "submission": {"config_field": "extraction.manifest", "shape": "ordered members and the series route"},
        "completion": "The string gains an ordered route; it then appears under string_checks.",
        "recovery": "If the trace is wrong, re-extract the region with corrected parameters.",
    },
    "resolve_inverter": {
        "why": "No inverter is confirmed from the original for this string.",
        "submission": {"config_field": "review.inverter_groups",
                       "shape": "group to inverter mapping, or labels[].inverter_claims in extraction.manifest"},
        "completion": "The string carries a confirmed inverter with an original locator.",
        "recovery": "Read the device statement again with view_evidence before resubmitting.",
    },
    "resolve_mppt": {
        "why": "The MPPT of this string is still pending or unresolved, so a string check cannot settle it.",
        "submission": {"config_field": "review.whole_book.inferences",
                       "shape": "candidates plus constraints, or review.whole_book.mppt_unresolved"},
        "completion": "Each listed string has a decided MPPT or a recorded unresolved reason.",
        "recovery": "If the drawing does not state it, record mppt_unresolved with the source_refs you checked.",
    },
    "resolve_difference": {
        "why": "The submitted check disagreed with the draft for this string.",
        "submission": {"config_field": "review.whole_book.string_checks",
                       "shape": "the same check shape with the fields that differed corrected"},
        "completion": "The re-read matches the draft or records the difference with current evidence.",
        "recovery": "Inspect the named differences in guided_strings before resubmitting.",
    },
    "blocked": {
        "why": "The task recorded a whole_book.blocker: the booklet evidence is exhausted for the named strings.",
        "submission": {"config_field": "review.whole_book.blocker", "shape": "null to resume after new evidence"},
        "completion": "The blocker is cleared and advance continues.",
        "recovery": "Report the blocker to the caller when no further original evidence exists.",
    },
    "configuration": {
        "why": "The task still needs configuration fields before extraction can run.",
        "submission": {"config_field": "next_action.fields", "shape": "the listed fields"},
        "completion": "All listed fields are submitted and the stage advances.",
        "recovery": "A rejected field reports error.field with the exact path to fix.",
    },
    "review_duplicate_views": {
        "reason_code": "possible_repeated_wiring",
        "why": "The original pages may show the same physical strings at different scales. Compare the located views before counting them.",
        "submission": {"config_field": "scope.regions",
                       "shape": "Retain the evidence-rich view for extraction and mark the overlapping view or area as reference. "
                                "Update review.whole_book.pages to match and retain every page. If the areas show distinct "
                                "physical strings, submit review.whole_book.view_checks with source_refs and reason."},
        "completion": "The current extraction scope no longer counts the same original wiring twice, or the located comparison records distinct wiring.",
        "recovery": "Compare the same printed string and endpoints across the views. Keep unique wiring regions on detail pages and resolve genuinely missing coverage before publishing.",
    },
    "calibrate_width": {
        "reason_code": "measured_width_alternatives",
        "why": "Trials on original cable widths reduce unassigned or overlapping component claims. These measurements are not string assignments.",
        "submission": {"config_field": "extraction.parameters",
                       "shape": "Use the original samples to select cable.width_range at items[0].parameter_path. "
                                "Resubmit the existing extraction config with that change and preserve unrelated parameters."},
        "completion": "Re-run preparation with the independently chosen width and check the resulting ownership counts.",
        "recovery": "Compare the original strip examples with a traceable string from its endpoints. Try another measured range only if it has different coverage.",
    },
    "resolve_component_ownership": {
        "reason_code": "competing_cable_axes",
        "why": "Several original cable candidates pass through the same component. A unique string owner is required.",
        "submission": {"config_field": "extraction.parameters",
                       "shape": "Locate the competing cable axes and correct cable filtering or the calibrated component crossing criteria. "
                                "Preserve other presets. A located manual manifest can express independently confirmed connections."},
        "completion": "Prepared geometry no longer has competing claims, or a new extraction scope isolates the source of the conflict.",
        "recovery": "Compare the original endpoints, strip width and crossing at the cited outline. Register a located whole-book blocker if the original cannot settle the competing claims.",
    },
}
STAGES = {"pages": "whole_book_pages", "page_checks": "page_review", "continuations": "continuations",
          "census": "census", "access_checks": "access_review", "access": "access_registration",
          "string_checks": "string_review", "resolve_route": "route_evidence",
          "resolve_inverter": "inverter_evidence", "resolve_mppt": "mppt_evidence",
          "resolve_difference": "string_reread", "blocked": "blocked", "configuration": "configuration",
          "review_duplicate_views": "scope", "calibrate_width": "calibration",
          "resolve_component_ownership": "calibration"}


def pipeline_stage(result):
    """Name the pipeline stage this reply is at, so callers need not infer it from fields."""
    status = result.get("status")
    if status in ("completed", "completed_with_unresolved"):
        return "published"
    if status == "failed":
        return "failed"
    work = result.get("review_work")
    if isinstance(work, dict) and work.get("kind") in STAGES:
        return STAGES[work["kind"]]
    for field in (result.get("next_action") or {}).get("fields", []):
        if field.startswith("scope"):
            return "scope"
        if field.startswith("holdouts"):
            return "holdouts"
        if field.startswith("extraction"):
            return "calibration"
        if field.startswith("review.glyph_map"):
            return "glyph_map"
        if field.startswith("review.whole_book"):
            return "whole_book_review"
    return "draft_review" if status == "needs_review" else "configuration"


REASON_CODES = {
    "route": "route_evidence_missing",
    "inverter": "inverter_evidence_missing",
    "mppt": "mppt_evidence_missing",
}
REVIEW_REASONS = {"stale": "check_revision_stale", "different": "review_disagrees_with_draft",
                  "pending": "string_not_reviewed"}


def work_target(item):
    """The object one plan item is about: the string, the page or layout target, or the locator itself."""
    return item.get("string_id") or item.get("target") or item


def annotate_work(plan, *, sources=None, draft=None, task=None):
    """Attach the six answers a caller needs plus the two identities: work_id for the logical object, revision
    for every input the current decision depends on (item revisions, requests, original digests, draft, task)."""
    meta = WORK_META.get(plan.get("kind"), {})
    plan.update({key: value for key, value in meta.items()})
    items = plan.get("items") or []
    plan["work_id"] = revision({"kind": plan.get("kind"), "section": plan.get("section"),
                                "targets": [work_target(item) for item in items]})
    plan["work_revision"] = revision({"work_id": plan["work_id"],
                                 "items": [{"target": work_target(item),
                                            "revision": item.get("revision") or revision(item),
                                            "status": item.get("status")} for item in items],
                                 "requests": plan.get("requests"),
                                 "evidence_pending": plan.get("evidence_pending"),
                                 "remaining": plan.get("remaining"),
                                 "sources": sources, "draft": draft, "task": task})
    return plan

def _next_review_work(result, report, seen=()):
    # Everything the plan identity depends on travels with it: the originals, the draft and the task revision.
    context = {"sources": result.get("sources"), "draft": report.get("draft_sha256"),
               "task": result.get("task_revision")}
    if result["status"] in ("completed", "completed_with_unresolved", "failed"):
        return None
    if "guided_blocker" in report:
        return annotate_work({"kind": "blocked", "section": ["guided_blocker"], "items": []}, **context)
    if followups := report.get("calibration_followups"):
        item = followups[0]
        refs = [*item["source_refs"],
                *(ref for trial in item.get("trials", []) for ref in trial["source_refs"]),
                *(record["source_ref"] for record in item.get("examples", []))]
        new_refs = {evidence_key(ref): ref for ref in refs if evidence_key(ref) not in seen}
        requests = [view_request(ref) for ref in list(new_refs.values())[:IMAGE_BUDGET]]
        if requests and item["kind"] == "resolve_component_ownership":
            example = item["examples"][0]
            axes = sorted({seq for ref in example["competing_axes"] for seq in ref["seqnos"]})
            ref = example["source_ref"]
            requests = requests[:IMAGE_BUDGET - 1] + [
                {"kind": "pdf_objects", "objects": "paths", "source_id": ref["source_id"], "page": ref["page"],
                 "seqnos": axes, "include_items": True},
            ]
        return annotate_work({"kind": item["kind"], "section": ["calibration_followups"],
                              "remaining": len(followups), "items": [item], "requests": requests},
                             **context)
    if "guided_pages" not in report and report.get("missing_pages"):
        return annotate_work({"kind": "pages", "remaining": len(report["missing_pages"]),
                              "section": ["missing_pages"], "items": report["missing_pages"][:4]}, **context)
    pages = report.get("guided_pages", [])
    page_queue = [
        ("pages", "guided_pages", [row for row in pages if row["status"] == "unreviewed"]),
        ("page_checks", "guided_pages", [row for row in pages if row["status"] not in ("checked", "unreviewed")]),
        ("continuations", "continuation_gaps", report.get("continuation_gaps", [])),
    ]
    reconciliation_queue = [
        ("census", "census_gaps", report.get("census_gaps", [])),
        ("access_checks", "access_gaps", report.get("access_gaps", [])),
        ("access", "unregistered_access_blocks", report.get("unregistered_access_blocks", [])),
    ]
    observations = pending_observations(report)
    for kind, section, items in page_queue + ([] if observations else reconciliation_queue):
        if items:
            return annotate_work({"kind": kind, "remaining": len(items), "section": [section],
                                  "items": items[:4]}, **context)
    if observations:
        return annotate_work(review_batch(observations, report.get("access", ()), seen), **context)
    strings = [row for row in report.get("guided_strings", []) if row["status"] != "checked"]
    if strings:
        return annotate_work(string_work(strings, report.get("access") or report.get("unregistered_access_blocks")
                                         or (), seen), **context)
    return annotate_work({"kind": "configuration", "section": ["next_action.fields"],
                          "items": [], "fields": (result["next_action"] or {}).get("fields", [])}, **context)


NO_PROGRESS_LIMIT = 2


def bounded_work(plan, attempts):
    """Turn a repeated work item with no new submission into a bounded blocker."""
    if not plan or plan.get("kind") in ("blocked", "configuration"):
        return plan
    entry = (attempts or {}).get(plan.get("work_id"), {})
    if entry.get("revision") != plan.get("work_revision") or entry.get("count", 0) < NO_PROGRESS_LIMIT:
        return plan
    blocked = {**plan, "kind": "blocked", "reason_code": "no_new_evidence", "bounded": True}
    blocked.update({
        "why": "This work item was returned again without a new observation or evidence request. Repeating the "
               "same call cannot add information.",
        "submission": {"config_field": "review.source_issues",
                       "shape": "the current work item's records, or one located unresolved record per target"},
        "completion": "Submit the work item's records, a located unresolved record, or a whole-drawing blocker "
                      "explaining why the original area cannot be reviewed.",
        "recovery": "Open a different original page, layout or source; if none exists, record the gap and its "
                    "source_refs instead of repeating the same request.",
    })
    return blocked


def next_review_work(result, report, seen=(), attempts=None):
    return bounded_work(_next_review_work(result, report, seen), attempts)


def pending_observations(report):
    return [row for row in report.get("guided_strings", []) if row.get("observation_required")]


MISSING_EVIDENCE = {
    "route": ("resolve_route",
              "Submit the missing ordered members and their series route: extraction.manifest for manual work, or "
              "re-extract the region when the trace is wrong.",
              ["extraction.manifest", "scope.regions", "extraction.parameters"]),
    "inverter": ("resolve_inverter",
                 "Submit the inverter the original shows for this string: labels[].inverter_claims in "
                 "extraction.manifest, or review.inverter_groups for a reviewed group mapping.",
                 ["extraction.manifest", "review.inverter_groups"]),
    "mppt": ("resolve_mppt",
             "Decide the MPPT from the original and submit review.whole_book.inferences, or record "
             "review.whole_book.mppt_unresolved when the drawing does not settle it.",
             ["review.whole_book.inferences", "review.whole_book.mppt_unresolved"]),
}
REVIEW_KINDS = {"stale": "string_checks", "different": "resolve_difference", "pending": "string_checks"}


def missing_evidence(row):
    """Return the prerequisites that block this string, in the order they must be resolved."""
    declared = row.get("missing_prerequisites")
    if declared is not None:
        return [issue for issue in declared if issue in MISSING_EVIDENCE]
    expected = row.get("expected") or {}
    if not expected:
        return ["route"]
    issues = []
    if not expected.get("route_ref") or not expected.get("module_ids"):
        issues.append("route")
    if not expected.get("inverter_id"):
        issues.append("inverter")
    if expected.get("mppt_status") in ("pending", "unresolved"):
        issues.append("mppt")
    return issues


IMAGE_BUDGET = 4


def request_images(request):
    """Images one evidence request yields; mirrors the budget view_evidence_batch enforces."""
    kind = request.get("kind")
    if kind == "image":
        return len(request.get("roles") or ()) or 1
    if kind == "pdf_crops":
        return len(request.get("crops") or ()) or IMAGE_BUDGET
    if kind == "pdf_table_grid":
        return len(request.get("blocks") or ()) or 1
    return 1


def row_evidence(row, access_areas=()):
    """Original locators a reviewer must open: the wiring zone plus the access evidence of this string."""
    expected = row.get("expected") or {}
    own = [*(row.get("evidence_refs") or ()), *expected.get("mppt_refs", ())]
    plan = [row["zone_ref"]] if row["zone_ref"] else [row.get("label_ref"), row.get("route_ref")]
    refs = [*plan, *own, *(() if own else access_areas)]
    return [ref for ref in {revision(ref): ref for ref in refs if ref}.values()]


def area_key(source_id, page=None, layout=None, bbox=None):
    """Identity of one original evidence area: same source, page or layout and box, ignoring formatting noise."""
    box = [round(float(value), 3) for value in bbox] if isinstance(bbox, list) else None
    return revision({"source_id": source_id, "page": page, "layout": layout, "bbox": box})


def evidence_key(ref):
    """The area key of one original locator."""
    return area_key(ref.get("source_id"), ref.get("page"), ref.get("layout"), ref.get("bbox"))


def review_batch(ready, access_areas=(), seen=()):
    """Plan one evidence round. The four-image budget caps a single call, never one string: a string whose
    evidence needs more images is served across rounds, and every round returns fetchable work."""
    first = ready[0]
    batch = [row for row in ready if row["zone_ref"] == first["zone_ref"]][:12]
    kind = REVIEW_KINDS.get(first["status"], "string_checks")
    fetched = set(seen)
    requests, index_of, images = [], {}, 0
    planned = []
    for row in batch:
        refs = row_evidence(row, access_areas)
        keys, pending = [], []
        for ref in refs:
            key = evidence_key(ref)
            keys.append(key)
            if key in fetched or key in index_of:
                continue
            request = view_request(ref)
            cost = request_images(request)
            if len(requests) >= IMAGE_BUDGET or images + cost > IMAGE_BUDGET:
                pending.append(key)
                continue
            index_of[key] = len(requests)
            requests.append(request)
            images += cost
        planned.append({"row": row, "keys": keys, "pending": pending})
    assignment = []
    for key, index in index_of.items():
        assignment.append({"request": index, "image_count": request_images(requests[index]),
                           "string_ids": sorted({entry["row"]["string_id"] for entry in planned
                                                 if key in entry["keys"]})})
    items, waiting = [], []
    for entry in planned:
        row = entry["row"]
        item = {**{key: row[key] for key in ("string_id", "revision", "status")},
                "reason_code": REVIEW_REASONS.get(row["status"], "string_not_reviewed")}
        if row.get("observation_required"):
            item["observation_required"] = True
        item["evidence"] = {"fetched": [key for key in entry["keys"] if key in fetched],
                            "remaining": [key for key in entry["keys"] if key not in fetched],
                            "submitted": row["status"] in ("checked", "different")}
        if entry["pending"]:
            item["status"] = "evidence_pending"
            item["remaining_evidence"] = len(entry["pending"])
            waiting.append(item["string_id"])
        items.append(item)
    plan = {"kind": kind, "remaining": len(ready), "section": ["guided_strings"],
            "requests": requests, "assignment": assignment, "images": images, "items": items}
    if waiting:
        plan["evidence_pending"] = waiting
        plan["note"] = (f"{len(waiting)} strings still need more original evidence: fetch this round's "
                        f"{len(requests)} request(s), then call advance again for the rest.")
    return plan

def string_work(strings, access_areas=(), seen=()):
    """Split unresolved strings by the dependency that actually blocks them."""
    blocked, ready = [], []
    for row in strings:
        issues = missing_evidence(row) if row["status"] == "needs_evidence" else []
        if not issues:
            ready.append(row)
            continue
        # Only needs_evidence rows schedule their prerequisite: a row the reconciler left reviewable carries the
        # recorded decision (draft mppt plus whole-book inference or unresolved record), so reviewing it settles
        # the row while a prerequisite would keep sending the caller back to unused evidence.
        kinds, needs, fields = zip(*(MISSING_EVIDENCE[issue] for issue in issues))
        blocked.append({"string_id": row["string_id"], "status": row["status"], "kind": kinds[0],
                        "reason_code": REASON_CODES[issues[0]], "revision": row["revision"],
                        "needs": list(dict.fromkeys(needs)),
                        "fields": list(dict.fromkeys(field for group in fields for field in group))})
    if ready:
        return review_batch(ready, access_areas, seen)
    for kind in ("resolve_route", "resolve_inverter", "resolve_mppt"):
        group = [item for item in blocked if item["kind"] == kind]
        if group:
            return {"kind": kind, "remaining": len(group), "section": ["guided_strings"], "items": group[:4]}
    raise ValueError("Unresolved strings must carry either a blocking prerequisite or a review state.")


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
    observation_first = observation_first_enabled(review)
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
        # The missing evidence types are reported independently of expected: source-first hides the pending
        # conclusion, but the scheduler still has to know whether the route, the inverter or the MPPT is missing.
        prerequisites = []
        if not modules:
            prerequisites.append("route")
        if not connection["inverter_id"]:
            prerequisites.append("inverter")
        if mppt_status in ("pending", "unresolved"):
            prerequisites.append("mppt")
        item = {"string_id": sid, "revision": fingerprint, "status": "pending", "zone_ref": zone,
                "missing_prerequisites": prerequisites}
        if source_first:
            # The pending conclusion stays hidden, but the reviewer still needs the original evidence entry
            # points: the label, the traced route and the access rows that carry the device statement.
            item.update(label_ref=row["label_ref"], route_ref=row["route_ref"],
                        evidence_refs=list({revision(ref): ref for ref in access_refs}.values()),
                        inverter_refs=expected["inverter_refs"], mppt_refs=expected["mppt_refs"])
        else:
            item["expected"] = expected
        items.append(item)
        check = submitted.get(sid)
        if observation_first and (check is None or check["revision"] != fingerprint):
            item.update(observation_required=True, missing_prerequisites=[])
            if check is not None:
                item["status"] = "stale"
            continue
        gap = check.get("path_unresolved") if observation_first and check else None
        if gap is not None:
            fields(gap, "string_checks[].path_unresolved", ("field", "reason", "source_refs"),
                   ("field", "reason", "source_refs"))
            if gap["field"] not in ("route", "order") or not nonempty(gap["reason"]) or not arr(
                    gap["source_refs"], "path_unresolved.source_refs"):
                raise TaskError("invalid_book_review", "An unresolved route or order needs a reason and original locators.")
            for ref in gap["source_refs"]:
                book.locate(ref)
        partial = bool(gap and not string["ordered_module_ids"] and string["member_ids"]
                       and (gap["field"] == "route" or expected["route_ref"]))
        inverter_unresolved = observation_first and mppt_status == "unresolved"
        needs_evidence = (mppt_status == "pending" or (not modules and not partial)
                          or (not connection["inverter_id"] and not inverter_unresolved))
        if needs_evidence and not observation_first:
            item["status"] = "needs_evidence"
            continue
        if check is None:
            continue
        if check["revision"] != fingerprint:
            item["status"] = "stale"
            continue
        keys = ("string_id", "revision", "reason", *(key for key in expected if key != "module_ids"))
        if observation_first:
            keys = (*keys, "observed_string_id")
        member_key = "module_ids"
        if source_first:
            member_key = ("member_refs" if "member_refs" in check else
                          "ordered_module_points" if "ordered_module_points" in check else "ordered_module_refs")
        optional = ("path_unresolved",) if observation_first else ()
        fields(check, "string_checks[]", (*keys, member_key, *optional), (*keys, member_key))
        if not nonempty(check["reason"]):
            raise TaskError("invalid_book_review", "A string recheck needs a reason from the original drawing.")
        differences = []
        if observation_first and check["observed_string_id"] != (row.get("original_string_id") or sid):
            differences.append("observed_string_id")
        for key in ("label_ref", "route_ref", "inverter_refs", "mppt_refs"):
            given, proposed = check[key], expected[key]
            if key == "route_ref" and partial and gap["field"] == "route" and given is None:
                continue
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
        if member_key == "member_refs":
            actual = book.evidence.input(arr(check[member_key], member_key))
            proposed = [inventory[mid]["source_ref"] for mid in string["member_ids"]]
            if (not partial or len(actual) != len(proposed) or
                    not all(any(_same_module_ref(book, seen, ref) for seen in actual) for ref in proposed)):
                differences.append(member_key)
        elif source_first:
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
            if gap is not None:
                differences.append("path_unresolved")
        elif check["module_ids"] != modules and not (
                row["direction_basis"] == "canonical" and check["module_ids"] == modules[::-1]):
            differences.append("module_ids")
        for key in ("inverter_id", "mppt", "mppt_status"):
            if check[key] != expected[key]:
                differences.append(key)
        item.update(status="needs_evidence" if needs_evidence else "different" if differences else "checked",
                    differences=differences)
        if partial and item["status"] == "checked":
            item["path_unresolved"] = book.evidence.output(gap)
    return items


def _same_module_ref(book, observed, expected):
    if not is_locator(observed) or not is_locator(expected):
        return False
    canonical = book.evidence.input(expected)
    return matches_ref(observed, canonical) or matches_rounded_pdf_ref(observed, canonical)
