"""Review groups, evidence references and stale-check helpers for autonomous review."""

from __future__ import annotations
from typing import Any

from collections import defaultdict
from copy import deepcopy
import hashlib
import json
from pathlib import Path

from pv_topology.contracts.issues import ACCESS_REVIEW_TYPES
from pv_topology.workspace.io import read_json, write_json_atomic

from . import issues as issue_rules

REVIEW_SCHEMA_VERSION = 4
REVIEW_GROUPS_PATH = Path("result") / "review_groups.json"
REVIEW_VIEWS_DIR = "review_views"
REVIEW_GROUP_PREFIX = "RG-"

# Issue types whose occurrences in one access table are reviewed together.
TABLE_ISSUE_TYPES = frozenset({
    *ACCESS_REVIEW_TYPES,
    "cross_page_review", "original_access_conflict", "unexplained_access",
})

MEMBER_FIELDS = (
    "issue_id", "type", "status", "can_defer", "region_id", "string_id", "string_uid",
    "route_id", "row_id", "module_ids", "source_ref",
)


def canonical_json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def digest(value):
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


def issues_digest(issues_document):
    issues = issues_document.get("issues") if isinstance(issues_document, dict) else None
    if not isinstance(issues, list):
        issues = []
    normalized = sorted(
        (issue for issue in issues if isinstance(issue, dict) and isinstance(issue.get("issue_id"), str)),
        key=lambda issue: issue["issue_id"],
    )
    return digest(normalized)


def _add(tokens, kind, value):
    if isinstance(value, str) and value:
        tokens.add((kind, value))


def _string_values(issue):
    for field in ("string_uid", "string_id", "original_string_id"):
        # A repeated printed label is not an identity shared by the separate cable paths.
        if field == "original_string_id" and issue["type"] == "duplicate_label" and issue.get("string_id"):
            continue
        value = issue.get(field)
        if isinstance(value, str) and value:
            yield value
    for field in ("string_ids", "candidate_string_ids"):
        values = issue.get(field)
        if isinstance(values, list):
            yield from (value for value in values if isinstance(value, str) and value)


def issue_targets(issue):
    """Return explicit business/evidence links used to connect related issues."""
    tokens: set[Any] = set()
    if issue["type"] == "code_conflict" and issue.get("inverter_uid"):
        _add(tokens, "local_number", canonical_json([issue["inverter_uid"], issue["observed_string_id"]]))
    for value in _string_values(issue):
        _add(tokens, "string", value)
    region = issue.get("region_id")
    route = issue.get("route_id")
    if route:
        _add(tokens, "route", f"{region}/{route}" if region else route)
    row = issue.get("row_id")
    if row:
        _add(tokens, "row", f"{region}/{row}" if region else row)
    for field in ("module_id", "module_ids", "candidate_module_ids"):
        values = issue.get(field)
        if isinstance(values, str):
            values = [values]
        if isinstance(values, list):
            for value in values:
                _add(tokens, "module", value)
    for field in ("candidate_group_ids", "group_ids"):
        values = issue.get(field)
        if isinstance(values, str):
            values = [values]
        if isinstance(values, list):
            for value in values:
                _add(tokens, "group", value)
    refs: list[Any] = []
    if isinstance(issue.get("source_ref"), dict):
        refs.append(issue["source_ref"])
    if isinstance(issue.get("source_refs"), list):
        refs.extend(ref for ref in issue["source_refs"] if isinstance(ref, dict))
    for ref in refs:
        unit = ref.get("unit_id")
        bbox = ref.get("bbox")
        frame = ref.get("coordinate_frame")
        if unit and isinstance(bbox, list) and len(bbox) == 4:
            location = [unit, bbox, frame]
            if issue.get("table_handle"):
                location.extend([issue["table_handle"], ref["entity_handles"]])
            _add(tokens, "location", canonical_json(location))
    return tokens


def _cause_key(issue):
    return issue_rules.issue_group(issue)


def _issue_tokens(issue):
    return issue_targets(issue)


