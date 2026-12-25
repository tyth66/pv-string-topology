"""Read-only validation of drawing facts against the independent source inventory."""
from __future__ import annotations

from collections import defaultdict
from dataclasses import asdict, dataclass, field
from copy import deepcopy
import time

from pydantic import ValidationError
from shapely.geometry import Polygon

from pv_topology.contracts.artifacts import fingerprint
from pv_topology.contracts.fact_snapshot import FACT_RULES as RULES
from pv_topology.contracts.facts import facts_digest, parse_facts
from pv_topology.engineering import facts as engineering_facts
from .fact_inventory import DrawingInventory
from .fact_replay import ReplayRecord, check_computed_methods, check_replay
from .fact_sources import view_requests
from .fact_verification import observe_sources, verify_relations
from .source_cache import SourceCache, stats_delta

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
    requirements: dict = field(default_factory=dict)
    verification: dict = field(default_factory=dict)
    checked: list[str] = field(default_factory=list)
    not_checked: list[str] = field(default_factory=lambda: [
        "contract", "references", "evidence", "electrical", "station_coverage", "gaps",
        "original_relations", "source_review", "replay", "publication",
    ])
    diagnostics: dict = field(default_factory=dict)
    comparison: dict | None = None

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


def _check_evidence(context, evidence, report, shapes, *, task_id=None, cache=None, cad=None):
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

    if cad is None and any("layout" in units[uid] for uid in by_unit):
        from .cad_observation import observe_cad_units

        cad = observe_cad_units(context, {uid: units[uid] for uid in by_unit},
                                task_id=task_id, cache=cache, rules=RULES)
    for unit, rows in by_unit.items():
        layout = "layout" in units[unit]
        extent_for = cad[unit].extent if layout else shapes[unit].get
        for row in rows:
            if row.get("seqnos" if layout else "entity_handles"):
                report.issue("INVALID_PRIMITIVE", row["id"], unit, refs=[row["id"]])
            for key in row.get("entity_handles" if layout else "seqnos") or []:
                extent = extent_for(key)
                if extent is None or not _contains(row["bbox"], extent):
                    report.issue("INVALID_PRIMITIVE", row["id"], unit, identity=key,
                                 refs=[row["id"]], observed=key)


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
    claims = [c for c in doc["claims"] if not c.get("inverter_id")]
    scoped = [c for c in doc["claims"] if c.get("inverter_id")]
    ids = {c["inverter_id"] for c in scoped}
    inverters = {k for k, o in objects.items() if o["kind"] == "inverter"}
    if scoped and (len(ids) != len(scoped) or ids != inverters or doc["schema"] != "drawing-facts/2"):
        report.issue("INVALID_ACCESS_SCOPE", expected=sorted(inverters), observed=sorted(ids))
    access = {k for k, row in survey.items() if "access" in row["roles"] and row["decision"] != "ignore"}
    if len(claims) != 1:
        report.issue("ACCESS_SURVEY_REQUIRED")
    elif (claims[0]["value"] != "absent") != bool(access) or (
        not access and any(row.get("connection_order") for row in doc["relations"])
    ):
        report.issue("ACCESS_SURVEY_CONFLICT")
    elif access:
        rows = [(r["id"], r["connection_order"]) for r in doc["relations"] if r.get("connection_order")]
        rows.extend((c["inverter_id"], c) for c in scoped if c["value"] != "absent")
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
    evidence = {item["id"]: item for item in doc["evidence"]}
    series = {row["id"]: row["membership"]["value"] for row in doc["relations"] if row["kind"] == "series"}
    for gap in doc["gaps"]:
        key = gap["target"], gap["field"]
        candidates = gap["candidates"]
        if key in seen or key not in unresolved:
            report.issue("INVALID_GAP", *key, refs=gap["refs"])
        elif (len(set(candidates)) != len(candidates)
              or any(objects.get(c, {}).get("kind") != unresolved[key][0] for c in candidates)
              or gap["field"] == "order" and series.get(gap["target"])
              and not set(candidates) <= set(series[gap["target"]])):
            report.issue("INVALID_GAP_CANDIDATE", *key, refs=gap["refs"])
        elif not any(evidence[r]["unit_id"] == evidence[s]["unit_id"]
                     for r in gap["refs"] for s in unresolved[key][2]):
            report.issue("GAP_SOURCE_MISMATCH", *key, refs=gap["refs"] + unresolved[key][2])
        else:
            report.issue("UNRESOLVED", *key, severity="unresolved", refs=gap["refs"], reason=gap["reason"])
        seen.add(key)
    for key in unresolved.keys() - seen:
        _, path, refs = unresolved[key]
        report.issue("MISSING_GAP", *key, fields=[path], refs=refs)


