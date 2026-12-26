"""Project validated drawing facts into the public station contract."""
from collections import Counter
from collections.abc import Mapping

from .confirmations import required_relation_decisions
from .devices import LEVELS, entity, number
from .drawing import Drawing, assessment, uid
from .snapshot import StationSnapshot, delivery_quality, series_edges, topology_summary

FACT_RULES = "drawing-facts/station-6"


def _segments(edges):
    following = {start: end for start, end in edges}
    for start in sorted(following.keys() - set(following.values())):
        path = [start]
        while path[-1] in following:
            path.append(following[path[-1]])
        yield path


def _relations(doc, identifiers, refs, gaps, verification, undirected):
    result: dict[str, list[dict]] = {key: [] for key in ("series", "string_connections", "mppt_inverters", "terminal_mppts")}

    def decision(item):
        return assessment(item["status"] == "confirmed", item["basis"], refs(item),
                          item.get("method") or "observed")

    for row in sorted(doc["relations"], key=lambda r: r["id"]):
        kind = row["kind"]
        link = dict(uid=identifiers[row["id"]])
        if row["id"] in verification:
            link["source_checks"] = verification[row["id"]]
        result[kind].append(link)
        subject = identifiers[row["subject"]]
        if kind == "series":
            checked = link.get("source_checks", {}).get("membership")
            if checked in ("supported", "unresolved"):
                link["membership_reverse_status"] = "supported" if checked == "supported" else "insufficient"
            order = row["order"]["value"]
            edges = {(identifiers[e["from"]], identifiers[e["to"]]): refs(e) for e in row["edges"]}
            link.update(string_uid=subject, membership=decision(row["membership"]), order=decision(row["order"]),
                        module_uids=sorted(identifiers[m] for m in row["membership"]["value"] or []),
                        ordered_module_uids=[identifiers[m] for m in order] if order else None,
                        confirmed_segments=[] if order else list(_segments(edges)))
            link["edge_observations"] = [dict(module_uids=list(pair), evidence_uids=edges[pair])
                                         for pair in series_edges(link)]
            if path := undirected.get(row["id"]):
                # The only authority for these pairs is the server's independent
                # traversal. Their order must not imply a positive terminal.
                modules = [identifiers[m] for m in path["modules"]]
                if (checked != "supported" or order or edges or sorted(modules) != link["module_uids"]
                        or not path["refs"] or not set(path["refs"]) <= set(row["membership"]["refs"])):
                    raise ValueError("Unbound undirected path")
                link["unresolved_edges"] = [
                    dict(module_uids=sorted(pair), evidence_uids=refs(path))
                    for pair in zip(modules, modules[1:])
                ]
            continue
        if kind == "string_connections":
            link["string_uid"] = subject
            fields: tuple[str, ...] = LEVELS
            if position := row.get("connection_order"):
                link["connection_order"] = dict(decision(position), value=position["value"],
                                                 direction=position.get("direction"))
        else:
            link["source_uid"] = subject
            fields = ("target",)
        for key in fields:
            target = row[key]
            candidates = gaps.get((row["id"], key), {}).get("candidates", [])
            link[key] = dict(decision(target), target_uid=identifiers.get(target["value"]),
                             candidates=sorted(identifiers[c] for c in candidates))
    return result


def requirement_counts(checks, missing=0):
    states = Counter(state for row in checks for state in row.values())
    states["missing"] += missing
    counts = dict(total=sum(states.values()), confirmed=states["supported"], unresolved=states["unresolved"],
                  missing=states["missing"], contradicted=states["contradicted"])
    for state in ("insufficient", "not_checked"):
        if states[state]:
            counts[state] = states[state]
    return counts


