"""Read-only validation of drawing facts against the independent source inventory."""
from __future__ import annotations

from collections import defaultdict
from dataclasses import asdict, dataclass, field

import pymupdf
from pydantic import ValidationError
from shapely.geometry import Polygon

from pv_topology.contracts.artifacts import fingerprint
from pv_topology.contracts.facts import facts_digest, parse_facts
from .fact_inventory import DrawingInventory
from .fact_replay import ReplayRecord, check_computed_methods, check_replay
from .fact_sources import view_requests

RULES = "drawing-facts/station-1"
PARENTS = {"mppt_inverters": ("mppt", "inverter"), "terminal_mppts": ("terminal", "mppt")}
SUBJECTS = {"series": "string", "string_connections": "string", **{k: v[0] for k, v in PARENTS.items()}}


@dataclass
class ValidationReport:
    scope: str | None
    inventory_id: str
    facts_digest: str = ""
    rules: str = RULES
    focus: str | None = None
    issues: list[dict] = field(default_factory=list)
    checked: list[str] = field(default_factory=list)
    not_checked: list[str] = field(default_factory=lambda: [
        "contract", "references", "evidence", "electrical", "station_coverage", "gaps",
        "source_review", "replay", "publication",
    ])

    def checked_rules(self, *rules):
        for rule in rules:
            self.not_checked.remove(rule)
            self.checked.append(rule)

    @property
    def blocking(self):
        return [i["code"] for i in self.issues if i["severity"] == "blocking"]

    def issue(self, code, *targets, severity="blocking", identity=None, **details):
        issue_id = fingerprint([self.inventory_id, self.rules, code, targets, identity])
        self.issues.append(dict(issue_id=issue_id, code=code, severity=severity, targets=list(targets), **details))


def _contains(outer, inner):
    return outer[0] <= inner[0] <= inner[2] <= outer[2] and outer[1] <= inner[1] <= inner[3] <= outer[3]


def _check_evidence(context, evidence, report):
    units = context.units()
    by_unit = defaultdict(list)
    for row in evidence.values():
        unit, rect = row["unit_id"], row["bbox"]
        if unit not in units:
            report.issue("UNKNOWN_UNIT", row["id"], unit)
        elif not _contains(units[unit]["bbox"], rect) or rect[0] == rect[2] or rect[1] == rect[3]:
            report.issue("INVALID_EVIDENCE_BOUNDS", row["id"], unit, refs=[row["id"]],
                         expected=units[unit]["bbox"], observed=rect)
        elif row.get("seqnos") or row.get("entity_handles"):
            by_unit[unit].append(row)
    for unit, rows in by_unit.items():
        location = units[unit]
        source = location["source_id"]
        if "layout" in location:
            from ezdxf import bbox
            from pv_topology.extract.sources import load_dxf_document

            document, _ = load_dxf_document(context.layouts[source])
            entities = {obj.dxf.handle: obj for obj in document.layout(location["layout"])}
            for row in rows:
                if row.get("seqnos"):
                    report.issue("INVALID_PRIMITIVE", row["id"], unit, refs=[row["id"]])
                for handle in row.get("entity_handles") or []:
                    entity = entities.get(handle)
                    if entity is not None:
                        bounds = bbox.extents([entity], fast=True)
                        if bounds.has_data and _contains(row["bbox"], [bounds.extmin.x, bounds.extmin.y,
                                                                      bounds.extmax.x, bounds.extmax.y]):
                            continue
                    report.issue("INVALID_PRIMITIVE", row["id"], unit, identity=handle, refs=[row["id"]], observed=handle)
            continue
        with pymupdf.open(stream=context.originals[source], filetype="pdf") as pdf:
            page = pdf[location["page"] - 1]
            rotation = page.rotation_matrix
            shapes = {d["seqno"]: d["rect"] * rotation for d in page.get_drawings()}
            for row in rows:
                if row.get("entity_handles"):
                    report.issue("INVALID_PRIMITIVE", row["id"], unit, refs=[row["id"]])
                for seq in row.get("seqnos") or []:
                    if seq not in shapes or not _contains(row["bbox"], shapes[seq]):
                        report.issue("INVALID_PRIMITIVE", row["id"], unit, identity=seq, refs=[row["id"]], observed=seq)