def _index_relations(relations, objects, report):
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
        if len(entries) <= 1:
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
    rows, owners = _index_relations(doc["relations"], objects, report)
    paths = {r["id"]: f"/{section}/{i}" for section in ("objects", "relations") for i, r in enumerate(doc[section])}
    for (kind, subject), row in rows.items():
        if focus is not None and focus != subject and kind not in PARENTS:
            continue
        path = paths[row["id"]]
        if kind == "series":
            _check_series(row, objects, evidence, report, paths)
            continue
        if kind == "string_connections":
            for parent, (child, ancestor) in PARENTS.items():
                child_id = row[child]["value"]
                parent_row = rows.get((parent, child_id))
                if child_id and not parent_row and "fragment" not in report.diagnostics:
                    report.issue("MISSING_PARENT", subject, child_id, identity=child, fields=[path + "/" + child],
                                 refs=row[child]["refs"])
                if parent_row:
                    value = parent_row["target"]["value"]
                    if value and value != row[ancestor]["value"]:
                        report.issue("PARENT_MISMATCH", subject, child_id, value, identity=ancestor,
                                     fields=[path + "/" + ancestor, paths[parent_row["id"]] + "/target"],
                                     refs=row[ancestor]["refs"] + parent_row["target"]["refs"],
                                     expected=value, observed=row[ancestor]["value"])
        for name, target_kind in engineering_facts.RELATION_TARGETS[kind].items():
            if name == "connection_order":
                continue
            value = row[name]["value"]
            if value is None:
                continue
            if objects.get(value, {}).get("kind") != target_kind:
                report.issue("INVALID_TARGET", row["id"], name, value, fields=[path + "/" + name],
                             refs=row[name]["refs"], expected=target_kind, observed=objects.get(value, {}).get("kind"))
            elif kind == "string_connections" and objects[value].get("usage_status") == "unused":
                report.issue("UNUSED_DEVICE_CONNECTED", subject, value, fields=[path + "/" + name],
                             refs=row[name]["refs"] + objects[value]["refs"])

    if "fragment" in report.diagnostics:
        return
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
    assigned = {oid for name, oid in owners if name == "membership"}
    required = engineering_facts._gap_targets(objects, rows.values(), paths, assigned)
    _check_gaps(doc, required, objects, report)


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


def _local_fallback_reason(doc, objects, focus):
    obj = objects[focus]
    label = (obj.get("inferred_code") or obj.get("original_code") or "").strip().upper()
    if not label or obj.get("label_status") == "inferred":
        return "string_label_unresolved"
    if sum(
        (item.get("inferred_code") or item.get("original_code") or "").strip().upper() == label
        for item in objects.values() if item["kind"] == "string"
    ) > 1:
        return "shared_string_label"
    seen = set()
    for row in doc["relations"]:
        key = row["kind"], row["subject"]
        if key in seen:
            return "duplicate_relation"
        seen.add(key)
    if any(row.get("duplicate_of") for row in doc["survey"]):
        return "duplicate_source_declared"
    return None


_SUPPORT_FIELDS = ("membership", "order", "inverter", "mppt", "terminal", "connection_order", "target")


def _support_value(row, field, objects):
    raw = row.get(field)
    if not isinstance(raw, dict) or raw.get("status") != "confirmed" or raw.get("value") is None:
        return None
    result = deepcopy(raw["value"])
    if field in {"membership", "order"}:
        if not isinstance(result, list):
            return None
        result = [objects.get(item, item) for item in result]
        if field == "membership":
            result.sort()
    elif isinstance(result, str):
        result = objects.get(result, result)
    return result