def _member(issue):
    return {field: deepcopy(issue[field]) for field in MEMBER_FIELDS if field in issue}


def _group_title(members, cause_keys):
    for issue in members:
        if issue["type"] == "code_conflict" and issue.get("inverter_uid"):
            return f"{issue['inverter_id']} 内重复使用串号 {issue['observed_string_id']}，核对各条路径。"
    for issue in members:
        text = issue.get("question") or issue.get("description")
        if isinstance(text, str) and text.strip():
            title = text.strip().split("\n", 1)[0]
            if issue.get("table_handle"):
                title = " ".join(filter(None, [issue["access_group"], issue.get("mppt"), title]))
            return title[:180]
    if len(cause_keys) == 1:
        return cause_keys[0]
    return f"关联异常（{len(cause_keys)} 类原因）"


def build_review_groups(issues_document):
    """Group open and unresolved issues by shared causes and explicit business links."""
    issues = issues_document.get("issues") if isinstance(issues_document, dict) else None
    if not isinstance(issues, list):
        raise ValueError("issues document must contain a list of issues")
    indexed = sorted(
        ((issue["issue_id"], issue) for issue in issues
         if isinstance(issue, dict) and isinstance(issue.get("issue_id"), str)),
        key=lambda item: item[0],
    )
    parent = {issue_id: issue_id for issue_id, _ in indexed}

    def find(key):
        while parent[key] != key:
            parent[key] = parent[parent[key]]
            key = parent[key]
        return key

    def union(left, right):
        left, right = find(left), find(right)
        if left != right:
            parent[max(left, right)] = min(left, right)

    owners: dict[Any, Any] = {}
    for issue_id, issue in indexed:
        for token in _issue_tokens(issue):
            previous = owners.setdefault(token, issue_id)
            union(previous, issue_id)
    components = defaultdict(list)
    for issue_id, issue in indexed:
        components[find(issue_id)].append(issue)
    # Preserve groups already linked to a route, a conflict or another evidence question.
    by_inverter = defaultdict(list)
    independent = []
    for members in components.values():
        first = members[0]
        if len(members) == 1 and first["type"] == "missing_mppt" and first.get("inverter_uid"):
            ref = first["source_ref"]
            key = (ref["source_id"], ref["unit_id"], ref["coordinate_frame"], first["inverter_uid"])
            by_inverter[key].append(first)
        else:
            independent.append(members)
    groups = []
    for members in [*independent, *by_inverter.values()]:
        members.sort(key=lambda issue: issue["issue_id"])
        cause_keys = sorted({_cause_key(issue) for issue in members})
        objects = set()
        for issue in members:
            for kind, value in issue_targets(issue):
                if kind in {"string", "route", "row", "module", "group", "location"}:
                    objects.add((kind, value))
        identity = {"issues": [issue["issue_id"] for issue in members], "causes": cause_keys}
        group_id = REVIEW_GROUP_PREFIX + digest(identity)[:12]
        groups.append({
            "review_group_id": group_id,
            "title": _group_title(members, cause_keys),
            "cause_keys": cause_keys,
            "issue_count": len(members),
            "open": sum(1 for issue in members if issue.get("status") != "unresolved"),
            "unresolved": sum(1 for issue in members if issue.get("status") == "unresolved"),
            "objects": [{"kind": kind, "id": value} for kind, value in sorted(objects)],
            "members": [_member(issue) for issue in members],
        })
        if cause_keys == ["missing_mppt"] and members[0].get("inverter_uid"):
            inv = members[0]["inverter_id"]
            groups[-1]["title"] = f"{inv} 的 {len(members)} 条组串缺少 MPPT 接入依据，逐串保留未决。"
        choices = next((i["inverter_choices"] for i in members if "inverter_choices" in i), None)
        if choices:
            a, b = choices["orders"][0]
            groups[-1].update(inverter_choices=choices,
                              title=f"{a} 与 {b} 分属两个阵列。核实任一串的设备归属即可区分，缺少直接依据时保留两套方案。")
    groups.sort(key=lambda group: (group["review_group_id"], group["title"]))
    open_count = sum(1 for issue in issues if isinstance(issue, dict) and issue.get("status") != "unresolved")
    unresolved_count = sum(1 for issue in issues if isinstance(issue, dict) and issue.get("status") == "unresolved")
    return {
        "schema_version": REVIEW_SCHEMA_VERSION,
        "issues_digest": issues_digest(issues_document),
        "issue_count": len(indexed),
        "open": open_count,
        "unresolved": unresolved_count,
        "group_count": len(groups),
        "groups": groups,
    }


