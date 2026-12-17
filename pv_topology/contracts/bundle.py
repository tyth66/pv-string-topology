"""Build one versioned public topology from a selected extraction snapshot."""

import hashlib
from collections import Counter
from pathlib import Path

from .integrity import validate_references
from .devices import build_devices, entity, number
from .drawing import Drawing, assessment, encode, uid


REVIEW_TYPES = {
    "device_usage_unknown",
    "registration_unresolved",
    "device_parent_unresolved",
    "terminal_assignment_conflict",
    "code_conflict",
}


def required_reviews(issues, topology):
    # A confirmed local label can still lack a unique equipment identity.
    links = {uid("connection", row["string_uid"]): row for row in topology["electrical_topology"]["string_connections"]}
    for item in issues:
        if item["type"] in REVIEW_TYPES or (
            item["type"] == "connection_unresolved"
            and links[item["target_uid"]][item["field"] + "_status"] == "confirmed"
        ):
            yield item


def build_bundle(job_id, data, inputs, *, preview=False):
    files = inputs["files"]
    if not preview:
        if data["input_hashes"] != {Path(k).stem: v["sha256"] for k, v in files.items()}:
            raise ValueError("Delivery inputs differ from stored drawings")
        if data["issues"]["open"] or data["status"] not in ("completed", "completed_with_unresolved"):
            raise ValueError("Unreviewed delivery")
    drawing = Drawing(job_id, files, data["scope"], data["manifest"])
    bodies = project_snapshot(job_id, data, inputs, drawing, preview)
    if not preview:
        validate_references(bodies)
    version = hashlib.sha256(encode([job_id, inputs["created_at"], bodies])).hexdigest()
    common = dict(schema_version="2.0", version=version)
    bundle = {}
    artifacts = []
    for role, body in bodies.items():
        name = role + ".json"
        bundle[name] = {**common, **body}
        raw = encode(bundle[name])
        artifacts.append(dict(file=name, role=role, sha256=hashlib.sha256(raw).hexdigest(), size_bytes=len(raw)))
    bundle["manifest.json"] = dict(
        **common,
        job_id=job_id,
        created_at=inputs["created_at"],
        source_uids=[s["uid"] for s in bodies["evidence"]["sources"]],
        artifacts=artifacts,
    )
    return bundle


def _entities(work, drawing, issue):
    modules = {}
    for mid, row in work["modules"].items():
        ref = row["source_ref"]
        geometry = drawing.geometry(row)
        identifier = row.get("module_uid") or uid(
            "module",
            drawing.locate(ref),
            ref.get("entity_handles") or ref.get("seqnos"),
            ref.get("bbox") or sorted(geometry["polygon"]),
        )
        description = "光伏组件轮廓"
        if row.get("original_code"):
            description += f"，原图编号 {row['original_code']}"
        refs = [drawing.observe(r, description) for r in row.get("source_refs") or [ref]]
        modules[mid] = dict(entity(identifier, None, refs), original_code=row.get("original_code"), geometry=geometry)

    strings = {}
    for row in work["strings"]:
        sid = row["string_id"]
        code = row.get("original_code", sid if row.get("label_text") else None)
        refs = [drawing.observe(ref, row.get("label_text") or "组串走线") for ref in row["source_refs"]]
        identifier = row.get("string_uid") or uid("string", row["route_id"])
        strings[sid] = dict(entity(identifier, code, refs), declared_module_count=row.get("declared_module_count"))
    number(strings.values(), "STR", issue)
    return modules, strings


def _reviews(data, strings, station, drawing, issue, preview):
    reviews = {}
    contract_reviews = {}
    unassigned = {}
    reviewed_refs = set()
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
        elif kind == "terminal_conflict":
            for string_id in row["string_ids"]:
                reviews[string_id, "terminal"] = dict(row, refs=refs, resolution=reason)
        elif kind in ("module_membership_unresolved", "unassigned_module", "station_unassigned"):
            for mid in row.get("module_ids", []):
                unassigned[mid] = (reason, refs)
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
            field = row.get("field", "module_count")
            issue(field + "_mismatch", target, field, reason, refs)
        else:
            issue(kind, target, "order" if "order" in kind else kind, reason, refs)

    return reviews, contract_reviews, unassigned, reviewed_refs