def quality_summary(requirements, *, issues=(), checked=(), not_checked=(), reviewed=False,
                    delivery_status=None):
    fields = {name: requirements.get(name, 0) for name in (
        "total", "confirmed", "unresolved", "not_checked", "missing", "contradicted", "insufficient",
    )}
    issue_rows = list(issues)
    blocking = [row for row in issue_rows if row.get("severity") == "blocking"]
    unresolved = [row for row in issue_rows if row.get("severity") != "blocking"]
    blocked = (bool(blocking) or fields["total"] <= 0 or fields["missing"] > 0
               or fields["contradicted"] > 0)
    delivery_ready = bool(reviewed and not blocked and fields["confirmed"] > 0)
    delivered = delivery_status in {"completed", "completed_with_unresolved"}
    effective = bool(delivered and delivery_ready and fields["confirmed"] > 0)
    if blocked:
        classification = "incomplete"
    elif not reviewed:
        classification = "local_work" if delivery_status is None else "incomplete"
    elif delivery_status is None:
        classification = "source_review"
    elif not delivered or not delivery_ready:
        classification = "incomplete"
    elif (delivery_status == "completed_with_unresolved" or fields["unresolved"] > 0
          or fields["not_checked"] > 0 or fields["insufficient"] > 0 or unresolved):
        classification = "qualified_unresolved_delivery"
    else:
        classification = "complete_delivery"
    return dict(
        classification=classification,
        delivery_ready=delivery_ready,
        effective_delivery=effective,
        fields=fields,
        issues=dict(blocking=len(blocking), unresolved=len(unresolved)),
        rules=dict(checked=list(checked), not_checked=list(not_checked)),
    )


def relation_statuses(topology):
    rows = {r["uid"]: r for group in topology["relations"].values() for r in group}
    return Counter(rows[k][field]["status"] for k, field in required_relation_decisions(topology))