def ensure_review_groups(directory, issues_document, *, task_id=None, write=True):
    directory = Path(directory)
    path = directory / REVIEW_GROUPS_PATH
    expected = issues_digest(issues_document)
    if path.is_file():
        try:
            saved = read_json(path)
        except (OSError, ValueError):
            saved = None
        if (isinstance(saved, dict) and saved.get("schema_version") == REVIEW_SCHEMA_VERSION
                and saved.get("issues_digest") == expected
                and (task_id is None or saved.get("task_id") in (None, task_id))):
            return saved
    document = build_review_groups(issues_document)
    if task_id is not None:
        document["task_id"] = task_id
    if write:
        path.parent.mkdir(parents=True, exist_ok=True)
        write_json_atomic(path, document)
    return document


def review_summary(document, *, ready_limit=20):
    groups = document.get("groups") if isinstance(document, dict) else None
    if not isinstance(groups, list):
        groups = []
    ready = [group["review_group_id"] for group in groups
             if isinstance(group, dict) and group.get("open") and group.get("review_group_id")]
    return {
        "open_issues": document.get("open", 0) if isinstance(document, dict) else 0,
        "groups": len(groups),
        "groups_ready": ready[:ready_limit],
        "groups_ready_count": len(ready),
    }


def _covered_by(source, refs):
    if not isinstance(source, dict):
        return True
    unit = source.get("unit_id")
    bbox = source.get("bbox")
    if not unit or not isinstance(bbox, list) or len(bbox) != 4:
        return False
    for ref in refs:
        if ref.get("unit_id") != unit:
            continue
        other = ref.get("bbox")
        if not isinstance(other, list) or len(other) != 4:
            continue
        if not (other[2] < bbox[0] or bbox[2] < other[0] or other[3] < bbox[1] or bbox[3] < other[1]):
            return True
    return False


def _issue_evidence_progress(ledger, issue, refs):
    from shapely import box, union_all

    from pv_topology.workflow.evidence import (
        requires_full_coverage, _issue_unit, _reference_unit, _same_original_area, _validate_evidence,
    )

    issue = issue if isinstance(issue, dict) else {}
    issue_reference = issue.get("source_ref") if isinstance(issue.get("source_ref"), dict) else {}
    issue_type = issue.get("type")
    locatable = any(issue_reference.get(field) for field in ("unit_id", "page", "layout", "region_id"))
    special = requires_full_coverage(issue)
    membership = issue_type == "module_membership_unresolved"
    if special or membership:
        sources = [source for source in (issue.get("source_refs") or [issue_reference]) if isinstance(source, dict)]
    elif locatable:
        sources = [issue_reference]
    else:
        sources = []
    covered = 0
    for source in sources:
        unit = _issue_unit(ledger, source)
        source_box = source.get("bbox")
        if not unit or not isinstance(source_box, list) or len(source_box) != 4:
            continue
        if special:
            areas = [box(*ref["bbox"]) for ref in refs
                     if isinstance(ref, dict) and isinstance(ref.get("bbox"), list)
                     and len(ref["bbox"]) == 4 and _reference_unit(ledger, ref) == unit]
            if areas and union_all(areas).buffer(1e-6).covers(box(*source_box)):
                covered += 1
        elif any(_reference_unit(ledger, ref) == unit and _same_original_area(ref, source) for ref in refs):
            covered += 1
    ready = False
    if refs:
        try:
            _validate_evidence(ledger, {"type": "unresolved", "checked_refs": refs}, issue)
            ready = True
        except (TypeError, KeyError, ValueError):
            ready = False
    required = len(sources)
    missing = max(0, required - covered)
    if not ready and missing == 0:
        missing = 1
    return {"ready": ready, "required": required, "covered": covered, "missing": missing}


