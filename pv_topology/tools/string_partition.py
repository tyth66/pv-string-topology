"""Resolve repeated local numbers only when whole strings form one complete zoning."""

from collections import Counter, defaultdict
from functools import cache


def _projections(boxes):
    # Project each module before taking the string envelope, including for tilted arrays.
    left, top, right, bottom = zip(*boxes)
    return [
        (min(left), max(right)),
        (min(top), max(bottom)),
        (min(x+y for x, y, _, _ in boxes), max(u+v for _, _, u, v in boxes)),
        (min(x-v for x, _, _, v in boxes), max(u-y for _, y, u, _ in boxes)),
    ]


def _edge_groups(keys, projections, sizes):
    """A cut must leave a gap along the entire boundary, without splitting a path."""
    if len(keys) in sizes:
        yield keys
        return
    seen = set()
    for axis in range(4):
        for direction in (1, -1):
            intervals = sorted((a, b, k) if direction == 1 else (-b, -a, k)
                               for k in keys for a, b in [projections[k][axis]])
            edge = float("-inf")
            for i, (lo, hi, _) in enumerate(intervals):
                if i in sizes and edge < lo:
                    group = frozenset(k for _, _, k in intervals[:i])
                    if group not in seen:
                        seen.add(group)
                        yield group
                edge = max(edge, hi)


def _bounds(refs):
    left, top, right, bottom = zip(*(r["bbox"] for r in refs))
    return dict(refs[0], bbox=[min(left), min(top), max(right), max(bottom)])


def _isolate_conflict(zones, paths, devices, issue):
    """Require one zone to explain the entire observed surplus and deficit."""
    by_id = {d["inverter_id"]: d for d in devices}
    conflicts = []
    for group, zone in zones:
        owners = [by_id[inv] for inv in zone["inverters"]]
        expected = [Counter(c for t in d["tracks"] for c in t["strings"]) for d in owners]
        if any(c != expected[0] for c in expected):
            return False
        actual = Counter(paths[k].get("original_code", paths[k]["string_id"]) for k in group)
        if actual == expected[0]:
            continue
        extra, missing = actual - expected[0], expected[0] - actual
        if (len(owners) != 1 or extra != issue["extra_on_plan"] or missing != issue["extra_in_notes"]
                or not extra.keys() <= expected[0].keys()):
            return False
        conflicts.append((group, zone, owners[0]))
    if len(conflicts) != 1:
        return False
    group, zone, owner = conflicts[0]
    excess = issue["extra_on_plan"]
    disputed = sorted((paths[k] for k in group if paths[k].get("original_code", paths[k]["string_id"]) in excess),
                      key=lambda s: s["string_id"])

    labels = _bounds([s["source_ref"] for s in disputed])
    codes = excess.keys() | issue["extra_in_notes"].keys()
    conflict_mppts = [t["code"] for t in owner["tracks"] if codes.intersection(t["strings"])]
    refs = [owner["source_refs"][1]]
    refs.extend(t["source_ref"] for t in owner["tracks"] if codes.intersection(t["strings"]))
    inv = owner["inverter_id"]
    zone["conflicting_codes"] = sorted(excess)
    zone["conflict_mppts"] = conflict_mppts
    issue.update(inverter_id=inv, string_ids=[s["string_id"] for s in disputed],
                 source_ref=labels, source_refs=[labels, _bounds(refs)],
                 description=f"{inv} 分区内重复标注 {'、'.join(sorted(excess))}，"
                             f"缺少 {'、'.join(sorted(issue['extra_in_notes']))}，仅核对这些路径和接入说明。")
    zone["review_refs"] = list(issue["source_refs"])
    return True


def _separate_peers(zones, paths, devices, pins, issues):
    """Intersect system lengths and verified route ownership across both permutations."""
    by_id = {d["inverter_id"]: d for d in devices}
    peers = defaultdict(list)
    for group, zone in zones:
        if len(zone["inverters"]) == 2:
            peers[tuple(zone["inverters"])].append((group, zone))
    for pair, regions in peers.items():
        regions.sort(key=lambda item: (item[1]["source_ref"]["bbox"][1], item[1]["source_ref"]["bbox"][0]))
        owners = [by_id[inv] for inv in pair]
        _match_pair(regions, paths, owners, pins, issues)