def _check_modules(objects, evidence, report):
    identical = defaultdict(list)
    for oid, obj in objects.items():
        if obj["kind"] != "module" and obj.get("polygon") is None:
            continue
        refs = [evidence[r] for r in obj["refs"]]
        polygon = Polygon(obj["polygon"])
        if not polygon.is_valid or len({r["unit_id"] for r in refs}) != 1 or not any(
            _contains(r["bbox"], polygon.bounds) for r in refs
        ):
            report.issue("MODULE_OUTSIDE_EVIDENCE", oid, refs=obj["refs"])
        elif obj["kind"] == "module":
            identical[refs[0]["unit_id"], polygon.normalize().wkb].append(oid)
    for ids in identical.values():
        if len(ids) > 1:
            report.issue("DUPLICATE_MODULE_GEOMETRY", *sorted(ids), refs=sorted({r for i in ids for r in objects[i]["refs"]}))


def _check_survey(doc, units, evidence, objects, report):
    survey = {}
    extracted = {evidence[ref]["unit_id"] for ref in _refs([doc["objects"], doc["relations"]])}
    wiring = {evidence[ref]["unit_id"] for obj in objects.values()
              if obj["kind"] in {"module", "string"} for ref in obj["refs"]}
    for row in doc["survey"]:
        unit = row["unit_id"]
        if unit in survey:
            report.issue("DUPLICATE_SURVEY", unit)
        survey[unit] = row
        if unit not in units or {evidence[r]["unit_id"] for r in row["refs"]} != {unit}:
            report.issue("SURVEY_SOURCE_MISMATCH", unit)
        missing_wiring = ("wiring" in row["roles"] and not row.get("duplicate_of")
                          and (row["decision"] != "extract" or unit not in wiring))
        if missing_wiring or row["decision"] == "extract" and unit not in extracted:
            report.issue("EMPTY_EXTRACTION", unit)
        if unit in extracted and row["decision"] == "ignore":
            report.issue("IGNORED_SOURCE", unit)
    for unit in units.keys() - survey.keys():
        report.issue("MISSING_SURVEY", unit, locations=[dict(unit_id=unit, bbox=units[unit]["bbox"])])
    for unit, row in survey.items():
        original = row.get("duplicate_of")
        if original is not None and (original not in survey or survey[original].get("duplicate_of") is not None
                                     or row["decision"] == "extract" or survey[original]["decision"] == "ignore"):
            report.issue("INVALID_DUPLICATE", unit, original)
    if not any(r["decision"] == "extract" and "wiring" in r["roles"] for r in survey.values()):
        report.issue("MISSING_WIRING_SURVEY")
    claims = doc["claims"]
    access = {k for k, row in survey.items() if "access" in row["roles"] and row["decision"] != "ignore"}
    if len(claims) != 1 or claims[0]["value"] == "pending":
        report.issue("ACCESS_SURVEY_REQUIRED")
    elif (claims[0]["value"] == "present") != bool(access) or (
        not access and any(row.get("connection_order") for row in doc["relations"])
    ):
        report.issue("ACCESS_SURVEY_CONFLICT")
    elif access:
        rows = [(r["id"], r["connection_order"]) for r in doc["relations"] if r.get("connection_order")]
        for target, item in [("access_diagram", claims[0]), *rows]:
            if not any(evidence[ref]["unit_id"] in access for ref in item["refs"]):
                report.issue("ACCESS_EVIDENCE_REQUIRED", target, refs=item["refs"])