def _token_order(token):
    return token["relation"], token["subject"], token["field"], engineering_facts._dump(token["value"])


def _supported_tokens(report, doc, objects):
    relations = {row["id"]: row for row in doc["relations"]}
    objects_by_id = {row["id"]: row for row in doc["objects"]}
    labels = defaultdict(set)
    subject_labels: dict[str, set[str]] = {}
    for row in doc["objects"]:
        if row["kind"] != "string":
            continue
        for key in ("original_code", "inferred_code"):
            label = str(row.get(key) or "").strip().upper()
            if label:
                labels[label].add(row["id"])
                subject_labels.setdefault(row["id"], set()).add(label)
    blocked_fields = set()
    blocked_relations = set()
    blocked_subjects = set()
    blocked_labels = set()
    unlocalized = set()
    for issue in report.issues:
        if issue.get("severity") != "blocking":
            continue
        relation_fields = []
        for pointer in issue.get("fields") or ():
            parsed = engineering_facts._path(pointer) if isinstance(pointer, str) else None
            if parsed is None or parsed[0] != "relations":
                continue
            identifier, name = parsed[1], parsed[2]
            if identifier.isdigit() and int(identifier) < len(doc["relations"]):
                identifier = doc["relations"][int(identifier)]["id"]
            relation_fields.append((identifier, name.split(".", 1)[0]))
        if relation_fields:
            blocked_fields.update(relation_fields)
            continue
        matched = False
        for raw_target in issue.get("targets") or ():
            target = str(raw_target)
            if target in relations:
                blocked_relations.add(target)
                matched = True
            if target in objects_by_id:
                blocked_subjects.add(target)
                matched = True
            label = target.strip().upper()
            if label in labels:
                blocked_labels.add(label)
                matched = True
        if not matched:
            unlocalized.add(str(issue.get("code") or issue.get("reason") or "UNKNOWN"))
    for identifier, row in relations.items():
        if (identifier, "membership") in blocked_fields and row["kind"] == "series":
            blocked_fields.add((identifier, "order"))

    tokens = {}
    for identifier, row in relations.items():
        raw_subject = row["subject"]
        subject = objects.get(raw_subject, raw_subject)
        if identifier in blocked_relations or raw_subject in blocked_subjects or subject in blocked_subjects:
            continue
        label_blocked = bool(subject_labels.get(raw_subject, set()) & blocked_labels)
        states = report.verification.get(identifier) or {}
        for name in _SUPPORT_FIELDS:
            if label_blocked and name in {"membership", "order"}:
                continue
            if (identifier, name) in blocked_fields or states.get(name) != "supported":
                continue
            value = _support_value(row, name, objects)
            if value is None:
                continue
            token = {"relation": identifier, "subject": subject, "field": name, "value": value}
            tokens[_token_order(token)] = token
    return tokens, unlocalized


def _support_comparison(before_report, current_report, before_doc, current_doc, objects):
    before, before_global = _supported_tokens(before_report, before_doc, {})
    after, after_global = _supported_tokens(current_report, current_doc, objects)
    added = [after[key] for key in sorted(after.keys() - before.keys())]
    if after_global - before_global:
        added = []
    lost = [before[key] for key in sorted(before.keys() - after.keys())]
    current_rows = {row["id"]: row for row in current_doc["relations"]}
    deleted, unresolved = [], []
    for token in lost:
        row = current_rows.get(token["relation"])
        if row is None:
            deleted.append(token)
            continue
        raw = row.get(token["field"])
        if isinstance(raw, dict) and raw.get("status") == "unresolved":
            unresolved.append(token)
    return {
        "before": len(before),
        "after": len(after),
        "added": added,
        "lost": lost,
        "deleted": deleted,
        "unresolved": unresolved,
    }


_COMPETITION_CODES = {
    "ACCESS_VALUE_CONFLICT", "DUPLICATE_CONNECTION_ORDER", "MODULE_MULTIPLE_MEMBERSHIP",
    "SERIES_OWNER_CONFLICT", "SERIES_OWNER_UNRESOLVED", "TERMINAL_OCCUPIED",
}