def _series(work, modules, strings, drawing, issue, reviews, unassigned, preview):
    claims = []
    series = []
    assigned = set()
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
        if not preview and not order and (row["string_id"], "order") not in reviews:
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
        rel = dict(
            uid=uid("series", string["uid"]),
            string_uid=string["uid"],
            module_uids=member_ids,
            ordered_module_uids=[m["uid"] for m in items] or None,
            confirmed_segments=segments,
            membership=assessment(
                bool(members) and not disputed, reason if members else order_reason, refs + order_refs, method
            ),
            order=assessment(
                bool(order), reason if order else order_reason, refs + order_refs, method if order else "reasoned"
            ),
        )
        series.append(rel)
        if disputed or not members:
            issue("module_membership_unresolved", rel, "membership", "缺少完整成员依据", refs)
        if not order:
            issue("series_order_unresolved", rel, "order", rel["order"]["basis"], refs + order_refs)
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
    return series, len(assigned), claims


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


def project_snapshot(job_id, data, inputs, drawing, preview):
    work = data["topology"]
    station = dict(uid=uid("station", job_id), code=None, name=inputs.get("project"), evidence_uids=[])
    issues = {}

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

    modules, strings = _entities(work, drawing, issue)
    reviews, contract_reviews, unassigned, reviewed_refs = _reviews(data, strings, station, drawing, issue, preview)
    series, assigned_count, claims = _series(work, modules, strings, drawing, issue, reviews, unassigned, preview)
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
    devices, relations = build_devices(work, data["manifest"], strings, drawing, issue, reviews)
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
    if not preview and data["settings"].get("delivery_schema") == "2.0":
        for item in required_reviews(issues.values(), work):
            identifier = item["uid"]
            if identifier not in contract_reviews:
                raise ValueError(f"Missing drawing review: {identifier}")
    evidence = dict(
        sources=list(drawing.sources.values()),
        units=list(drawing.units.values()),
        evidence=list(drawing.evidence.values()),
    )
    summary = dict(
        module_count=len(modules),
        assigned_module_count=assigned_count,
        string_count=len(strings),
        series_edge_count=sum(
            len(segment) - 1
            for r in series
            for segment in ([r["ordered_module_uids"]] if r["ordered_module_uids"] else r["confirmed_segments"])
        ),
        **{k[:-1] + "_count": len(v) for k, v in devices.items()},
    )
    if preview:
        for item in issues.values():
            if reviewed_refs.intersection(item["evidence_uids"]):
                item["status"] = "unresolved"
    report = dict(
        status="preview" if preview else ("completed_with_unresolved" if issues else "completed"),
        summary=summary,
        claims=claims,
        counts=counts,
        unresolved_count=sum(item["status"] == "unresolved" for item in issues.values()),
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
    return {"topology": topology, "issues": {"issues": list(issues.values())}, "evidence": evidence, "report": report}


def page_items(bundle):
    topology = bundle["topology.json"]
    relations = topology["relations"]
    modules = {m["uid"]: m for m in topology["modules"]}
    series = {r["string_uid"]: r for r in relations["series"]}
    links = {r["string_uid"]: r for r in relations["string_connections"]}
    evidence = {e["uid"]: e for e in bundle["evidence.json"]["evidence"]}
    for string in sorted(topology["strings"], key=lambda s: s["uid"]):
        key = string["uid"]
        path = series[key]
        link = links.get(key)
        members = [modules[m] for m in path["ordered_module_uids"] or path["module_uids"]]
        targets = [link[k] for k in ("inverter", "mppt", "terminal")] if link else []
        related = {key, path["uid"], *path["module_uids"], *(t["target_uid"] for t in targets)}
        if link:
            related.add(link["uid"])
        issues = [
            i
            for i in bundle["issues.json"]["issues"]
            if i["target_uid"] in related or related.intersection(i["related_uids"])
        ]
        refs = {
            e
            for obj in [string, *members, *issues, *targets, path["order"], path["membership"]]
            for e in obj["evidence_uids"]
        }
        yield dict(
            string=string,
            series=path,
            connection=link,
            modules=members,
            issues=issues,
            evidence=[evidence[e] for e in sorted(refs)],
        )
