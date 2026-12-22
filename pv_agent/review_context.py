"""Bounded model projections of the full review tool responses."""

from typing import Any
from collections import Counter


def review_summary(review):
    if review.get("focus"):
        return {k: v for k, v in review.items() if k != "groups_ready"}
    return review


def extraction_summary(data):
    regions = {key: {k: v for k, v in region.items() if k != "parameters"}
               for key, region in data["region_results"].items()}
    issues = data["issue_groups"]
    groups = [{k: v for k, v in group.items() if k not in ("example", "locators")}
              for group in issues["groups"]]
    return {**data, "region_results": regions, "review": review_summary(data["review"]),
            "issue_groups": {**issues, "groups": groups},
            "detail": "read_artifact(role='result') for parameters, role='issues' with group and page for sources"}


def group_index(data):
    groups = []
    for group in data["groups"]:
        summary = {k: v for k, v in group.items() if k not in ("objects", "members", "missing_issue_ids")}
        strings = [obj["id"] for obj in group["objects"] if obj["kind"] == "string"]
        if strings:
            summary["string_examples"] = strings[:3]
        summary["missing_issue_count"] = len(group["missing_issue_ids"])
        groups.append(summary)
    return {**data, "groups": groups, "detail": "detail=true for all objects, members and missing_issue_ids"}


def _example(issue):
    result: dict[Any, Any] = {}
    for key, value in issue.items():
        if key in ("source_ref", "question", "description") or value is None:
            continue
        if isinstance(value, list) and len(value) > 4:
            result[key + "_examples"] = value[:4]
            result[key + "_truncated"] = True
        else:
            result[key] = value
    return result


def evidence_summary(meta):
    visible = {key for tile in meta["tiles"] for key in tile["issue_ids"]}
    groups = []
    for group in meta["groups"]:
        summary = {k: v for k, v in group.items() if k not in ("objects", "issues", "unlocated_issue_ids")}
        unlocated = group["unlocated_issue_ids"]
        if unlocated:
            summary["unlocated_count"] = len(unlocated)
            summary["unlocated_examples"] = unlocated[:4]
        local = [i for i in group["issues"] if i["issue_id"] in visible or not meta["tiles_total"]]
        if not local and not unlocated:
            groups.append({"review_group_id": group["review_group_id"]})
            continue
        summary["page_types"] = dict(Counter(i["type"] for i in local))
        if local and all(i.get("table_handle") for i in local):
            device = local[0]
            summary["source_ref"] = device["source_ref"]
            summary["observed_strings"] = [i["observed_string_id"] for i in local if i.get("observed_string_id")]
            summary["blocking"] = any(not i["can_defer"] for i in local)
            groups.append(summary)
            continue
        # Show one example per type before repeating common missing fields.
        local.sort(key=lambda i: (i["status"] == "unresolved", i["can_defer"]))
        examples: dict[Any, Any] = {}
        for issue in local:
            examples.setdefault(issue["type"], issue)
        selected = list(examples.values())[:4]
        for issue in local:
            if len(selected) == 4:
                break
            if issue not in selected:
                selected.append(issue)
        summary["issue_examples"] = [_example(i) for i in selected]
        groups.append(summary)
    return {**{k: v for k, v in meta.items() if k != "tiles"}, "groups": groups,
            "detail": "detail=true for full group and tile metadata"}


def tile_summary(meta):
    result = {k: v for k, v in meta.items() if k not in ("bbox", "bounds", "page", "layout", "source_id")}
    if len(meta["issue_ids"]) > 4:
        result["issue_count"] = len(result.pop("issue_ids"))
        result["issue_id_examples"] = meta["issue_ids"][:4]
    return result