def compile_facts(inputs, units, doc, receipt, *, namespace=None):
    from .facts import facts_digest

    job = inputs["job_id"]
    if not isinstance(receipt, Mapping):
        raise TypeError("Fact receipt must be a mapping")
    if receipt.get("inventory_id") != doc.get("inventory_id"):
        raise ValueError("RECEIPT_INVENTORY_MISMATCH")
    if receipt.get("rules") != FACT_RULES:
        raise ValueError("RECEIPT_RULES_MISMATCH")
    if receipt.get("facts_digest") != facts_digest(doc):
        raise ValueError("RECEIPT_FACTS_DIGEST_MISMATCH")
    survey = {r["unit_id"]: r for r in doc["survey"]}
    scope = dict(units=[dict(unit_id=k, source_ref=u, signals=dict(u, bounds=u["bbox"]))
                        for k, u in units.items()],
                 decisions={k: dict(r, reason=r["basis"]) for k, r in survey.items()})
    drawing = Drawing(job, inputs["files"], scope, {"source": {}})
    evidence = {e["id"]: e for e in doc["evidence"]}
    observed = {k: drawing.observe(row, row["observation"]) for k, row in evidence.items()}

    def refs(row):
        return sorted({observed[r] for r in row["refs"]})

    for key, unit in drawing.units.items():
        unit.update(roles=sorted(survey[key]["roles"]), evidence_uids=refs(survey[key]))
    identifiers = {r["id"]: uid(r["kind"], namespace or job, r["id"]) for r in doc["objects"] + doc["relations"]}
    gaps = {(g["target"], g["field"]): g for g in doc["gaps"]}
    relations = _relations(doc, identifiers, refs, gaps, receipt.get("verification", {}),
                           receipt.get("undirected_paths", {}))
    issues = []

    def issue(kind, target, field, reason):
        item = dict(uid=uid("issue", kind, target["uid"], field), type=kind, status="unresolved",
                    target_uid=target["uid"], field=field, reason=reason, related_uids=[], candidate_uids=[],
                    evidence_uids=target["evidence_uids"])
        issues.append(item)
        return item

    for (target, field), gap in sorted(gaps.items()):
        item = issue("drawing_gap", dict(uid=identifiers[target], evidence_uids=refs(gap)), field, gap["reason"])
        item.update(attempts=gap["attempts"], candidate_uids=sorted(identifiers[c] for c in gap["candidates"]))

    station = dict(uid=uid("station", job), code=None, name=inputs.get("project"), evidence_uids=[])
    topology = dict(station=station, coordinate_frames=list(drawing.frames.values()), coordinate_transforms=[],
                    relations=relations, modules=[], strings=[], inverters=[], mppts=[], terminals=[])
    access_claims = {c.get("inverter_id"): c for c in doc["claims"]}
    used = {link[level]["target_uid"] for link in relations["string_connections"] for level in LEVELS}
    for obj in sorted(doc["objects"], key=lambda r: r["id"]):
        kind = obj["kind"]
        item = entity(identifiers[obj["id"]], obj.get("original_code"), refs(obj))
        topology[kind + "s"].append(item)
        if kind == "module":
            item["geometry"] = drawing.device_geometry(evidence[obj["refs"][0]], obj["polygon"])
        elif kind == "string":
            item["declared_module_count"] = obj.get("declared_module_count")
            if obj.get("label_status") == "inferred":
                item.update(code=obj["inferred_code"], inferred_code=obj["inferred_code"],
                            label_status="inferred", label_basis=obj["label_basis"])
            elif obj.get("label_status") == "observed":
                item["label_status"] = "observed"
        else:
            geometry = (drawing.device_geometry(evidence[obj["refs"][0]], obj["polygon"])
                        if obj.get("polygon") else None)
            item.update(geometry=geometry,
                        usage_status=obj.get("usage_status") or ("used" if item["uid"] in used else "unknown"))
            if kind == "inverter":
                access = access_claims.get(obj["id"], access_claims[None])
                item.update(name=obj.get("name"), model=obj.get("model"), access_diagram=dict(
                    status=access["value"], basis=access["basis"], evidence_uids=refs(access)))
    number(topology["modules"], "MOD", issue)
    number(topology["inverters"], "INV", issue)
    owners = {c["string_uid"]: c["inverter"]["target_uid"] for c in relations["string_connections"]}
    labels = Counter((owners[s["uid"]], s["code"]) for s in topology["strings"])
    conflicts = {s["uid"] for s in topology["strings"]
                 if not owners[s["uid"]] or labels[owners[s["uid"]], s["code"]] > 1}
    number(topology["strings"], "STR", issue, conflicts=conflicts)
    frames = {m["geometry"]["coordinate_frame_uid"] for m in topology["modules"]}
    if len(frames) > 1:
        for unit in drawing.units.values():
            if unit["frame_uid"] in frames:
                issue("registration_unresolved", dict(uid=unit["frame_uid"], evidence_uids=unit["evidence_uids"]),
                      "registration_status", "缺少可靠跨页空间配准依据")
    coverage = Counter(r["decision"] for r in survey.values())
    review = receipt["review"]
    claims = []
    expected = inputs["expected"]
    if expected is not None:
        claims.append(dict(target_uid=station["uid"], field="string_count", source="external",
                           value=expected, evidence_uids=[]))
    counts = {}
    for field in ("strings", "modules"):
        actual = len(topology[field])
        declared = None
        if field == "strings" and (expected is not None or review["expected_count"] is not None):
            declared = actual
            if expected != actual:
                claims.append(dict(target_uid=station["uid"], field="string_count", source="reasoned", value=actual,
                                   evidence_uids=sorted({e for s in topology[field] for e in s["evidence_uids"]})))
        diff = declared - actual if declared is not None else None
        counts[field] = dict(declared=declared, extracted=actual, difference=diff, missing=diff, status="confirmed")
    delivery = delivery_quality(issues)
    report = dict(**delivery,
                  quality=quality_summary(receipt.get("requirements", {}), issues=issues,
                                          checked=receipt.get("checked", ()),
                                          not_checked=receipt.get("not_checked", ()),
                                          reviewed=True, delivery_status=delivery["status"]),
                  summary=topology_summary(topology), claims=claims, counts=counts,
                  coverage=dict(total_units=len(units), classified_units=len(survey), extracted_units=coverage["extract"],
                                reference_units=coverage["reference"], ignored_units=coverage["ignore"]),
                  validation=dict(coverage_complete=True, references_valid=True, replay_consistent=True,
                                  revisions_resolved=True))
    proof = {k: receipt[k] for k in ("rules", "inventory_id", "facts_digest", "review_id", "replay_id",
                                    "requirements", "checked", "not_checked") if k in receipt}
    proof["relation_statuses"] = dict(relation_statuses(topology))
    records = dict(sources=list(drawing.sources.values()), units=list(drawing.units.values()),
                   evidence=sorted(drawing.evidence.values(), key=lambda r: r["uid"]),
                   source_reviews=[dict(proof, basis=review["basis"])])
    return StationSnapshot(topology, records, {"issues": issues}, report)
