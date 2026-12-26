"""Compile drawing observations and reviewed decisions into UID station relations."""

from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

from .access_order import survey_access
from .devices import build_devices, entity, number
from .drawing import Drawing, assessment, uid
from .integrity import validate_references
from .issues import MODULE_COUNT_FIELD, MODULE_COUNT_MISMATCH
from .snapshot import StationSnapshot, delivery_quality, series_edges, topology_summary
from .station_job import drawing_inputs


REVIEW_TYPES = {
    "device_usage_unknown",
    "registration_unresolved",
    "device_parent_unresolved",
    "terminal_assignment_conflict",
    "code_conflict",
}


def required_reviews(issues, topology):
    # A confirmed local label can still lack a unique equipment identity.
    links = {uid("connection", row["string_uid"]): row for row in topology["connection_observations"]}
    for item in issues:
        if item["type"] in REVIEW_TYPES or (
            item["type"] == "connection_unresolved"
            and links[item["target_uid"]][item["field"] + "_status"] == "confirmed"
        ):
            yield item


def _entities(work, drawing):
    modules = {}
    for mid, row in work["modules"].items():
        ref = row["source_ref"]
        geometry = drawing.geometry(row)
        identifier = row["module_uid"]
        description = "光伏组件轮廓"
        if row.get("original_code"):
            description += f"，原图编号 {row['original_code']}"
        refs = [drawing.observe(r, description) for r in row.get("source_refs") or [ref]]
        modules[mid] = dict(entity(identifier, None, refs), original_code=row.get("original_code"), geometry=geometry)

    strings = {}
    for row in work["strings"]:
        sid = row["string_id"]
        inferred = row.get("label_status") == "inferred"
        if inferred:
            code = sid.split("@", 1)[0]
            inferred_code = code
        else:
            code = row.get("original_code", sid if row.get("label_text") else None)
            inferred_code = None
        description = row["label_evidence"] if inferred else row.get("label_text") or "组串走线"
        refs = [drawing.observe(ref, description) for ref in row["source_refs"]]
        identifier = row["string_uid"]
        strings[sid] = dict(entity(identifier, code, refs), declared_module_count=row.get("declared_module_count"))
        if row.get("original_code") is not None:
            strings[sid]["original_code"] = row["original_code"]
        if inferred:
            strings[sid].update(
                label_status="inferred", label_basis=description,
                inferred_code=inferred_code,
            )
    return modules, strings


def _number_strings(strings, connections, checks, issue):
    # Display codes are unique station-wide. Printed numbers are local to an inverter UID.
    owners = {c["string_uid"]: c["inverter"]["target_uid"] for c in connections}
    counts = Counter((owners[s["uid"]], s["code"]) for s in strings.values())
    duplicates = {i["string_id"] for i in checks if i["type"] == "duplicate_label"}
    conflicts = set()
    for sid, string in strings.items():
        key = string["uid"]
        owner = owners[key]
        if owner is None:
            # Unresolved paths retain their original duplicate-label investigation.
            if sid not in duplicates:
                conflicts.add(key)
        elif counts[owner, string["code"]] > 1:
            conflicts.add(key)
    number(strings.values(), "STR", issue, conflicts=conflicts)