def _check_series(row, objects, evidence, report, paths):
    path = paths[row["id"]]
    sid = row["subject"]
    members = row["membership"]["value"] or []
    known = set(members)
    member_refs = row["membership"]["refs"]
    order_refs = row["order"]["refs"]
    if len(members) != len(known):
        report.issue("DUPLICATE_MEMBER", sid, fields=[path + "/membership"], refs=member_refs,
                     expected=len(known), observed=len(members))
    for member in known:
        if objects.get(member, {}).get("kind") != "module":
            report.issue("INVALID_MEMBER", sid, member, fields=[path + "/membership"], refs=member_refs)
    count = objects[sid].get("declared_module_count")
    if count is not None and members and count != len(known):
        report.issue("MODULE_COUNT_MISMATCH", sid, expected=count, observed=len(known),
                     fields=[paths[sid] + "/declared_module_count", path + "/membership"],
                     refs=member_refs + objects[sid]["refs"])
    order = row["order"]["value"]
    edges = [(edge["from"], edge["to"]) for edge in row["edges"]]
    for edge in row["edges"]:
        units = {evidence[r]["unit_id"] for r in edge["refs"]}
        for endpoint in (edge["from"], edge["to"]):
            if endpoint in objects and not any(evidence[r]["unit_id"] in units for r in objects[endpoint]["refs"]):
                report.issue("EDGE_SOURCE_MISMATCH", sid, endpoint, identity=[edge["from"], edge["to"]],
                             fields=[path + "/edges"], refs=edge["refs"] + objects[endpoint]["refs"])
    if order is not None:
        if len(order) != len(known) or set(order) != known:
            report.issue("INVALID_SERIES_ORDER", sid, fields=[path + "/membership", path + "/order"],
                         refs=member_refs + order_refs, expected=sorted(known), observed=order)
        expected = list(zip(order, order[1:]))
        if sorted(edges) != sorted(expected):
            report.issue("SERIES_EDGE_MISMATCH", sid, expected=expected, observed=sorted(edges),
                         fields=[path + "/order", path + "/edges"],
                         refs=[*order_refs, *_refs(row["edges"])])
    elif edges:
        starts = {a for a, _ in edges}
        ends = {b for _, b in edges}
        links = dict(edges)
        visited = set()
        for node in starts - ends:
            while node in links and node not in visited:
                visited.add(node)
                node = links[node]
        if len(visited) != len(edges) or len(ends) != len(edges) or not (starts | ends) <= known:
            report.issue("INVALID_SERIES_SEGMENTS", sid, fields=[path + "/edges"], observed=sorted(edges),
                         refs=list(_refs(row["edges"])))


def _check_gaps(doc, unresolved, objects, report):
    seen = set()
    for gap in doc["gaps"]:
        key = gap["target"], gap["field"]
        if key in seen or key not in unresolved:
            report.issue("INVALID_GAP", *key, refs=gap["refs"])
        elif any(objects.get(c, {}).get("kind") != unresolved[key][0] for c in gap["candidates"]):
            report.issue("INVALID_GAP_CANDIDATE", *key, refs=gap["refs"])
        else:
            report.issue("UNRESOLVED", *key, severity="unresolved", refs=gap["refs"], reason=gap["reason"])
        seen.add(key)
    for key in unresolved.keys() - seen:
        _, path, refs = unresolved[key]
        report.issue("MISSING_GAP", *key, fields=[path], refs=refs)


def _index_relations(relations, objects, focus, report):
    rows = {}
    owners = defaultdict(list)
    for index, row in enumerate(relations):
        kind, subject = row["kind"], row["subject"]
        key = kind, subject
        if key in rows:
            report.issue("DUPLICATE_RELATION", subject, kind)
        if objects.get(subject, {}).get("kind") != SUBJECTS[kind]:
            report.issue("INVALID_SUBJECT", row["id"], subject)
            continue
        rows[key] = row
        if kind == "series":
            for member in set(row["membership"]["value"] or []):
                owners[("membership", member)].append((subject, index))
        if kind == "string_connections":
            terminal = row["terminal"]["value"]
            if terminal is not None:
                owners[("terminal", terminal)].append((subject, index))
            pos = row.get("connection_order")
            if pos and pos["value"] is not None:
                inv = row["inverter"]["value"]
                if inv is None:
                    report.issue("ORDER_WITHOUT_INVERTER", subject)
                else:
                    owners[("connection_order", (inv, pos["value"]))].append((subject, index))
    for (name, target), entries in owners.items():
        subjects = sorted(s for s, _ in entries)
        if len(entries) <= 1 or focus is not None and focus not in subjects:
            continue
        code = {"membership": "MODULE_MULTIPLE_MEMBERSHIP", "terminal": "TERMINAL_OCCUPIED",
                "connection_order": "DUPLICATE_CONNECTION_ORDER"}[name]
        refs = objects.get(target, {}).get("refs", [])
        if name == "connection_order":
            refs = sorted({r for _, i in entries for r in relations[i][name]["refs"]})
            target = target[0]
        report.issue(code, target, *subjects, fields=[f"/relations/{i}/{name}" for _, i in entries],
                     refs=refs, expected={"max_confirmed_owners": 1},
                     observed={"confirmed_owners": subjects})
    return rows, owners


