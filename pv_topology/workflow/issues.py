"""Shared issue grouping, compact issue summaries, and issue queries."""

from __future__ import annotations
from typing import Any

import json


ISSUES_GROUP_FIELDS = ("reason", "basis", "source_section")
ISSUES_GROUP_RESERVE = 512
ISSUES_EXAMPLE_LIST_LIMIT = 2
ISSUES_EXAMPLE_FIELDS = ("issue_id", "source_ref")
ISSUES_IDENTITY_TYPES = ("label", "route", "access_row", "electrical", "continuation")
REVERSE_LOCATOR_TYPES = (
    "original_path_review", "original_path_ambiguous", "original_order_conflict", "original_path_boundary",
    "original_geometry_conflict", "unexplained_wiring", "unexplained_access", "duplicate_wiring_mismatch",
    "original_label_review", "original_access_conflict", "cross_page_review", "duplicate_view_review",
    "original_path_membership", "original_label_binding_conflict",
)
ISSUES_LOCATOR_TYPES = ("access_row_missing", "access_row_unmatched", "missing_label", *REVERSE_LOCATOR_TYPES)
ISSUES_LOCATOR_FIELDS = (
    "issue_id", "region_id", "route_id", "string_id", "row_id", "group_id",
    "inverter_id", "mppt", "terminal", "count", "expected_count",
    "declared_count", "traced_count", "original_string_id", "candidate_string_ids",
)
ISSUES_LOCATOR_SOURCE_FIELDS = (
    "source_id", "unit_id", "page", "layout", "region_id", "layer",
)
ISSUES_LOCATOR_LIMIT = 8
ISSUES_LOCATOR_GROUP_BUDGET = 3_000
ISSUES_LOCATOR_BUDGET = 4_000
ISSUE_GROUP_GUIDANCE = {
    "inferred_inverter:label_prefix": (
        "Check the original access table title/header, then set that access region's existing "
        "access.inverter_group mapping explicitly (even when group and inverter numbers match). "
        "Do not confirm or guess from label_prefix alone."
    ),
}


def issue_group(issue):
    """Root-cause key from fields already on the issue: type, plus its own reason/basis/section."""
    kind = issue.get("type") or issue.get("reason") or "issue"
    for field in ISSUES_GROUP_FIELDS:
        value = issue.get(field)
        if isinstance(value, str) and value and value != kind:
            return f"{kind}:{value}"
    return kind


def trim_lists(value):
    """Copy a value with every list round to a fixed head, so an example stays small."""
    if isinstance(value, list):
        return [trim_lists(item) for item in value[:ISSUES_EXAMPLE_LIST_LIMIT]]
    if isinstance(value, dict):
        return {key: trim_lists(item) for key, item in value.items()}
    return value


def issue_example(issue):
    """Only the issue id and its source locator; the detail is read from the group."""
    return {field: trim_lists(issue[field]) for field in ISSUES_EXAMPLE_FIELDS if field in issue}


def locator_source(source_ref):
    if not isinstance(source_ref, dict):
        return None
    compact = {}
    for field in ISSUES_LOCATOR_SOURCE_FIELDS:
        value = source_ref.get(field)
        if value in (None, "", [], {}):
            continue
        compact[field] = value
    return compact or None


def issue_locators(issues, budget):
    """Bounded cross-match locators, with one source per identical page/layout region."""
    buckets: dict[Any, Any] = {}
    for issue in issues:
        source = locator_source(issue.get("source_ref"))
        key = json.dumps(source, sort_keys=True, ensure_ascii=False) if source else None
        bucket = buckets.setdefault(key, {"source": source, "items": []})
        item = {}
        for field in ISSUES_LOCATOR_FIELDS:
            value = issue.get(field)
            if value in (None, "", [], {}):
                continue
            if field == "region_id" and source and source.get("region_id") == value:
                continue
            if field == "candidate_string_ids" and isinstance(value, list):
                value = value[:ISSUES_EXAMPLE_LIST_LIMIT]
            item[field] = value
        if issue.get("type") in REVERSE_LOCATOR_TYPES:
            item["bbox"] = issue["source_ref"].get("bbox")
            for field in ("unsupported_edges", "unexplained_edges", "observed_codes", "string_ids"):
                if issue.get(field):
                    item[field] = issue[field][:ISSUES_EXAMPLE_LIST_LIMIT]
            for field in ("missing", "observed_label", "observed_count", "field", "claimed_value", "observed_value"):
                if field in issue:
                    item[field] = issue[field]
        bucket["items"].append(item)
    total = len(issues)
    for keep in range(min(total, ISSUES_LOCATOR_LIMIT), 0, -1):
        locators, shown = [], 0
        for bucket in buckets.values():
            items = bucket["items"][:keep - shown]
            if not items:
                continue
            locator = {"items": items}
            if bucket["source"]:
                locator = {"source": bucket["source"], **locator}
            locators.append(locator)
            shown += len(items)
            if shown >= keep:
                break
        payload: dict[str, Any] = {"locators": locators}
        if shown < total:
            payload["locators_omitted"] = total - shown
        used = json_size(payload)
        if used <= budget:
            return payload, used
    payload = {"locators": [], "locators_omitted": total}
    return payload, json_size(payload)