def _review_refs_for_stats(directory, ledger, task_id, group_id, issues_digest):
    if directory is None or ledger is None:
        return []
    root = Path(directory) / REVIEW_VIEWS_DIR
    refs: list[Any] = []
    if not root.is_dir():
        return refs
    for path in sorted(root.glob("*.json")):
        try:
            record = read_json(path)
        except (OSError, ValueError):
            continue
        if not isinstance(record, dict) or record.get("mode") != "original":
            continue
        if record.get("issues_digest") != issues_digest:
            continue
        if task_id is not None and record.get("task_id") not in (None, task_id):
            continue
        if group_id not in (record.get("review_group_ids") or []):
            continue
        try:
            refs.extend(_valid_record_tiles(record, ledger))
        except ValueError:
            continue
    return refs


def review_groups_page(document, page=1, page_size=20, *, directory=None, ledger=None, task_id=None, issues=None):
    if isinstance(page, bool) or not isinstance(page, int) or page < 1:
        raise ValueError("page must be a positive integer")
    if isinstance(page_size, bool) or not isinstance(page_size, int) or not 1 <= page_size <= 200:
        raise ValueError("page_size must be between 1 and 200")
    groups = document.get("groups") if isinstance(document, dict) else None
    if not isinstance(groups, list):
        groups = []
    pages = max(1, (len(groups) + page_size - 1) // page_size)
    if page > pages:
        raise ValueError(f"page must be between 1 and {pages}")
    selected = groups[(page - 1) * page_size:page * page_size]
    digest = document.get("issues_digest") if isinstance(document, dict) else None
    issue_index = {}
    if isinstance(issues, dict):
        issues = issues.get("issues")
    for issue in issues or []:
        if isinstance(issue, dict) and isinstance(issue.get("issue_id"), str):
            issue_index[issue["issue_id"]] = issue
    output = []
    for group in selected:
        if not isinstance(group, dict):
            continue
        members = [member for member in group.get("members") or [] if isinstance(member, dict)]
        refs: list[dict[str, Any]] = []
        for member in members:
            reference = member.get("source_ref")
            if isinstance(reference, dict):
                refs.append(reference)
        unit_ids: set[str] = set()
        page_numbers: set[int] = set()
        for reference in refs:
            unit_id = reference.get("unit_id")
            if isinstance(unit_id, str):
                unit_ids.add(unit_id)
            page_number = reference.get("page")
            if isinstance(page_number, int) and not isinstance(page_number, bool):
                page_numbers.add(page_number)
        units = sorted(unit_ids)
        pages_ref = sorted(page_numbers)
        blocking = any(member.get("can_defer") is False for member in members)
        can_defer = all(member.get("can_defer") is not False for member in members)
        viewed_refs = _review_refs_for_stats(directory, ledger, task_id, group.get("review_group_id"), digest)
        open_members = [issue_index.get(member.get("issue_id")) or member for member in members
                        if member.get("status") != "unresolved"]
        progress = [_issue_evidence_progress(ledger, issue, viewed_refs) for issue in open_members] if ledger else []
        fully = sum(1 for item in progress if item["ready"])
        partial = sum(1 for item in progress if not item["ready"] and item["covered"] > 0)
        required = sum(item["required"] for item in progress)
        covered = sum(item["covered"] for item in progress)
        missing = sum(item["missing"] for item in progress)
        missing_ids = [member.get("issue_id") for member, item in zip(open_members, progress) if not item["ready"]]
        evidence_complete = bool(open_members) and all(item["ready"] for item in progress)
        if not open_members:
            required_action = "none"
        elif blocking:
            required_action = "correction"
        elif not evidence_complete:
            required_action = "view_evidence"
        else:
            required_action = "defer"
        entry = {
            "review_group_id": group.get("review_group_id"), "title": group.get("title"),
            "cause_keys": group.get("cause_keys"), "issue_count": group.get("issue_count"),
            "open": group.get("open"), "unresolved": group.get("unresolved"),
            "objects": group.get("objects"), "units": units, "pages": pages_ref,
            "blocking": blocking, "can_defer": can_defer, "evidence_complete": evidence_complete,
            "fully_reviewed": fully, "partially_reviewed": partial,
            "required_evidence": required, "covered_evidence": covered, "missing_evidence": missing,
            "ready_for_decision": evidence_complete and can_defer,
            "required_action": required_action,
            "viewed_issue_count": fully, "missing_issue_ids": missing_ids,
            "members": members,
        }
        output.append(entry)
    return {
        "schema_version": document.get("schema_version") if isinstance(document, dict) else None,
        "issues_digest": digest, "issue_count": document.get("issue_count", 0) if isinstance(document, dict) else 0,
        "group_count": len(groups), "page": page, "pages": pages, "page_size": page_size,
        "groups": output,
    }


def review_group_index(document):
    groups = document.get("groups") if isinstance(document, dict) else None
    if not isinstance(groups, list):
        return {}
    return {group["review_group_id"]: group for group in groups
            if isinstance(group, dict) and isinstance(group.get("review_group_id"), str)}


def review_view_path(directory, review_ref):
    if not isinstance(review_ref, str) or not review_ref.startswith("rv_") or "/" in review_ref or "\\" in review_ref:
        raise ValueError("review_ref must be a review evidence reference")
    return Path(directory) / REVIEW_VIEWS_DIR / f"{review_ref}.json"


def save_review_view(directory, record):
    path = review_view_path(directory, record["review_ref"])
    path.parent.mkdir(parents=True, exist_ok=True)
    write_json_atomic(path, record)
    return record


def load_review_view(directory, review_ref):
    path = review_view_path(directory, review_ref)
    if not path.is_file():
        raise ValueError("review_ref does not identify a recorded review evidence view")
    return read_json(path)


def _valid_record_tiles(record, ledger):
    if record.get("mode") != "original":
        raise ValueError("review_ref must come from original review evidence; comparison views cannot close issues")
    tiles = record.get("tiles")
    if not isinstance(tiles, list) or not tiles:
        raise ValueError("review_ref has no original evidence tiles")
    from pv_topology.workflow.evidence import _nonoverlay_view_matches

    refs: list[Any] = []
    for tile in tiles:
        if not isinstance(tile, dict):
            raise ValueError("review_ref tile is invalid")
        scale = tile.get("scale")
        if (tile.get("overview") is True or tile.get("clarity") == "overview"
                or (isinstance(scale, (int, float)) and not isinstance(scale, bool) and scale < 1)):
            raise ValueError("review_ref evidence is a low-resolution overview and cannot close issues")
        reference = tile.get("source_ref")
        if not isinstance(reference, dict) or not _nonoverlay_view_matches(ledger, reference):
            raise ValueError("review_ref evidence was not actually viewed as a non-overlay original")
        refs.append(deepcopy(reference))
    return refs


def _review_refs_for_group(directory, ledger, task_id, group_id, issues_digest, review_ref):
    refs: list[Any] = []
    if review_ref is None:
        root = Path(directory) / REVIEW_VIEWS_DIR
        if root.is_dir():
            for path in sorted(root.glob("*.json")):
                try:
                    record = read_json(path)
                except (OSError, ValueError):
                    continue
                if not isinstance(record, dict):
                    continue
                if task_id is not None and record.get("task_id") not in (None, task_id):
                    continue
                if record.get("mode") != "original" or record.get("issues_digest") != issues_digest:
                    continue
                if group_id not in (record.get("review_group_ids") or []):
                    continue
                try:
                    refs.extend(_valid_record_tiles(record, ledger))
                except ValueError:
                    continue
        if not refs:
            raise ValueError(
                "No usable original review evidence for this review group; call review_evidence(mode='original') "
                "and view every required page before closing the group.")
    else:
        values = [review_ref] if isinstance(review_ref, str) else review_ref
        if not isinstance(values, list) or not values or not all(isinstance(value, str) and value for value in values):
            raise ValueError("review_ref must be a review evidence reference or a non-empty list of them")
        for value in values:
            record = load_review_view(directory, value)
            if task_id is not None and record.get("task_id") not in (None, task_id):
                raise ValueError("review_ref belongs to another task")
            if record.get("issues_digest") != issues_digest:
                raise ValueError("review_ref is stale; view the current review evidence again")
            if group_id not in (record.get("review_group_ids") or []):
                raise ValueError("review_ref does not contain the requested review group")
            refs.extend(_valid_record_tiles(record, ledger))
    unique: dict[Any, Any] = {}
    for ref in refs:
        unique.setdefault(canonical_json(ref), ref)
    return list(unique.values())


def expand_review_group_corrections(directory, ledger, corrections, issues_document, *, task_id=None):
    """Expand unresolved_group entries, including review groups backed by review_ref evidence."""
    corrections = corrections or []
    if not isinstance(corrections, list):
        raise ValueError("corrections must be a list")
    if not any(isinstance(item, dict) and item.get("type") == "unresolved_group" for item in corrections):
        return corrections
    if any(isinstance(item, dict) and item.get("type") in issue_rules.ISSUES_IDENTITY_TYPES for item in corrections):
        raise ValueError("Defer issue groups in their own extract; a combined batch that changes relations "
                         "or routes rewrites issue_id, so a group decision would carry a stale id.")
    groups_doc = ensure_review_groups(directory, issues_document, task_id=task_id)
    if task_id is not None and groups_doc.get("task_id") not in (None, task_id):
        raise ValueError("review groups belong to another task")
    group_index = review_group_index(groups_doc)
    issue_index = {issue["issue_id"]: issue for issue in issues_document.get("issues", [])
                   if isinstance(issue, dict) and isinstance(issue.get("issue_id"), str)}
    expanded = []
    for item in corrections:
        if not isinstance(item, dict) or item.get("type") != "unresolved_group":
            expanded.append(item)
            continue
        group_id = item.get("group")
        review_ref = item.get("review_ref")
        if group_id in group_index:
            if "checked_refs" in item:
                raise ValueError("Review groups use review_ref from review_evidence. "
                                 "Use checked_refs with an issue_id or an issue group from read_artifact(role='issues').")
            refs = _review_refs_for_group(
                directory, ledger, task_id, group_id, groups_doc["issues_digest"], review_ref)
            group = group_index[group_id]
            members = [issue_index[member["issue_id"]] for member in group.get("members", [])
                       if member.get("issue_id") in issue_index]
            selected = [issue for issue in members if issue.get("status") != "unresolved"]
            if not selected:
                raise ValueError(f"Every issue in review group {group_id!r} is already unresolved.")
            candidates = {key: value for key, value in item.items()
                          if isinstance(key, str) and key.startswith("candidate_")}
            for issue in selected:
                expanded.append({"type": "unresolved", "issue_id": issue["issue_id"],
                                 "reason": item.get("reason") or "", "checked_refs": deepcopy(refs),
                                 **candidates})
            continue
        if review_ref is not None:
            raise ValueError("review_ref is only supported with a review group id; legacy groups use checked_refs")
        expanded.extend(issue_rules.expand_group_decisions(
            [item], lambda: issues_document.get("issues", [])))
    return expanded


__all__ = [
    "REVIEW_SCHEMA_VERSION", "REVIEW_GROUPS_PATH", "REVIEW_VIEWS_DIR", "REVIEW_GROUP_PREFIX",
    "TABLE_ISSUE_TYPES", "canonical_json", "digest", "issues_digest", "issue_targets",
    "build_review_groups", "ensure_review_groups", "review_summary", "review_groups_page",
    "review_group_index", "review_view_path", "save_review_view", "load_review_view",
    "expand_review_group_corrections",
]