def _check_relations(doc, objects, evidence, focus, report):
    rows, owners = _index_relations(doc["relations"], objects, focus, report)
    paths = {r["id"]: f"/{section}/{i}" for section in ("objects", "relations") for i, r in enumerate(doc[section])}
    unresolved = {}
    for (kind, subject), row in rows.items():
        if focus is not None and focus != subject and kind not in PARENTS:
            continue
        path = paths[row["id"]]
        if kind == "series":
            _check_series(row, objects, evidence, report, paths)
            fields = {"membership": "module", "order": "module"}
        elif kind in PARENTS:
            fields = {"target": PARENTS[kind][1]}
        else:
            fields = {name: name for name in ("inverter", "mppt", "terminal")}
            if row.get("connection_order"):
                fields["connection_order"] = "position"
            for parent, (child, ancestor) in PARENTS.items():
                child_id = row[child]["value"]
                parent_row = rows.get((parent, child_id))
                if child_id and not parent_row:
                    report.issue("MISSING_PARENT", subject, child_id, identity=child, fields=[path + "/" + child],
                                 refs=row[child]["refs"])
                if parent_row:
                    value = parent_row["target"]["value"]
                    if value and value != row[ancestor]["value"]:
                        report.issue("PARENT_MISMATCH", subject, child_id, value, identity=ancestor,
                                     fields=[path + "/" + ancestor, paths[parent_row["id"]] + "/target"],
                                     refs=row[ancestor]["refs"] + parent_row["target"]["refs"],
                                     expected=value, observed=row[ancestor]["value"])
        for name, target_kind in fields.items():
            value = row[name]["value"]
            if value is None:
                unresolved[row["id"], name] = target_kind, path + "/" + name, row[name]["refs"]
            elif kind != "series" and name != "connection_order" and objects.get(value, {}).get("kind") != target_kind:
                report.issue("INVALID_TARGET", row["id"], name, value, fields=[path + "/" + name],
                             refs=row[name]["refs"], expected=target_kind, observed=objects.get(value, {}).get("kind"))

    if focus is not None:
        if ("series", focus) not in rows:
            report.issue("MISSING_SERIES", focus, refs=objects[focus]["refs"])
        return
    if not any(key[0] == "membership" for key in owners):
        report.issue("EMPTY_TOPOLOGY")
    for oid, obj in objects.items():
        for relation, subject_kind in SUBJECTS.items():
            if obj["kind"] == subject_kind and (relation, oid) not in rows:
                report.issue("MISSING_" + relation.upper(), oid, refs=obj["refs"])
        if obj["kind"] == "module" and ("membership", oid) not in owners:
            unresolved[oid, "membership"] = "string", paths[oid], obj["refs"]
    _check_gaps(doc, unresolved, objects, report)


def _refs(value):
    if isinstance(value, list):
        for item in value:
            yield from _refs(item)
    elif isinstance(value, dict):
        for name, item in value.items():
            if name == "refs":
                yield from item
            else:
                yield from _refs(item)