def issue_groups(document):
    """Compact, locatable root-cause groups: accurate counts, span and one locating example per group."""
    groups: dict[Any, Any] = {}
    for issue in document["issues"]:
        key = issue_group(issue)
        entry = groups.get(key)
        if entry is None:
            entry = groups[key] = {
                "group": key, "type": issue.get("type"), "count": 0, "open": 0, "unresolved": 0,
                "regions": [], "example": issue_example(issue),
            }
        entry["count"] += 1
        if issue.get("status") == "unresolved":
            entry["unresolved"] += 1
        else:
            entry["open"] += 1
        region = issue.get("region_id") or (issue.get("source_ref") or {}).get("region_id")
        if region and region not in entry["regions"]:
            entry["regions"].append(region)
    return sorted(groups.values(), key=lambda entry: (-entry["count"], entry["group"]))


def issue_groups_summary(document, *, candidate_id=None):
    groups = issue_groups(document)
    members: dict[Any, Any] = {}
    for issue in document["issues"]:
        members.setdefault(issue_group(issue), []).append(issue)
    remaining = ISSUES_LOCATOR_BUDGET
    for entry in groups:
        if entry["type"] in REVERSE_LOCATOR_TYPES:
            by_unit: dict[Any, int] = {}
            for issue in members[entry["group"]]:
                unit = issue["source_ref"].get("unit_id")
                if unit:
                    by_unit[unit] = by_unit.get(unit, 0) + 1
            entry["units"] = dict(list(by_unit.items())[:ISSUES_LOCATOR_LIMIT])
            if len(by_unit) > ISSUES_LOCATOR_LIMIT:
                entry["units_omitted"] = len(by_unit) - ISSUES_LOCATOR_LIMIT
        if entry["group"].split(":", 1)[0] not in ISSUES_LOCATOR_TYPES:
            continue
        locators, used = issue_locators(
            members[entry["group"]], min(remaining, ISSUES_LOCATOR_GROUP_BUDGET))
        entry.update(locators)
        remaining = max(0, remaining - used)
    for entry in groups:
        guidance = (ISSUE_GROUP_GUIDANCE.get(entry["group"])
                    if entry.get("type") == "inferred_inverter" else None)
        if guidance:
            entry["guidance"] = guidance
    summary = {
        "group_key": "type, plus reason/basis/source_section when present and different",
        "issues_total": len(document["issues"]),
        "open": document.get("open"),
        "unresolved": document.get("unresolved"),
        "group_count": len(groups),
        "groups": groups,
    }
    if candidate_id is not None:
        summary["read_group"] = (f"read_candidate(candidate_id='{candidate_id}', section='investigation') "
                                 "lists open questions with their group and original views.")
        summary["read_all"] = (f"read_candidate(candidate_id='{candidate_id}', section='issues'). "
                               "Pass next_offset as offset for the next page.")
    else:
        summary["read_group"] = "read_artifact(role='issues', group='<group>', page=N) reads that group's records by page."
        summary["read_all"] = "read_artifact(role='issues', page=N) reads the whole list by page; merge pages 1..pages in order."
    return summary


def expand_group_decisions(corrections, load_issues):
    """Expand unresolved_group entries into one validated unresolved decision per issue in the group."""
    if not corrections or not any(isinstance(item, dict) and item.get("type") == "unresolved_group"
                                  for item in corrections):
        return corrections
    if any(isinstance(item, dict) and item.get("type") in ISSUES_IDENTITY_TYPES for item in corrections):
        raise ValueError("Defer issue groups in their own extract; a combined batch that changes relations "
                         "or routes rewrites issue_id, so a group decision would carry a stale id.")
    index: dict[Any, Any] = {}
    for issue in load_issues():
        index.setdefault(issue_group(issue), []).append(issue)
    expanded = []
    for item in corrections:
        if not isinstance(item, dict) or item.get("type") != "unresolved_group":
            expanded.append(item)
            continue
        group = item.get("group")
        members = index.get(group)
        if not members:
            available = ", ".join(sorted(index)) or "none"
            raise ValueError(f"Unknown issue group {group!r}. Groups: {available}.")
        selected = [issue for issue in members if issue.get("status") != "unresolved"]
        if not selected:
            raise ValueError(f"Every issue in group {group!r} is already unresolved.")
        candidates = {key: value for key, value in item.items()
                      if isinstance(key, str) and key.startswith("candidate_")}
        for issue in selected:
            expanded.append({"type": "unresolved", "issue_id": issue["issue_id"],
                             "reason": item.get("reason") or "",
                             "checked_refs": item.get("checked_refs") or [],
                             **candidates})
    return expanded


def json_size(value):
    """Byte size of the value as the MCP server serializes it (pydantic_core, indent=2, UTF-8)."""
    return len(json.dumps(value, ensure_ascii=False, indent=2).encode("utf-8"))


def issue_counts(document):
    """Count open/unresolved issues by issue type for reports."""
    counts: dict[Any, Any] = {}
    for issue in (document or {}).get("issues") or ():
        kind = issue.get("type") or issue.get("reason") or "issue"
        entry = counts.setdefault(kind, {"open": 0, "unresolved": 0})
        if issue.get("status") == "unresolved":
            entry["unresolved"] += 1
        else:
            entry["open"] += 1
    return counts


def open_issues(document, ignored_types=()):
    """Return open issues that are not intentionally ignored by the caller policy."""
    ignored = set(ignored_types)
    return [issue for issue in (document or {}).get("issues") or ()
            if issue.get("status") == "open" and issue.get("type") not in ignored]
