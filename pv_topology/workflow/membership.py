"""Recover local string membership from independent, unbranched drawing paths."""

from typing import Any
from collections import Counter, defaultdict

LOCAL_MEMBERSHIP_RULE = "local_membership_from_original_paths"


def _groups(boundaries):
    linked = defaultdict(set)
    for issue in boundaries:
        ids = issue["string_ids"]
        for sid in ids[1:]:
            linked[ids[0]].add(sid)
            linked[sid].add(ids[0])
    while linked:
        start = next(iter(linked))
        group, pending = set(), {start}
        while pending:
            sid = pending.pop()
            group.add(sid)
            pending.update(linked.pop(sid) - group)
        yield sorted(group)


def _anchored_chain(row, neighbors, count):
    # Every already supported adjacency must stay on its original string.
    anchors = [(a, b) for a, b in row["edges"] if b in neighbors[a]]
    if not anchors:
        return None
    a, b = anchors[0]
    seen = {a, b}
    ends = []
    for previous, current in ((b, a), (a, b)):
        side = [current]
        while following := neighbors[current] - {previous}:
            if len(following) != 1:
                return None
            previous, current = current, following.pop()
            if current in seen:
                return None
            seen.add(current)
            side.append(current)
        ends.append(side)
    if len(seen) != count or any(left not in seen for left, _ in anchors):
        return None
    return ends[0][::-1] + ends[1]


def membership_candidates(artifacts, protected):
    issues = artifacts["issues"]["issues"]
    boundaries = [i for i in issues if i.get("type") == "original_path_boundary" and len(i.get("string_ids", [])) > 1]
    if not boundaries:
        return
    topology, manifest = artifacts["topology"], artifacts["manifest"]
    strings = {s["string_id"]: s for s in topology["strings"]}
    affected = {sid for issue in boundaries for sid in issue["string_ids"]}
    local = {mid for sid in affected for mid in strings[sid]["member_ids"]}
    uses = Counter(mid for s in topology["strings"] for mid in s["member_ids"] if mid in local)
    routes = {r["string_uid"]: r for r in manifest["routes"] if r.get("string_uid")}
    counts: Any = defaultdict(set)
    for label in manifest["labels"]:
        counts[label["string_id"]].update(c["count"] for c in label.get("count_claims", []))
    neighbors = defaultdict(set)
    path_indices = defaultdict(set)
    paths = topology["original_paths"]
    for index, path in enumerate(paths):
        for a, b in path["edges"]:
            if a not in local and b not in local:
                continue
            neighbors[a].add(b)
            neighbors[b].add(a)
            path_indices[a].add(index)
            path_indices[b].add(index)
    blocked = set()
    for issue in issues:
        if issue.get("status") == "unresolved" or issue.get("type") in {
            "original_label_review", "duplicate_label", "missing_label", "duplicate_view_conflict",
        }:
            blocked.add(issue.get("string_id"))
            blocked.update(issue.get("string_ids", []))
    joined = {rid for key in protected if key[0] == "continuation" for rid in key[2:]}
    for group in _groups(boundaries):
        if blocked.intersection(group):
            continue
        rows = [strings[sid] for sid in group]
        if len({row["region_id"] for row in rows}) != 1:
            continue
        members = {mid for row in rows for mid in row["member_ids"]}
        if any(uses[mid] != 1 or not topology["modules"][mid].get("module_uid") for mid in members):
            continue
        indices = sorted({index for mid in members for index in path_indices[mid]})
        refs = [paths[i]["source_ref"] for i in indices]
        if any(i.get("type") == "unexplained_wiring" and i.get("source_ref") in refs for i in issues):
            continue
        targets: list[Any] = []
        corrections: list[Any] = []
        assigned: set[Any] = set()
        basis = "自动修复：原图连续走线和标注块数唯一确定局部组件归属，保留各串已有走线证据。"
        for row in rows:
            uid, sid = row["string_uid"], row["string_id"]
            region, rid = row["region_id"], row["route_id"]
            route = routes.get(uid)
            if (not route or ("route", region, rid) in protected or rid in joined or route["route_id"] != rid
                    or route.get("continuations") or not row["ordered_module_ids"]
                    or route.get("status") != "traced" or route.get("direction_basis") not in (None, "canonical")
                    or row.get("missing_module_ids") or row.get("conflict_module_ids")
                    or row.get("label_status") == "inferred" or row.get("label_match_evidence")
                    or not row.get("label_text") or "?" in row["label_text"]):
                break
            expected = (counts[sid] | {row["declared_module_count"]}) - {None}
            if len(expected) != 1:
                break
            order = _anchored_chain(row, neighbors, expected.pop())
            if not order or assigned.intersection(order) or set(order) == set(row["member_ids"]):
                break
            assigned.update(order)
            targets.append(dict(kind="route", region_id=region, route_id=rid, string_id=sid, string_uid=uid))
            corrections.append(dict(type="route", region_id=region, route_id=rid, ordered_module_ids=order, basis=basis))
        if len(targets) == len(rows) and assigned == members:
            yield dict(rule=LOCAL_MEMBERSHIP_RULE, rule_version=1, targets=targets, corrections=corrections,
                       issue_ids=sorted(i["issue_id"] for i in boundaries if i["string_ids"][0] in group),
                       basis=basis, evidence_refs=refs)
