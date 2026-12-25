"""Shared Python operations, presentation and paging for local and external callers."""
from typing import Any

from dataclasses import dataclass
import json
from pathlib import Path
import sys

from contextvars import ContextVar
from pv_topology import tools

from pv_topology.extract.access import access_image_slices
from pv_topology.tools.booklet import render_unit
from pv_topology.workflow.units import record_view
from pv_topology.workflow import issues as _issues_contracts
from pv_topology.workflow import review as _review_contracts
from pv_topology.workflow.glyph_evidence import glyph_evidence as _glyph_evidence_data
from pv_topology.workflow import query as _query

@dataclass(frozen=True)
class TextContent:
    text: str
    type: str = "text"


@dataclass(frozen=True)
class Image:
    data: bytes
    format: str = "png"


bound_store: ContextVar[Any] = ContextVar("professional_store")


def task_store():
    return bound_store.get()


MANIFEST_DIRECT_BUDGET = _query.MANIFEST_DIRECT_BUDGET
MANIFEST_REGION_LIMIT = _query.MANIFEST_REGION_LIMIT
MANIFEST_STRING_EXAMPLE_LIMIT = _query.MANIFEST_STRING_EXAMPLE_LIMIT
STRINGS_PAGE_BUDGET = _query.STRINGS_PAGE_BUDGET
STRING_DETAIL_BUDGET = _query.STRING_DETAIL_BUDGET
_issue_matches = _query.issue_matches
_filter_topology = _query.filter_topology
_filter_manifest = _query.filter_manifest
_manifest_region = _query.manifest_region
_manifest_summary = _query.manifest_summary
_string_records = _query.string_records
_strings_reply = _query.strings_reply
_strings_pages = _query.strings_pages
_paged_strings = _query.paged_strings
_walk_dicts = _query.walk_dicts
_source_record_regions = _query.source_record_regions
_compact_string_source = _query.compact_string_source
_detail_modules = _query.detail_modules
_detail_page = _query.detail_page
_paged_string_detail = _query.paged_string_detail
_string_detail = _query.string_detail


ISSUES_LOCATOR_BUDGET = _issues_contracts.ISSUES_LOCATOR_BUDGET
ISSUES_LOCATOR_GROUP_BUDGET = _issues_contracts.ISSUES_LOCATOR_GROUP_BUDGET
ISSUES_LOCATOR_LIMIT = _issues_contracts.ISSUES_LOCATOR_LIMIT
ISSUES_GROUP_RESERVE = _issues_contracts.ISSUES_GROUP_RESERVE
ISSUES_IDENTITY_TYPES = _issues_contracts.ISSUES_IDENTITY_TYPES
_issue_group = _issues_contracts.issue_group
_issue_groups = _issues_contracts.issue_groups
_issue_groups_summary = _issues_contracts.issue_groups_summary
_json_size = _issues_contracts.json_size

SKILL_DOC = Path(__file__).resolve().parents[2] / "SKILL.md"


def _skill_doc_path() -> Path:
    """Prefer the source checkout file, then the installed data-file location."""
    fallback = Path(sys.prefix) / "share" / "pv-string-topology" / "SKILL.md"
    for path in (SKILL_DOC, fallback):
        if path.is_file():
            return path
    raise ValueError("The pv-string-topology SKILL.md is unavailable in this installation.")

def discover(source: str, reference_sources: dict[str, str] | None = None,
             label_pattern: str | None = None, semantic_profile: dict | None = None) -> dict:
    """Bind one drawing and return every unit_id with compact viewing evidence.

    semantic_profile may override title, header and identifier vocabulary for a drawing family.
    inventory carries mode, source ids and candidate unit ids. Use read_artifact(role="discovery",
    page=N or unit_id=...) for one saved page/layout record, or role="units" for one full unit.
    """
    return _compact_discovery(tools.discover(task_store(), source, reference_sources, label_pattern, semantic_profile))


PDF_DISCOVERY_SIGNALS = (
    "module_like", "array_like", "linework", "label_count",
    "access_headings", "mppt_tokens", "word_count", "raster_fraction",
)