def _match_pair(regions, paths, owners, pins, issues):
    evidence = [d["string_anchor"] for d in owners if "string_anchor" in d]
    anchors = [pins[k] for group, _ in regions for k in sorted(group) if k in pins]
    pair = [d["inverter_id"] for d in owners]
    matches = [pair, pair[::-1]]
    for index, (group, _) in enumerate(regions):
        lengths = {paths[k].get("original_code", paths[k]["string_id"]): paths[k]["module_count"]
                   for k in group if paths[k]["membership_reverse_status"] == "supported"}
        if any(a["code"] not in lengths for a in evidence) or (anchors and len(lengths) != len(group)):
            return
        fixed = {pins[k]["inverter_id"] for k in group if k in pins}
        excluded = {a["inverter_id"] for a in evidence if lengths[a["code"]] != a["module_count"]}
        matches = [order for order in matches if fixed <= {order[index]} and order[index] not in excluded]
    refs = [zone["source_ref"] for _, zone in regions]
    if len(matches) == 1:
        for inv, (_, zone) in zip(matches[0], regions):
            zone["inverters"] = [inv]
            if evidence:
                zone["system_anchors"] = evidence
            if anchors:
                zone["route_anchors"] = anchors
    elif not matches:
        if anchors:
            issues.append(dict(type="original_access_conflict", reason="inverter_partition_conflict",
                               field="inverter_id", string_id=anchors[0]["string_id"],
                               source_ref=anchors[0]["source_ref"],
                               source_refs=refs + [a["source_ref"] for a in anchors + evidence],
                               description="已确认的组串归属与分区互斥关系或系统图冲突，未推导其他接线。"))
    elif all(paths[k]["membership_reverse_status"] == "supported" for group, _ in regions for k in group):
        choices = dict(orders=matches, zones=[
            dict(bbox=zone["source_ref"]["bbox"], string_ids=sorted(paths[k]["string_id"] for k in group))
            for group, zone in regions])
        refs.append(_bounds([d["source_refs"][0] for d in owners]))
        notes = [d["source_refs"][1] for d in owners]
        notes.extend(t["source_ref"] for d in owners for t in d["tracks"])
        refs.append(_bounds(notes))
        for _, zone in regions:
            zone.update(inverter_choices=choices, review_refs=refs)


def string_partitions(devices, strings, modules, conflict, pins, issues):
    """Match disjoint regions to complete (label set, module count) signatures."""
    # When labels are disputed, establish the cuts from geometry and totals alone.
    def signature(codes, count):
        labels = tuple(sorted(codes))
        return len(labels), count, labels if conflict is None else ()

    owners = defaultdict(list)
    for device in devices:
        codes = (code for t in device["tracks"] for code in t["strings"])
        owners[signature(codes, device["capacity"]["module_count"])].append(device["inverter_id"])
    if sum(d["capacity"]["module_count"] for d in devices) != sum(s["module_count"] for s in strings):
        return {}
    paths = {s["string_uid"]: s for s in strings}
    projections = {}
    seen = set()
    for key, s in paths.items():
        members = s["member_ids"]
        seen.update(members)
        refs = [modules[m]["source_ref"] for m in members]
        if not members or any(r["unit_id"] != s["source_ref"]["unit_id"] for r in refs):
            return {}
        projections[key] = _projections([r["bbox"] for r in refs])
    if len(seen) != sum(s["module_count"] for s in strings):
        return {}

    # Equivalent devices share a signature. Do not enumerate permutations of their IDs.
    @cache
    def covers(keys, remaining):
        if not remaining:
            return {frozenset()} if not keys else set()
        solutions = set()
        for group in _edge_groups(keys, projections, {sig[0] for sig in remaining}):
            codes = (paths[k].get("original_code", paths[k]["string_id"]) for k in group)
            sig = signature(codes, sum(paths[k]["module_count"] for k in group))
            if sig not in remaining:
                continue
            rest = list(remaining)
            rest.remove(sig)
            for cover in covers(keys - group, tuple(rest)):
                solutions.add(cover | {(group, sig)})
                if len(solutions) > 1:
                    return solutions
        return solutions

    requirements = tuple(sig for sig, ids in owners.items() for _ in ids)
    solutions = covers(frozenset(paths), requirements)
    if len(solutions) != 1:
        return {}
    zones = []
    for group, sig in solutions.pop():
        axes = [projections[k] for k in group]
        bbox = [min(a[0][0] for a in axes), min(a[1][0] for a in axes),
                max(a[0][1] for a in axes), max(a[1][1] for a in axes)]
        ref = devices[0]["source_refs"][0]
        zone = dict(source_ref=dict(ref, bbox=bbox), string_count=len(group), module_count=sig[1],
                    inverters=sorted(owners[sig]))
        zones.append((group, zone))
    if conflict is not None and not _isolate_conflict(zones, paths, devices, conflict):
        return {}
    _separate_peers(zones, paths, devices, pins, issues)
    return {key: zone for group, zone in zones for key in group}