def _validation_competition(report):
    found = {}
    for issue in report.issues:
        code = str(issue.get("code") or issue.get("reason") or "UNKNOWN")
        if code not in _COMPETITION_CODES and "CONFLICT" not in code and "competitors" not in issue:
            continue
        identifier = str(issue.get("issue_id"))
        found[identifier] = {
            key: deepcopy(issue[key])
            for key in ("issue_id", "code", "targets", "fields", "expected", "observed", "competitors")
            if key in issue
        }
    return found


def _competition_comparison(before_report, current_report):
    before = _validation_competition(before_report)
    after = _validation_competition(current_report)
    changed = []
    for identifier in sorted(before.keys() & after.keys()):
        if not engineering_facts._same(before[identifier], after[identifier]):
            changed.append({"issue_id": identifier, "before": before[identifier], "after": after[identifier]})
    return {
        "added": [after[key] for key in sorted(after.keys() - before.keys())],
        "removed": [before[key] for key in sorted(before.keys() - after.keys())],
        "changed": changed,
    }


def _fallback_reason(changes, before_report, current_report):
    if changes["scope"]["mode"] == "station":
        return changes["scope"]["reason"]
    fallback = (
        current_report.diagnostics.get("fallback_reason")
        or before_report.diagnostics.get("fallback_reason")
    )
    if before_report.scope is not None and fallback:
        return fallback
    if before_report.focus != current_report.focus:
        return (
            fallback
            or ("subject_rebinding" if changes["subject_rebinding"] else "scope_mismatch")
        )
    if not {"electrical"} <= set(before_report.checked) & set(current_report.checked):
        return "electrical_checks_unavailable"
    return None


def _comparison_result(
    before_report,
    current_report,
    before_doc,
    current_doc,
    changes,
    station_fallback,
):
    objects = engineering_facts._align_objects(before_doc, current_doc)["mapping"]
    support = _support_comparison(before_report, current_report, before_doc, current_doc, objects)
    competition = _competition_comparison(before_report, current_report)
    return {
        "delta": {"support": support, "competition": {"validation": competition}},
        "changes": changes,
        "affected": changes["affected"],
        "affected_paths": changes["paths"]["changed"],
        "affected_tasks": changes["affected_tasks"],
        "required_steps": changes["required_steps"],
        "scope_impact": changes["scope"],
        "station_fallback": station_fallback,
    }


def _compare_revisions(previous, raw, before, current, previous_doc, doc, *, context, task_id,
                       engine_proofs, previous_engine_proofs, cache, fragment, replay=None):
    changes = engineering_facts.diff(previous_doc, doc)
    reason = _fallback_reason(changes, before, current)
    if reason and current.scope is not None:
        if before.focus is not None or "UNKNOWN_SCOPE" in before.blocking:
            before = validate(previous, context=context, task_id=task_id, engine_proofs=previous_engine_proofs,
                              cache=cache, fragment=fragment)
        if current.focus is not None or "UNKNOWN_SCOPE" in current.blocking:
            current = validate(raw, context=context, task_id=task_id, replay=replay, engine_proofs=engine_proofs,
                               cache=cache, fragment=fragment)
    fallback = {"mode": "station", "reason": reason} if reason else None
    return _comparison_result(before, current, previous_doc, doc, changes, fallback), before, current