def _compact_discovery(found):
    """Project discover to one de-duplicated unit list while retaining all unit ids."""
    original = found["inventory"]
    mode = original.get("mode")
    source_ids = ["main", *(original.get("references") or {})]
    inventory = {
        key: value for key, value in original.items()
        if key not in ("pages", "layouts", "references", "drawing")
    }
    inventory.update(source_ids=source_ids, units_total=len(found["units"]))
    units = []
    for unit in found["units"]:
        suggested = unit.get("suggested") or {}
        raw_signals = unit.get("signals") or {}
        if mode == "pdf":
            signals = {key: raw_signals[key] for key in PDF_DISCOVERY_SIGNALS if key in raw_signals}
            units.append({
                "unit_id": unit["unit_id"],
                "priority": suggested.get("priority"),
                "signals": signals,
            })
        else:
            signals = {key: value for key, value in raw_signals.items()
                       if key not in ("array_like", "bounds") and value not in (None, [], {})}
            units.append({
                "unit_id": unit["unit_id"],
                "kind": unit["kind"],
                "source_ref": unit["source_ref"],
                "signals": signals,
                "suggested": {
                    "roles": suggested.get("roles") or [],
                    "priority": suggested.get("priority"),
                },
            })
    return {
        "task_id": found["task_id"],
        "source": found["source"],
        "inventory": inventory,
        "units": units,
    }


VIEW_BATCH_LIMIT = 8
VIEW_IMAGE_BUDGET = 900 * 1024
VIEW_MIN_SCALE = 0.1