def validate(raw: str | bytes, *, context: DrawingInventory, scope: str | None = None,
             task_id: str | None = None, replay: ReplayRecord | None = None,
             engine_proofs: dict | None = None) -> ValidationReport:
    report = ValidationReport(scope, context.inventory_id)
    report.checked_rules("contract")
    try:
        doc = parse_facts(raw)
    except ValidationError as exc:
        for error in exc.errors(include_input=False, include_url=False):
            path = list(error["loc"])
            # Discriminated union errors include the variant name between index and field.
            if len(path) >= 3 and path[0] in ("objects", "relations"):
                del path[2]
            pointer = "".join("/" + str(p).replace("~", "~0").replace("/", "~1") for p in path)
            report.issue("INVALID_FACTS", identity=pointer, fields=[pointer], reason=error["msg"])
        return report
    except ValueError as exc:
        report.issue("INVALID_FACTS", reason=str(exc))
        return report
    report.checked_rules("references")
    report.facts_digest = facts_digest(doc)
    if doc["inventory_id"] != context.inventory_id:
        report.issue("INVENTORY_MISMATCH")
    if doc["parent"] != context.parent_version:
        report.issue("BASELINE_HAS_PARENT" if context.parent_version is None else "REVISION_PARENT_MISMATCH")
    seen = set()
    for section in ("evidence", "objects", "relations", "computations"):
        for row in doc[section]:
            if row["id"] in seen:
                report.issue("DUPLICATE_ID", row["id"])
            seen.add(row["id"])
    evidence = {row["id"]: row for row in doc["evidence"]}
    objects = {row["id"]: row for row in doc["objects"]}
    for ref in set(_refs(doc)) - evidence.keys():
        report.issue("UNKNOWN_EVIDENCE", ref)
    if report.blocking:
        report.issues.sort(key=lambda i: (i["code"], i["targets"]))
        return report
    focus = None
    if scope is not None:
        focus = next((row["subject"] for row in doc["relations"] if row["id"] == scope), scope)
        if objects.get(focus, {}).get("kind") != "string":
            report.issue("UNKNOWN_SCOPE", scope)
            return report
    report.focus = focus
    _check_evidence(context, evidence, report)
    _check_modules(objects, evidence, report)
    report.checked_rules("evidence", "electrical")
    if focus is None:
        report.checked_rules("station_coverage", "gaps")
        _check_survey(doc, context.units(), evidence, objects, report)
        check_replay(doc, report, task_id, replay, list(context.filenames.values()),
                     context=context, engine_proofs=engine_proofs)
        check_computed_methods(doc, report)
    _check_relations(doc, objects, evidence, focus, report)
    _locate_issues(report, evidence, context.units())
    report.issues.sort(key=lambda i: (i["code"], i["targets"], i["issue_id"]))
    return report


def _locate_issues(report, evidence, units):
    for issue in report.issues:
        if "refs" in issue:
            issue["refs"] = sorted(set(issue["refs"]))
            issue["locations"] = [dict(unit_id=evidence[r]["unit_id"], bbox=evidence[r]["bbox"])
                                  for r in issue["refs"]]
        if issue["severity"] != "blocking" or not issue.get("locations"):
            continue
        crops: dict[str, list] = defaultdict(list)
        seen = set()
        for location in issue["locations"]:
            unit, bounds = location["unit_id"], location["bbox"]
            if unit not in units:
                continue
            page = units[unit]["bbox"]
            if not _contains(page, bounds) or bounds[0] == bounds[2] or bounds[1] == bounds[3]:
                bounds = page
            key = (unit, *bounds)
            if key not in seen:
                crops[unit].append(bounds)
                seen.add(key)
        issue.update(view_requests(units, crops))


def diagnose(raw, *, context, scope=None, previous=None, task_id=None, engine_proofs=None,
             previous_engine_proofs=None):
    """Compare two independently validated candidates, never a caller-supplied issue list."""
    current = validate(raw, context=context, scope=scope, task_id=task_id, engine_proofs=engine_proofs)
    result = asdict(current)
    result["summary"] = dict(blocking=len(current.blocking),
                             unresolved=sum(i["severity"] == "unresolved" for i in current.issues))
    if previous is None:
        return result
    before = validate(previous, context=context, scope=scope, task_id=task_id,
                      engine_proofs=previous_engine_proofs)
    if "electrical" not in before.checked or "electrical" not in current.checked or before.focus != current.focus:
        result["delta"] = dict(unavailable="Both candidates must reach electrical checks for the same string or station",
                               previous_blocking=before.blocking)
        return result

    def conflicts(report):
        return {i["issue_id"]: {k: i[k] for k in ("expected", "observed") if k in i} for i in report.issues}

    left, right = conflicts(before), conflicts(current)
    persisting = sorted(left.keys() & right.keys())
    changed = {key: dict(before=left[key], after=right[key]) for key in persisting if left[key] != right[key]}
    result["delta"] = dict(previous_digest=before.facts_digest, added=sorted(right.keys() - left.keys()),
                           absent=sorted(left.keys() - right.keys()), persisting=persisting, changed=changed)
    return result