def validate(raw: str | bytes, *, context: DrawingInventory, scope: str | None = None,
             task_id: str | None = None, replay: ReplayRecord | None = None,
             engine_proofs: dict | None = None, cache: SourceCache | None = None,
             timings: dict | None = None, fragment: bool = False,
             previous: str | bytes | None = None, previous_engine_proofs: dict | None = None) -> ValidationReport:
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
        if previous is not None:
            report.comparison = {"unavailable": "Current candidate is invalid"}
        return report
    except ValueError as exc:
        report.issue("INVALID_FACTS", reason=str(exc))
        if previous is not None:
            report.comparison = {"unavailable": "Current candidate is invalid"}
        return report
    def finish():
        if previous is None:
            return report
        try:
            previous_doc = parse_facts(previous)
        except (ValidationError, ValueError) as error:
            report.comparison = {"unavailable": f"Previous candidate is invalid: {error}"}
            return report
        before = validate(previous, context=context, scope=scope, task_id=task_id,
                          engine_proofs=previous_engine_proofs, cache=cache, fragment=fragment)
        report.comparison, _, _ = _compare_revisions(
            previous, raw, before, report, previous_doc, doc, context=context, task_id=task_id,
            engine_proofs=engine_proofs, previous_engine_proofs=previous_engine_proofs,
            cache=cache, fragment=fragment, replay=replay,
        )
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
        return finish()
    focus = None
    if scope is not None:
        focus = next((row["subject"] for row in doc["relations"] if row["id"] == scope), scope)
        if objects.get(focus, {}).get("kind") != "string":
            report.issue("UNKNOWN_SCOPE", scope)
            return finish()
        fallback = _local_fallback_reason(doc, objects, focus)
        if fallback:
            report.diagnostics.update(mode="full", fallback_reason=fallback)
            focus = None
        else:
            report.diagnostics["mode"] = "local"
    else:
        report.diagnostics["mode"] = "full"
    report.focus = focus
    started = time.perf_counter()
    sources = observe_sources(context, evidence, task_id=task_id, cache=cache, rules=RULES)
    if timings is not None:
        timings["observation_ms"] = round((time.perf_counter() - started) * 1000, 3)
    excluded = {unit: observation.degenerate_projections for unit, observation in sources.cad.items()
                if observation.degenerate_projections}
    if excluded:
        report.diagnostics["degenerate_cad_projections"] = excluded
    _check_evidence(context, evidence, report, sources.shapes, task_id=task_id, cache=cache, cad=sources.cad)
    _check_modules(objects, evidence, report)
    report.checked_rules("evidence", "electrical")
    if fragment:
        present = {(r["kind"], r["subject"]) for r in doc["relations"]}
        missing = defaultdict(list)
        for key, obj in objects.items():
            if focus and key != focus and obj["kind"] == "string":
                continue
            for kind, expected in SUBJECTS.items():
                if obj["kind"] == expected and (kind, key) not in present:
                    missing[kind].append(key)
        report.diagnostics["fragment"] = dict(
            eligible_for_delivery=False,
            pending_units=sorted(context.units().keys() - {s["unit_id"] for s in doc["survey"]}),
            missing_relations={k: sorted(v) for k, v in missing.items()},
        )
    elif focus is None:
        report.checked_rules("station_coverage", "gaps")
        _check_survey(doc, context.units(), evidence, objects, report)
        check_replay(doc, report, task_id, replay, list(context.filenames.values()),
                     context=context, engine_proofs=engine_proofs)
        check_computed_methods(doc, report)
    _check_relations(doc, objects, evidence, focus, report)
    if "INVALID_SUBJECT" not in report.blocking and "INVALID_MEMBER" not in report.blocking:
        if replay is not None and "replay" in report.checked and not report.blocking:
            from .fact_hints import apply_program_hints

            apply_program_hints(sources, context=context, doc=doc, objects=objects, evidence=evidence,
                                replay=replay, report=report)
        started = time.perf_counter()
        verify_relations(sources, doc, objects, evidence, report, replay)
        if timings is not None:
            timings["verification_ms"] = round((time.perf_counter() - started) * 1000, 3)
        report.checked_rules("original_relations")
    _locate_issues(report, evidence, context.units())
    report.issues.sort(key=lambda i: (i["code"], i["targets"], i["issue_id"]))
    return finish()