def _reviews(data, strings, station, drawing, issue, preview):
    reviews: dict[Any, Any] = {}
    contract_reviews: dict[str, Any] = {}
    unassigned: dict[str, Any] = {}
    reviewed_refs: set[Any] = set()
    for row in data["issues"]["issues"]:
        if not preview and (row["status"] != "unresolved" or not row.get("checked_refs") or not row.get("resolution")):
            raise ValueError("Issue requires original drawing review")
        kind = row["type"]
        reason = row.get("resolution") or row.get("description") or kind
        refs = [drawing.observe(r, reason) for r in row.get("checked_refs", [])]
        if row["status"] == "unresolved" and row.get("resolution"):
            reviewed_refs.update(refs)
        for source_ref in row.get("source_refs") or []:
            if not source_ref:
                continue
            refs.append(drawing.observe(source_ref, row.get("description") or kind))
        if row.get("source_ref"):
            refs.append(drawing.observe(row["source_ref"], row.get("description") or kind))
        sid = row.get("string_id")
        target = strings.get(sid, station)
        if row.get("contract_issue_uid"):
            contract_reviews[row["contract_issue_uid"]] = (reason, refs)
        elif kind in ("membership_only", "missing_sequence", "missing_route"):
            reviews[sid, "order"] = (reason, refs)
        elif kind in ("original_path_review", "original_path_ambiguous") and row["status"] == "unresolved":
            pairs = row["unsupported_edges"] if kind == "original_path_review" else row["disputed_edges"]
            if pairs:
                reviews[sid, "gaps"] = (pairs, reason, refs)
            issue(kind, target, "order", reason, refs)
        elif kind == "terminal_conflict":
            for string_id in row["string_ids"]:
                reviews[string_id, "terminal"] = dict(row, refs=refs, resolution=reason)
        elif kind in ("module_membership_unresolved", "station_unassigned"):
            for mid in row.get("module_ids", []):
                unassigned[mid] = (reason, refs)
        elif kind == "cross_page_review" and row.get("related_code"):
            reviews[sid, "terminal"] = dict(row, refs=refs, resolution=reason)
        elif kind == "access_table_conflict":
            for field, key in (
                ("inverter", "candidate_inverter_ids"),
                ("mppt", "candidate_mppts"),
                ("terminal", "candidate_terminals"),
            ):
                if row.get(key):
                    review = reviews.setdefault((sid, field), dict(refs=[], resolution=reason))
                    review["refs"].extend(refs)
                    review[key] = sorted(set(review.get(key, []) + row[key]))
        elif kind.startswith(("missing_", "inferred_")) and kind.split("_", 1)[1] in ("terminal", "mppt", "inverter"):
            field = kind.split("_", 1)[1]
            previous = reviews.get((sid, field), {})
            review = dict(row, refs=refs + previous.get("refs", []), resolution=reason)
            for key in ("candidate_inverter_ids", "candidate_mppts", "candidate_terminals"):
                if previous.get(key):
                    review[key] = sorted(set(previous[key] + row.get(key, [])))
            reviews[sid, field] = review
        elif "count" in kind or kind == "declared_total_mismatch":
            field = row.get("field", MODULE_COUNT_FIELD)
            issue(MODULE_COUNT_MISMATCH if field == MODULE_COUNT_FIELD else field + "_mismatch",
                  target, field, reason, refs)
        else:
            issue(kind, target, "order" if "order" in kind else kind, reason, refs)

    return reviews, contract_reviews, unassigned, reviewed_refs


def _split_segments(paths, gaps):
    for path in paths:
        start = 0
        for index, pair in enumerate(zip(path, path[1:]), 1):
            if frozenset(pair) in gaps:
                if index - start >= 2:
                    yield path[start:index]
                start = index
        if len(path) - start >= 2:
            yield path[start:]