def _base64_size(data):
    return 4 * ((len(data) + 2) // 3)


def _record_view(task_id, record, full, overlay):
    store = task_store()
    with store.lock(task_id):
        record_view(store.task_directory(task_id), record["unit_id"], record["source_ref"], full, overlay, overview=record["meta"].get("scale", 1) < 1)


def _render_views(task_id, unit_ids, bbox, scale, overlay):
    records = []
    for name in unit_ids:
        try:
            records.append(render_unit(task_store(), task_id, name, bbox, scale, overlay))
        except (OSError, ValueError, KeyError, TypeError, RuntimeError) as error:
            records.append({"unit_id": name, "error": str(error)})
    return records


def _image_size(records):
    return sum(_base64_size(record["data"]) for record in records if "data" in record)


def _fit_views(task_id, unit_ids, bbox, scale, overlay):
    records = _render_views(task_id, unit_ids, bbox, scale, overlay)
    for _ in range(12):
        # DXF layouts use a fixed canvas. Only PDF views respond to a smaller scale.
        pages = [i for i, row in enumerate(records) if "data" in row and row["meta"]["kind"] == "page"]
        total = _image_size(records)
        if total <= VIEW_IMAGE_BUDGET or not pages:
            break
        scale = min(scale, *(records[i]["meta"]["scale"] for i in pages))
        if scale <= VIEW_MIN_SCALE:
            break
        size = _image_size(records[i] for i in pages)
        available = max(0, VIEW_IMAGE_BUDGET - (total - size))
        next_scale = max(VIEW_MIN_SCALE, scale * (available / size) ** .5)
        next_scale = int(next_scale * 1000) / 1000
        if next_scale >= scale:
            next_scale = max(VIEW_MIN_SCALE, int(scale * 1000 - 1) / 1000)
        scale = next_scale
        resized = _render_views(task_id, [unit_ids[i] for i in pages], bbox, scale, overlay)
        for i, row in zip(pages, resized, strict=True):
            records[i] = row
    return records


def view_unit(task_id: str, unit_id: str | list[str], bbox: list[float] | None = None,
              scale: float | None = 2.0, overlay: bool = False):
    """Inspect a page or layout. Reuse the returned source_ref for the exact view, without rescaling its bounds.

    unit_id is one unit or a list of up to 8 whole-page units. A list renders each page in order, one image per
    unit next to its unit_id and source_ref. Use batches suitable for page readability and a single view or crop
    when zoom is needed. Only pages that render are recorded as viewed, and a page that fails keeps its error in
    place of its image. Any single view, crop or list lowers its scale only when needed for OMX's 1 MiB hook
    limit. Tall single PDF views may return overlapping images in top-to-bottom order with one source_ref.
    """
    if scale is None:
        scale = 2.0
    if isinstance(unit_id, list):
        if bbox is not None:
            raise ValueError("A unit_id list renders whole pages; use one unit_id for a crop.")
        if not 1 <= len(unit_id) <= VIEW_BATCH_LIMIT or not all(isinstance(item, str) for item in unit_id):
            raise ValueError(f"View 1..{VIEW_BATCH_LIMIT} unit_id strings per call.")
        records = _fit_views(task_id, unit_id, None, scale, overlay)
        content: list[Any] = []
        used = 0
        for record in records:
            if "error" in record:
                content.append(TextContent(type="text", text=json.dumps(
                    {"unit_id": record["unit_id"], "error": record["error"]}, ensure_ascii=False)))
                continue
            size = _base64_size(record["data"])
            if used + size > VIEW_IMAGE_BUDGET:
                content.append(TextContent(type="text", text=json.dumps(
                    {"unit_id": record["unit_id"],
                     "error": "Batch image budget exceeded; view this unit separately."},
                    ensure_ascii=False)))
                continue
            _record_view(task_id, record, True, overlay)
            content.append(TextContent(type="text", text=json.dumps(record["meta"], ensure_ascii=False)))
            content.append(Image(data=record["data"], format="png"))
            used += size
        return content
    record = _fit_views(task_id, [unit_id], bbox, scale, overlay)[0]
    if "error" in record:
        raise ValueError(record["error"])
    if _base64_size(record["data"]) > VIEW_IMAGE_BUDGET:
        raise ValueError("Image exceeds the delivery budget even at the minimum scale.")
    images = [record["data"]]
    meta = record["meta"]
    if meta.get("kind") == "page" and not overlay:
        x0, y0, x1, y1 = meta["bbox"]
        if y1 - y0 >= 2 * (x1 - x0):
            tiles = access_image_slices(record["data"], limit=VIEW_BATCH_LIMIT)
            if len(tiles) > 1 and sum(map(_base64_size, tiles)) <= VIEW_IMAGE_BUDGET:
                images = tiles
                meta = {**meta, "overlapping_tiles": len(tiles), "tile_order": "top_to_bottom"}
    _record_view(task_id, record, bbox is None, overlay)
    return [TextContent(type="text", text=json.dumps(meta, ensure_ascii=False)),
            *(Image(data=data, format="png") for data in images)]


def classify_units(task_id: str, units: dict, groups: list[dict] | None = None) -> dict:
    """Classify viewed pages or layouts. Give the visible purpose and distinguishing features in reason.

    For repeated pages supply groups=[{"unit_ids":["P1","P2"],"decision":{...}}].
    Explicit entries in units take precedence, so only exceptions need individual decisions.
    Skip automatically classified units. For a pending wiring legend, a non-overlay detailed view covering
    its assigned bbox suffices to retain wiring. Otherwise view the whole unit before classifying or overriding it.
    Record one decision per pending unit with roles and a
    reason naming its visible purpose. Omit names and quantities from reason by default; zoom the original before
    citing building or equipment IDs. Check wiring_units, access_units and duplicate_of for overlapping views
    before calling extract separately. Mark a confirmed duplicate view with duplicate_of; equal outline counts
    alone do not establish overlap.
    For overlap_review, zoom and compare gaps, endpoints and labels on all listed pages, including reference
    views. label_counts lists complete three-line label candidates per page. When coverage is equivalent and one
    page has more complete labels, resubmit with that page as extract and the other wiring pages as reference
    (duplicate_of for whole-page duplicates), then extract; never infer missing text or copy overview text into
    a detail page. Zero text matches do not rule out outlined labels.
    Resolve access_review by supplying access.row_tolerance_pt and access.column_tolerance_pt for PDF tables, and
    supply the verified booklet total once in extract's config.declared_totals. When a PDF access table already
    prints its inverter or section number in the cell, omit inverter_id_pattern to read each section's native
    cell. For overlapping images use access.row_tiles instead of rows, one list per image. Only identical
    nonblank string rows at adjoining boundaries are merged.

    A mixed sheet uses regions. Each region carries a singular role, optional bounds [xmin, ymin, xmax, ymax] in
    the same order as view_unit bbox, and its own region_id; a region without bounds covers the whole layout. On
    a CAD model space holding several same-size frames, view each frame candidate's bbox from discover and give
    wiring bounds over only the frame carrying its own wiring, plus a drawing region for the other confirmed
    non-wiring frames. An access region nests its table spec under access; access tables and system views keep
    their own roles. bbox is not a field; use bounds.
    Generic form:
    {"P1": {"decision": "extract", "roles": ["wiring", "access"], "reason": "...", "regions": [
      {"region_id": "roof-A", "role": "wiring", "bounds": [xmin, ymin, xmax, ymax]},
      {"region_id": "table-A", "role": "access", "access": {"data_x_bounds_pt": [xmin, xmax]}}]}}
    """
    return tools.classify_units(task_store(), task_id, units, groups=groups)


def extract(task_id: str, config: dict | None = None) -> dict:
    """Extract UID relations with reviewed partial coverage. Supply device_inventory
    entries with key, kind, source_ref, basis and optional original_code, parent_key, usage_status, candidate_keys.
    For reliable alignment use registration_controls with source_ref, target_ref, paired source_points,
    target_points, basis, tolerance in target units and type affine or projective. Use one target page,
    at least 4 or 5 independent points respectively. The last pair is reserved for verification.
    Unordered route corrections may include disjoint confirmed_segments. Use module_updates for original_code.

    Extract regions or apply corrections and recompute the station checks.

    Start with no config or only declared_totals (module_count and the unchanged source_ref from view_unit).
    Check reverse_check and issue_groups for omitted wiring, access cells and unsupported edges. Inspect the
    affected originals together. Deferring an unsupported adjacency preserves confirmed segments only.
    Correct contradictory assignments and compare module_check and topology_summary with the original.
    Cross-match groups include bounded locators; when locators_omitted is present, read that group's pages for
    the complete records.
    config.parameters maps group names to option objects: {module, cable, label} for PDF, {module_layer,
    wire_layer} for CAD, {raster_wiring, label} for a full-page scan. Only select names defined in
    config.parameters; a single group needs no by_role. A CAD group replaces the saved group as a whole, so
    retain valid fields such as label_layer. A malformed group stops before results change; pass
    {"parameters": {}} to clear saved groups and reuse automatic measurement.
    For outline_review send config.outline_reviews keyed by region_id with a list of exclusions (seqnos, reason).
    Use [] to keep all reviewed outlines. Measured parameters are reused automatically.
    config.revisions accepts revision_id, action (propose, supersede or revoke), target, change, basis,
    original source_ref and depends_on. For supersede or revoke set replaces to the prior id. Omit change
    for revoke. Use target={"kind":"artifact","role":"topology","path":["relations",
    "string_connections",{"string_uid":"..."}, "mppt","target_uid"]} and change={"value":...} to propose a derived
    value. Supply the upstream corrections or parameters in the same call. Rebuild checks the proposal.
    Paths use keys, indices or unique selectors. Roles include manifest, topology, issues, labels, result,
    units, discovery, corrections, settings and region (start with region_id). Revisit invalidations on the original.
    Correct a problem directly in config.corrections. Each electrical entry needs region_id, basis and either
    route_id or rows listing route_id plus device fields, with at least one of inverter_id, mppt, terminal per
    target. An electrical batch shares region_id, basis, status, source_ref or source_refs and optional inverter_id
    across its rows. Confirmed entries need original views. Mark inferences with status="inferred".
    Route corrections need region_id, route_id, basis and exactly one of ordered_module_ids or member_ids.
    Ordered corrections default to traced, and explicit status="inferred" stays inferred through publication.
    Omit status on a same-order or reversed direction-only change to keep an existing inferred route.
    member_ids keeps status="membership_only" without inventing order or series edges.
    Defer many same-cause issues at once with a group entry {"type": "unresolved_group", "group": "<group>",
    "reason": ..., "checked_refs": [...]}. It expands to one unresolved decision per issue in that group, and
    every one must pass the same checked_refs evidence check; nothing is deferred automatically and already
    unresolved issues are skipped. Send relation, route, access or electrical corrections in their own extract
    first, then defer groups in a separate extract: a combined batch rewrites issue_id.
    For a missing_inverter, missing_mppt or missing_terminal decision or matching unresolved_group, optionally
    include candidate_inverter_ids, candidate_mppts or candidate_terminals with non-empty unique device values
    read from the original. Candidates keep the issue unresolved with a null connection value and never replace
    native conflict candidates; omit them when no reviewed candidate exists.
    Track geometric order without polarity. Terminal identifiers describe inverter inputs.
    The reply includes review and automatic_repairs summaries. Use review_evidence for grouped original
    or comparison evidence and a review_ref for unresolved_group. Set config.auto_repair to {"disable": true}
    to skip deterministic repair, or {"reject": [{"repair_id": ..., "reason": ...}]} to reject an adopted repair.
    """
    prepared = dict(config or {})
    corrections = _expand_group_decisions(task_id, prepared.get("corrections"))
    if corrections is not prepared.get("corrections"):
        prepared["corrections"] = corrections
    result = tools.extract(task_store(), task_id, prepared)
    result["issue_groups"] = _issue_groups_summary(tools.read_artifact(task_store(), task_id, "issues"))
    return result


def _glyph_evidence(task_id, region_id, page):
    return _glyph_reply(_glyph_evidence_data(task_id, region_id, page, store=task_store()))


def _glyph_reply(evidence):
    if "meta" in evidence:
        return [TextContent(type="text", text=json.dumps(evidence["meta"], ensure_ascii=False)),
                Image(data=evidence["image"], format="png")]
    return evidence


def review_evidence(task_id: str, groups: list[str], mode: str = "original", page: int = 1):
    """Read grouped issue evidence as original or comparison images.

    Each returned, sufficiently clear original tile is recorded as viewed evidence. Use the returned
    review_ref with unresolved_group decisions after viewing the tiles that cover the group, or omit
    review_ref to accumulate all currently available original evidence for the group. Downscaled tiles
    are marked overview and comparison tiles explain the extraction; neither can close an issue. Large
    groups return pages; follow next_page.
    """
    result = tools.review_evidence(task_store(), task_id, groups, mode, page)
    meta = result["meta"]
    content: list[Any] = [TextContent(type="text", text=json.dumps(meta, ensure_ascii=False))]
    for tile in result["tiles"]:
        content.append(TextContent(type="text", text=json.dumps(tile["meta"], ensure_ascii=False)))
        content.append(Image(data=tile["image"], format="png"))
    return content


def _expand_group_decisions(task_id, corrections):
    store = task_store()
    directory = store.task_directory(task_id)
    ledger = store.read_artifact(task_id, "units")
    try:
        issues_doc = tools.read_artifact(store, task_id, "issues")
    except (OSError, ValueError):
        issues_doc = {"issues": []}
    return _review_contracts.expand_review_group_corrections(
        directory, ledger, corrections, issues_doc, task_id=task_id)


ISSUES_PAGE_BUDGET = 16_000




def _issue_pages(document, budget):
    """Pack issue records, in order, into pages whose reply stays under the JSON budget."""
    return _pack_issue_records(document, document["issues"], budget)


def _pack_issue_records(document, issues, budget):
    """Pack the given issue records, in order, into pages whose reply stays under the JSON budget."""
    records = []
    for issue in issues:
        records.extend(_issue_records(document, issue, budget))
    pages: list[Any] = []
    current: list[Any] = []
    for record in records:
        if current and _reply_size(document, current + [record]) > budget:
            pages.append(current)
            current = []
        current.append(record)
    if current:
        pages.append(current)
    return pages


def _reply_size(document, records):
    """Upper bound on the reply bytes: pad page and pages to their widest form."""
    return _json_size(_issues_response(document, records, 9999, 9999))


def _issues_response(document, records, page, pages):
    return {
        "page": page,
        "pages": pages,
        "issues_total": len(document["issues"]),
        "open": document.get("open"),
        "unresolved": document.get("unresolved"),
        "records": records,
    }


def _issue_records(document, issue, budget):
    """Records for one issue, each fitting a page of the large issues reply.

    A record is either the whole issue or, when it does not fit, a head record with the non-list
    fields followed by one bounded slice record per list field, all sharing issue_id and a part marker.
    """
    if _reply_size(document, [issue]) <= budget:
        return [issue]
    identity = {"issue_id": issue["issue_id"]}
    records = [{**{field: value for field, value in issue.items()
                   if not isinstance(value, list) or not value},
                "part": {"field": None, "index": 0, "count": 1}}]
    for key, values in issue.items():
        if not isinstance(values, list) or not values:
            continue
        marker = {"field": key, "index": len(values), "count": len(values),
                  "first": len(values), "last": len(values), "total": len(values)}
        empty = _reply_size(document, [{**identity, key: [], "part": marker}])
        step = max(_reply_size(document, [{**identity, key: values[:1], "part": marker}]) - empty, 1)
        size = max((budget - empty) // step, 1)
        slices, start = [], 0
        while start < len(values):
            size = min(size, len(values) - start)
            while size > 1 and _reply_size(
                    document, [{**identity, key: values[start:start + size], "part": marker}]) > budget:
                size -= 1
            slices.append((start, start + size))
            start += size
        for index, (first, last) in enumerate(slices):
            records.append({**identity, key: values[first:last],
                            "part": {"field": key, "index": index, "count": len(slices),
                                     "first": first, "last": last, "total": len(values)}})
    return records


def _paged_issues(document, page):
    pages = _issue_pages(document, ISSUES_PAGE_BUDGET)
    if not pages:
        raise ValueError("The issues artifact has no entries to page.")
    if isinstance(page, bool) or not isinstance(page, int) or not 1 <= page <= len(pages):
        raise ValueError(f"Use page in 1..{len(pages)} for issues.")
    return _issues_response(document, pages[page - 1], page, len(pages))


def _paged_group(document, group_key, page):
    issues = [issue for issue in document["issues"] if _issue_group(issue) == group_key]
    if not issues:
        available = ", ".join(sorted({_issue_group(issue) for issue in document["issues"]})) or "none"
        raise ValueError(f"Unknown issue group {group_key!r}. Groups: {available}.")
    pages = _pack_issue_records(document, issues, ISSUES_PAGE_BUDGET - ISSUES_GROUP_RESERVE)
    if isinstance(page, bool) or not isinstance(page, int) or not 1 <= page <= len(pages):
        raise ValueError(f"Use page in 1..{len(pages)} for group {group_key!r}.")
    unresolved = sum(1 for issue in issues if issue.get("status") == "unresolved")
    return {
        "group": group_key,
        "page": page,
        "pages": len(pages),
        "group_total": len(issues),
        "issues_total": len(document["issues"]),
        "open": len(issues) - unresolved,
        "unresolved": unresolved,
        "records": pages[page - 1],
    }




def read_artifact(task_id: str, role: str = "topology", region_id: str | None = None,
                  string_id: str | None = None, page: int | None = None,
                  group: str | None = None, unit_id: str | None = None) -> dict:
    """Read a saved artifact or generated evidence.

    role="station" returns the selected 2.0 report and UID relations in pages of ten strings.
    Use role="station", string_id=<string_uid> for one series, its checked edges and original evidence.
    After the initial scope is saved, role="first_trial" reads the isolated preliminary topology by page or string_id.
    Small artifacts return their saved JSON unchanged. An oversized manifest without string_id returns exact
    counts, bounded region locators and selector examples; read topology again with page=N for every string row,
    then manifest with string_id for one route's modules, terminal evidence and access rows. Add string_id to
    topology or manifest to read one string. In 2.0 details, source_ref alone denotes a single module source.
    Original paths include edges touching the string. Oversized details keep only referenced source entries and
    mark source_scope="string_refs". If modules still exceed the budget, read page=1..pages and use module_total
    and next_page to recover every module. With detail_scope="station_relations", use role="station" and the
    string UID for evidence instead of repeated raw observations. unresolved_scope="issue_refs" links to issues.
    role="skill" returns {name, content} with this project's SKILL.md body for a blind agent to read.
    For role="discovery" or "units", add page=N (1-based unit position) or unit_id="P1" to read one raw
    page/layout or one full unit; without a selector each role returns its saved artifact unchanged.
    For an oversized discovery record, page=N alone still selects unit N, while unit_id="P1", page=N reads
    record page N of the returned pages/next_page (projection="discovery_record"); merge each page's record
    by field and concatenate any list listed in record_slices by field/start/end/total.
    For role="issues", add group="<group>" from issue_groups to read one root-cause group's records in pages, and
    page=N (1-based) to read one bounded page; every record keeps its issue_id and source_ref, so the original
    can be reopened with view_unit. Without group, add page=N to read one bounded page of the whole issue list:
    the reply carries page, pages, issues_total and that page's records. Read pages as needed to locate one issue;
    reconstructing the whole list needs every page 1..pages merged in records order. An issue too large for one
    page becomes several records that share issue_id: a head record (part.field null) holds its non-list fields
    and each further record carries one numbered slice of a list field.
    For role="review_groups", page=N returns a bounded page of review groups with objects, pages, blocking
    status and viewed/missing evidence counts; the full list is available by following pages.
    For role="glyphs", region_id lists generated sheets; page=N (1-based sheet) returns that sheet's glyph IDs
    and PNG.
    For role="topology", add page=N to list every string as a compact row (string_id, region_id, route_id,
    label_text, module and edge counts, direction_basis, inverter/mppt/terminal with their statuses, open_issues),
    so a large topology can be scanned by page and one string_id can then be read. With string_id, page=N instead
    selects a module-detail page when the reply reports projection="string_modules". Without page the whole saved
    topology is returned unchanged.
    """
    if role == "skill":
        task_store().task_directory(task_id)
        path = _skill_doc_path()
        return {"name": path.name, "content": path.read_text(encoding="utf-8")}
    if role == "review_groups":
        if region_id is not None or string_id is not None or unit_id is not None or group is not None:
            raise ValueError("Use page with role='review_groups'.")
        store = task_store()
        issues_doc = tools.read_artifact(store, task_id, "issues")
        document = _review_contracts.ensure_review_groups(
            store.task_directory(task_id), issues_doc, task_id=task_id)
        ledger = store.read_artifact(task_id, "units")
        return _review_contracts.review_groups_page(
            document, 1 if page is None else page, directory=store.task_directory(task_id),
            ledger=ledger, task_id=task_id, issues=issues_doc.get("issues"))
    if unit_id is not None and role not in ("discovery", "units"):
        raise ValueError("unit_id selects discovery or units.")
    if role == "glyphs":
        if string_id is not None:
            raise ValueError("Use region_id and page, not string_id, for glyph sheets.")
        if region_id is None:
            raise ValueError("Use region_id with role='glyphs'.")
        return _glyph_evidence(task_id, region_id, page)
    if group is not None:
        if role != "issues":
            raise ValueError("group selects an issue group; use role='issues'.")
        if region_id is not None or string_id is not None:
            raise ValueError("Use group with role='issues'; drop region_id and string_id.")
        return _paged_group(tools.read_artifact(task_store(), task_id, "issues"), group, 1 if page is None else page)
    if region_id is not None:
        raise ValueError("region_id selects glyph sheets; use role='glyphs'.")
    if role in ("discovery", "units") and (page is not None or unit_id is not None):
        if string_id is not None:
            raise ValueError("Use page or unit_id to select a discovery unit.")
        return _discovery_artifact(task_id, role, page, unit_id)
    if role == "station":
        if string_id is not None and page is not None:
            raise ValueError("Select a station page or one string UID")
        return tools.station_page(task_store(), task_id, 1 if page is None else page, string_uid=string_id)
    if role == "first_trial":
        store = task_store()
        directory = store.task_directory(task_id)
        if not (directory / "initial_scope.json").exists() or not (directory / "first_trial.json").exists():
            raise ValueError("Independent scope or first measurement is not ready")
        preliminary = store.read_json(directory / "first_trial.json")
        topology = preliminary["topology"]
        if topology is None:
            return {"status": "no_topology", "problems": preliminary["problems"][:10]}
        if string_id is not None:
            return _string_detail(topology, "topology", string_id, page)
        return _paged_strings(topology, 1 if page is None else page)
    artifact = tools.read_artifact(task_store(), task_id, role)
    if string_id is not None:
        if role in ("topology", "manifest"):
            return _string_detail(artifact, role, string_id, page)
        raise ValueError("string_id selects topology or manifest records.")
    if page is not None:
        if role == "issues":
            return _paged_issues(artifact, page)
        if role == "topology":
            return _paged_strings(artifact, page)
        raise ValueError("page selects issue groups or the topology string listing.")
    if role == "manifest" and _json_size(artifact) > MANIFEST_DIRECT_BUDGET:
        return _manifest_summary(artifact)
    return artifact


DISCOVERY_RECORD_BUDGET = 40_000


def _discovery_reply(unit_id, source_ref, record, slices, page, pages):
    reply = {
        "unit_id": unit_id,
        "source_ref": source_ref,
        "projection": "discovery_record",
        "page": page,
        "pages": pages,
        "next_page": page + 1 if page < pages else None,
        "record": dict(record),
    }
    if slices:
        reply["record_slices"] = slices
    return reply


def _discovery_page_fits(unit_id, source_ref, record, slices):
    # Four-digit placeholders upper-bound the page/pages/next_page fields.
    probe = _discovery_reply(unit_id, source_ref, record, slices, 9998, 9999)
    return _json_size(probe) <= DISCOVERY_RECORD_BUDGET


def _discovery_pages(unit_id, source_ref, record):
    """Pack one discovery record into pages of whole fields, splitting only an oversized list."""
    if not _discovery_page_fits(unit_id, source_ref, {}, []):
        raise ValueError(
            f"Discovery wrapper for unit {unit_id!r} exceeds the {DISCOVERY_RECORD_BUDGET}-byte "
            "page budget and cannot be delivered without loss.")
    pages: list[Any] = []
    current: dict[Any, Any] = {}
    current_slices: list[Any] = []

    def flush():
        nonlocal current, current_slices
        if current or current_slices:
            pages.append({"record": current, "slices": current_slices})
            current, current_slices = {}, []

    for field, value in record.items():
        if _discovery_page_fits(
                unit_id, source_ref, {**current, field: value}, current_slices):
            current[field] = value
            continue
        if _discovery_page_fits(unit_id, source_ref, {field: value}, []):
            flush()
            current[field] = value
            continue
        flush()
        if not isinstance(value, list) or not value:
            raise ValueError(
                f"Discovery record field {field!r} for unit {unit_id!r} exceeds the "
                f"{DISCOVERY_RECORD_BUDGET}-byte page budget and cannot be delivered without loss.")
        total = len(value)
        start = 0
        while start < total:
            def slices_at(end):
                return [{"field": field, "start": start, "end": end, "total": total}]

            if not _discovery_page_fits(
                    unit_id, source_ref, {field: value[start:start + 1]}, slices_at(start + 1)):
                raise ValueError(
                    f"Discovery record field {field!r} item {start} for unit {unit_id!r} exceeds the "
                    f"{DISCOVERY_RECORD_BUDGET}-byte page budget and cannot be delivered without loss.")
            low, high, best = start + 1, total, start + 1
            while low <= high:
                middle = (low + high) // 2
                if _discovery_page_fits(
                        unit_id, source_ref, {field: value[start:middle]}, slices_at(middle)):
                    best = middle
                    low = middle + 1
                else:
                    high = middle - 1
            slices = slices_at(best)
            if best < total:
                pages.append({"record": {field: value[start:best]}, "slices": slices})
            else:
                current, current_slices = {field: value[start:best]}, slices
            start = best
    flush()
    return pages or [{"record": {}, "slices": []}]


def _discovery_artifact(task_id, role, page, unit_id):
    ledger = tools.read_artifact(task_store(), task_id, "units")
    units = ledger["units"]
    record_page = page if role == "discovery" and unit_id is not None else None
    if unit_id is not None:
        if role != "discovery" and page is not None:
            raise ValueError("Use page or unit_id, not both.")
        if record_page is not None and (
                isinstance(record_page, bool) or not isinstance(record_page, int) or record_page < 1):
            raise ValueError("Use page as a positive integer for a discovery record.")
        unit = next((item for item in units if item["unit_id"] == unit_id), None)
        if unit is None:
            raise ValueError(f"Unknown unit_id {unit_id!r}")
    else:
        if isinstance(page, bool) or not isinstance(page, int) or not 1 <= page <= len(units):
            raise ValueError(f"Use page in 1..{len(units)} for this drawing.")
        unit = units[page - 1]
    if role == "units":
        return unit
    discovery = tools.read_artifact(task_store(), task_id, "discovery")
    source_id = unit["source_ref"].get("source_id", "main")
    inventory = discovery if source_id == "main" else discovery["references"][source_id]
    records = inventory.get("pages") or inventory.get("layouts") or []
    if "page" in unit["source_ref"]:
        record = next((item for item in records
                       if item.get("page") == unit["source_ref"]["page"]), None)
    else:
        record = next((item for item in records
                       if item.get("layout") == unit["source_ref"].get("layout")), None)
    if record is None:
        raise ValueError(f"No discovery record for unit_id {unit['unit_id']!r}")
    reply = {"unit_id": unit["unit_id"], "source_ref": unit["source_ref"], "record": record}
    if _json_size(reply) <= DISCOVERY_RECORD_BUDGET:
        if record_page is not None and record_page != 1:
            raise ValueError(
                f"Use page in 1..1 for the discovery record of unit_id {unit['unit_id']!r}.")
        return reply
    pages = _discovery_pages(unit["unit_id"], unit["source_ref"], record)
    selected = 1 if record_page is None else record_page
    if selected > len(pages):
        raise ValueError(
            f"Use page in 1..{len(pages)} for the discovery record of unit_id {unit['unit_id']!r}.")
    page_data = pages[selected - 1]
    return _discovery_reply(
        unit["unit_id"], unit["source_ref"], page_data["record"], page_data["slices"],
        selected, len(pages))