def _locate_issues(report, evidence, units):
    for issue in report.issues:
        if "refs" in issue:
            issue["refs"] = sorted(set(issue["refs"]))
            issue["locations"] = issue.get("locations", []) + [dict(unit_id=evidence[r]["unit_id"], bbox=evidence[r]["bbox"])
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
             previous_engine_proofs=None, cache=None, use_cache=True, fragment=False):
    """Compare two independently validated candidates, never a caller-supplied issue list."""
    active = cache if use_cache else None
    if use_cache and active is None:
        active = getattr(context, "source_cache", None) or SourceCache()
    started = time.perf_counter()
    cache_before = active.stats() if active is not None else None
    current_started = time.perf_counter()
    timings: dict = {}
    current = validate(raw, context=context, scope=scope, task_id=task_id, engine_proofs=engine_proofs,
                       cache=active, timings=timings, fragment=fragment)
    current_ms = (time.perf_counter() - current_started) * 1000
    result = asdict(current)
    result.pop("comparison", None)
    if fragment:
        result["fragment"] = result["diagnostics"].get("fragment", {"eligible_for_delivery": False})
    result["summary"] = dict(blocking=len(current.blocking),
                             unresolved=sum(i["severity"] == "unresolved" for i in current.issues))

    def add_diagnostics(previous_ms=None, before=None):
        diagnostics = dict(current.diagnostics, **timings)
        cache_after = active.stats() if active is not None else None
        diagnostics.update(
            elapsed_ms=round((time.perf_counter() - started) * 1000, 3),
            current_ms=round(current_ms, 3),
            previous_ms=None if previous_ms is None else round(previous_ms, 3),
            cache_enabled=active is not None,
            cache=stats_delta(cache_before, cache_after) if cache_before is not None and cache_after is not None else None,
        )
        if before is not None:
            diagnostics["previous_validation"] = dict(before.diagnostics)
        result["diagnostics"] = diagnostics

    if previous is None:
        add_diagnostics()
        return result
    previous_started = time.perf_counter()
    before = validate(previous, context=context, scope=scope, task_id=task_id,
                      engine_proofs=previous_engine_proofs, cache=active, fragment=fragment)
    previous_ms = (time.perf_counter() - previous_started) * 1000
    try:
        previous_doc, current_doc = parse_facts(previous), parse_facts(raw)
    except (ValidationError, ValueError):
        result["delta"] = dict(
            unavailable="Both candidates must be valid facts before support can be compared",
            previous_blocking=before.blocking,
        )
        result["station_fallback"] = None
        add_diagnostics(previous_ms, before)
        return result
    compatible = (
        {"electrical"} <= set(before.checked)
        and {"electrical"} <= set(current.checked)
        and before.focus == current.focus
    )
    comparison, before_compare, current_compare = _compare_revisions(
        previous, raw, before, current, previous_doc, current_doc, context=context, task_id=task_id,
        engine_proofs=engine_proofs, previous_engine_proofs=previous_engine_proofs, cache=active, fragment=fragment,
    )
    result.update({key: value for key, value in comparison.items() if key != "delta"})

    def conflicts(report):
        return {
            issue["issue_id"]: {
                key: issue[key]
                for key in ("expected", "observed", "competitors")
                if key in issue
            }
            for issue in report.issues
        }

    if not compatible:
        result["delta"] = {
            "unavailable": "Both candidates must reach electrical checks for the same string or station",
            "previous_blocking": before.blocking,
            "support": comparison["delta"]["support"],
            "competition": comparison["delta"]["competition"],
        }
        add_diagnostics(previous_ms, before)
        return result

    left, right = conflicts(before_compare), conflicts(current_compare)
    persisting = sorted(left.keys() & right.keys())
    changed = {key: dict(before=left[key], after=right[key]) for key in persisting if left[key] != right[key]}
    conflict_ids = {
        str(issue.get("issue_id"))
        for report in (before_compare, current_compare)
        for issue in report.issues
        if "CONFLICT" in str(issue.get("code") or "")
        or str(issue.get("code") or "").endswith("_UNRESOLVED")
        or "competitors" in issue
    }
    added_ids, absent_ids = sorted(right.keys() - left.keys()), sorted(left.keys() - right.keys())
    result["delta"] = dict(
        previous_digest=before.facts_digest,
        added=added_ids,
        absent=absent_ids,
        persisting=persisting,
        changed=changed,
        conflicts_added=sorted(set(added_ids) & conflict_ids),
        conflicts_removed=sorted(set(absent_ids) & conflict_ids),
        support=comparison["delta"]["support"],
        competition=comparison["delta"]["competition"],
    )
    add_diagnostics(previous_ms, before)
    return result