def _series(work, modules, strings, drawing, issue, reviews, unassigned, preview):
    claims: list[dict[str, Any]] = []
    series: list[dict[str, Any]] = []
    assigned: set[str] = set()
    observations: defaultdict[Any, set[Any]] = defaultdict(set)
    member_observations: defaultdict[Any, set[Any]] = defaultdict(set)
    for path in work.get("original_paths", []):
        if path.get("member_ids"):
            evidence = drawing.observe(path["source_ref"], "原图线路与标注数量唯一确定组件集合，未判定顺序")
            member_observations[frozenset(path["member_ids"])].add(evidence)
            continue
        evidence = drawing.observe(path["source_ref"], "原图连续线路依次穿过组件轮廓")
        member_observations[frozenset(m for edge in path["edges"] for m in edge)].add(evidence)
        for a, b in path["edges"]:
            observations[frozenset((modules[a]["uid"], modules[b]["uid"]))].add(evidence)
    duplicates = {
        mid for mid, n in Counter(mid for row in work["strings"] for mid in row["member_ids"]).items() if n > 1
    }
    if duplicates and not preview:
        raise ValueError("Duplicate module membership")
    for row in work["strings"]:
        string = strings[row["string_id"]]
        members = [mid for mid in row["member_ids"] if mid not in duplicates]
        disputed = len(members) != len(row["member_ids"])
        assigned.update(members)
        order = row.get("ordered_module_ids") or []
        member_status = row.get("membership_reverse_status")
        observed = member_observations.get(frozenset(members))
        verified = member_status == "supported" and bool(observed) and not disputed
        if not preview and not order and not verified and (row["string_id"], "order") not in reviews:
            raise ValueError("Missing series order review")
        invalid_order = order and (set(order) != set(members) or len(order) != len(members))
        invalid_edges = Counter(map(frozenset, row["edges"])) != Counter(frozenset(p) for p in zip(order, order[1:]))
        if invalid_order or invalid_edges or disputed:
            if not preview:
                raise ValueError(
                    "Series order differs from members" if invalid_order else "Series edges differ from the traced path"
                )
            order = []
        items = [modules[m] for m in order]
        comparable = bool(items) and drawing.orient(items)
        member_ids = sorted(modules[m]["uid"] for m in members)
        refs = string["evidence_uids"]
        reason = row.get("order_basis") or "原图组串走线"
        order_reason, order_refs = reviews.get((row["string_id"], "order"), ("原图未能确定完整串联顺序", []))
        method = "reasoned" if row["status"] == "inferred" else "computed"
        segments = [[modules[mid]["uid"] for mid in segment] for segment in row.get("confirmed_segments", [])]
        flat = [m for segment in segments for m in segment]
        if (
            segments
            and order
            or len(flat) != len(set(flat))
            or not set(flat) <= set(member_ids)
            or any(len(segment) < 2 for segment in segments)
        ):
            if not preview:
                raise ValueError("Invalid confirmed series segments")
            segments = []
        gaps = {}
        membership_refs = refs
        membership_reason = reason if members else order_reason
        if verified:
            membership_refs = refs + sorted(observed or ())
            membership_reason = "原图连续走线覆盖相同的完整组件集合"
        elif member_status:
            membership_refs = refs + order_refs
            membership_reason = "原图存在归属争议" if member_status == "ambiguous" else "原图未能独立核实完整组件集合"
        confirmed = bool(members) and not disputed and (member_status is None or verified)
        gap_review = reviews.get((row["string_id"], "gaps"))
        if row.get("order_gaps"):
            gap_review = (row["order_gaps"], "原图路径成员一致，局部串联顺序不同", membership_refs)
        if gap_review:
            pairs, order_reason, gap_refs = gap_review
            order_refs = order_refs + gap_refs
            for a, b in pairs:
                pair = [modules[a]["uid"], modules[b]["uid"]]
                gaps[frozenset(pair)] = pair
            paths = [[m["uid"] for m in items]] if items else segments
            segments = list(_split_segments(paths, gaps))
            order, items, comparable = [], [], False
        if not confirmed or row.get("reverse_status") == "conflict":
            paths = [[m["uid"] for m in items]] if items else segments
            unsupported = {frozenset(edge) for path in paths for edge in zip(path, path[1:])
                           if frozenset(edge) not in observations}
            segments = list(_split_segments(paths, unsupported))
            order, items, comparable = [], [], False
        rel = dict(
            uid=uid("series", string["uid"]),
            string_uid=string["uid"],
            module_uids=member_ids,
            ordered_module_uids=[m["uid"] for m in items] or None,
            confirmed_segments=segments,
            membership=assessment(confirmed, membership_reason, membership_refs, method),
            order=assessment(
                bool(order), reason if order else order_reason, refs + order_refs, method if order else "reasoned"
            ),
        )
        if gaps:
            rel["unresolved_edges"] = [
                {"module_uids": pair, "evidence_uids": sorted(observations[key])} for key, pair in gaps.items()
            ]
        if "original_paths" in work:
            rel["reverse_status"] = row["reverse_status"]
            rel["membership_reverse_status"] = member_status
            rel["label_binding_status"] = row["label_binding_status"]
            rel["edge_observations"] = [
                {"module_uids": [a, b], "evidence_uids": sorted(observations.get(frozenset((a, b)), ()))}
                for a, b in series_edges(rel)
            ]
        series.append(rel)
        if not confirmed:
            issue("module_membership_unresolved", rel, "membership", membership_reason, membership_refs)
        if not order:
            gap = issue("series_order_unresolved", rel, "order", rel["order"]["basis"], refs + order_refs)
            if verified and (row["status"] == "membership_only" or row.get("order_gaps")):
                gap["status"] = "unresolved"
        elif not comparable:
            issue("registration_unresolved", rel, "numbering_origin", "端点缺少公共显示坐标系", refs)
        if not comparable:
            items = sorted((modules[mid] for mid in members), key=lambda m: m["uid"])
        prefix = "" if comparable else "U"
        for i, module in enumerate(items, 1):
            module["code"] = f"{string['code']}-{prefix}{i:02}"
        if string["declared_module_count"]:
            claims.append(
                dict(
                    target_uid=string["uid"],
                    field="module_count",
                    source="drawing",
                    value=string["declared_module_count"],
                    evidence_uids=refs,
                )
            )
    remaining = sorted(set(modules) - assigned, key=lambda m: modules[m]["uid"])
    for i, mid in enumerate(remaining, 1):
        module = modules[mid]
        module["code"] = f"MOD-U{i:04}"
        if mid not in unassigned and not preview:
            raise ValueError("Missing membership review")
        reason, refs = unassigned.get(mid, ("归属待核查", []))
        issue("module_membership_unresolved", module, "membership", reason, refs + module["evidence_uids"])
    return series, claims


def _counts(data, inputs, drawing, station, strings, modules, issues, claims, preview):
    for row in data["manifest"].get("access_rows", []):
        if row.get("count") and row.get("string_id") in strings:
            refs = [drawing.observe(row.get("count_source_ref") or row["source_ref"], f"接入表块数 {row['count']}")]
            claims.append(
                dict(
                    target_uid=strings[row["string_id"]]["uid"],
                    field="module_count",
                    source="access_table",
                    value=row["count"],
                    evidence_uids=refs,
                )
            )
    provenance = data.get("provenance", {})
    declared = data["settings"].get("declared_totals", {})
    counts = {}
    for kind, actual in (("string", len(strings)), ("module", len(modules))):
        field = kind + "_count"
        values = []
        if field in declared:
            refs = [drawing.observe(declared["source_ref"], f"{field} {declared[field]}")]
            values.append(("drawing", declared[field], refs))
        if kind == "string":
            if inputs.get("expected") is not None:
                values.append(("external", inputs["expected"], []))
            revisions = provenance.get("string_count", {}).get("revisions", [])
            if revisions:
                revision = revisions[-1]
                values.append(
                    ("reasoned", revision["count"], [drawing.observe(revision["source_ref"], revision["basis"])])
                )
        for source, value, refs in values:
            claims.append(dict(target_uid=station["uid"], field=field, source=source, value=value, evidence_uids=refs))
        unique = {v for _, v, _ in values}
        adopted = values[-1][1] if values and (len(unique) == 1 or values[-1][0] == "reasoned") else None
        diff = adopted - actual if adopted is not None else None
        unresolved = any(i["target_uid"] == station["uid"] and i["field"] == field for i in issues.values())
        if (diff or unique and adopted is None) and not unresolved and not preview:
            raise ValueError(f"Missing count review: {field}")
        counts[kind + "s"] = dict(
            declared=adopted,
            extracted=actual,
            difference=diff,
            missing=max(0, diff) if diff is not None else None,
            status="unresolved" if unresolved else "confirmed",
        )
    return counts


def compile_station(job_id, data, inputs, *, preview) -> StationSnapshot:
    inputs = drawing_inputs(inputs)
    if not preview:
        if data["input_hashes"] != {
            Path(k).stem: v["sha256"] for k, v in inputs["files"].items()
        }:
            raise ValueError("Delivery inputs differ from stored drawings")
        if data["issues"]["open"] or data["status"] not in ("completed", "completed_with_unresolved"):
            raise ValueError("Unreviewed delivery")
    drawing = Drawing(job_id, inputs["files"], data["scope"], data["manifest"])
    work = data["topology"]
    station = dict(uid=uid("station", job_id), code=None, name=inputs.get("project"), evidence_uids=[])
    issues: dict[str, Any] = {}

    def issue(kind, target, field, reason, refs=None):
        identifier = uid("issue", kind, target["uid"], field)
        item = issues.setdefault(
            identifier,
            dict(
                uid=identifier,
                type=kind,
                status="open" if preview else "unresolved",
                target_uid=target["uid"],
                field=field,
                reason=reason,
                related_uids=[],
                candidate_uids=[],
                evidence_uids=[],
            ),
        )
        if reason not in item["reason"]:
            item["reason"] += "。" + reason
        item["evidence_uids"] = sorted(set(item["evidence_uids"]) | set(refs or target["evidence_uids"]))
        return item

    modules, strings = _entities(work, drawing)
    reviews, contract_reviews, unassigned, reviewed_refs = _reviews(data, strings, station, drawing, issue, preview)
    devices, relations = build_devices(work, data["manifest"], strings, drawing, issue, reviews)
    survey_access(data["scope"], drawing, devices["inverters"])
    _number_strings(strings, relations["string_connections"], data["issues"]["issues"], issue)
    series, claims = _series(work, modules, strings, drawing, issue, reviews, unassigned, preview)
    frames = {m["geometry"]["coordinate_frame_uid"] for m in modules.values()}
    if len(frames) > 1:
        for key, frame in drawing.frames.items():
            if frame["uid"] in frames and frame["registration_status"] == "independent":
                reason = "缺少可靠跨页空间配准依据"
                issue(
                    "registration_unresolved",
                    frame,
                    "registration_status",
                    reason,
                    [drawing.observe({"unit_id": key}, drawing.units[key]["reason"])],
                )
    relations["series"] = series
    counts = _counts(data, inputs, drawing, station, strings, modules, issues, claims, preview)
    coverage = Counter(u["decision"] for u in drawing.units.values())
    total = len(drawing.units)
    classified = coverage["extract"] + coverage["reference"] + coverage["ignore"]
    if not preview and (not total or classified != total):
        raise ValueError("Incomplete unit coverage")
    topology = dict(
        station=station,
        coordinate_frames=list(drawing.frames.values()),
        coordinate_transforms=drawing.transforms,
        modules=list(modules.values()),
        strings=list(strings.values()),
        relations=relations,
        **devices,
    )
    targets = {r["uid"]: r for rows in relations.values() for r in rows}
    for identifier, (reason, refs) in contract_reviews.items():
        if identifier in issues:
            item = issues[identifier]
            item["reason"] = reason
            item["evidence_uids"] = sorted(set(item["evidence_uids"] + refs))
            if item["type"] in ("connection_unresolved", "device_parent_unresolved"):
                targets[item["target_uid"]][item["field"]].update(
                    basis=reason, method="reasoned", evidence_uids=item["evidence_uids"]
                )
    if not preview:
        for item in required_reviews(issues.values(), work):
            identifier = item["uid"]
            if identifier not in contract_reviews:
                raise ValueError(f"Missing drawing review: {identifier}")
    evidence: dict[str, Any] = dict(
        sources=list(drawing.sources.values()),
        units=list(drawing.units.values()),
        evidence=list(drawing.evidence.values()),
    )
    if preview and "booklet_id" in inputs:
        for row in (*evidence["sources"], *evidence["units"]):
            row.setdefault("booklet_id", inputs["booklet_id"])
    model_confirmation = data.get("provenance", {}).get("model_confirmation_record")
    if isinstance(model_confirmation, dict):
        evidence["model_confirmation"] = model_confirmation
    if preview:
        for item in issues.values():
            if reviewed_refs.intersection(item["evidence_uids"]):
                item["status"] = "unresolved"
    quality = delivery_quality(issues)
    if preview:
        quality = dict(status="preview", unresolved_count=sum(row["status"] == "unresolved" for row in issues.values()))
    report = dict(
        **quality,
        summary=topology_summary(topology),
        claims=claims,
        counts=counts,
        coverage=dict(
            total_units=total,
            classified_units=classified,
            extracted_units=coverage["extract"],
            reference_units=coverage["reference"],
            ignored_units=coverage["ignore"],
        ),
        validation=dict(
            coverage_complete=classified == total,
            references_valid=True,
            replay_consistent=not preview,
            revisions_resolved=not preview,
        ),
    )
    if verification := data.get("result", {}).get("reverse_check"):
        report["reverse_check"] = verification
    snapshot = StationSnapshot(topology, evidence, {"issues": list(issues.values())}, report)
    if not preview:
        validate_references(snapshot.bodies())
    return snapshot
