"""Check reprinted wiring against measured paths on the retained PDF sheets."""

from typing import Any
from collections import Counter, defaultdict

import numpy as np
from shapely import LineString, STRtree, box, union_all

from pv_topology.topology.views import fit_uniform_scale

_CELL_TOLERANCE = .05


def _bounds(paths):
    boxes = np.array([r for path in paths for r in path["outlines"]])
    return np.array([boxes[:, :2].min(axis=0), boxes[:, 2:].max(axis=0)])


def _unique_labels(labels):
    counts = Counter(row["code"] for row in labels)
    return {row["code"]: row for row in labels if counts[row["code"]] == 1}


def _transforms(primary, view):
    if not view["labels"]:
        # Unlabelled backgrounds must show the same array extent, with a single scale on both axes.
        x, y = _bounds(primary["paths"]), _bounds(view["paths"])
        scale = np.ptp(y, axis=0).sum() / np.ptp(x, axis=0).sum()
        if np.max(np.abs(np.ptp(y, axis=0) - scale * np.ptp(x, axis=0))) < .01 * np.ptp(y, axis=0).min():
            yield np.eye(2) * scale, (y - x * scale).mean(axis=0), None
        return
    first, second = (_unique_labels(data["labels"]) for data in (primary, view))
    codes = sorted(code for code in first.keys() & second.keys()
                   if all(first[code].get(k) == second[code].get(k) for k in ("count", "mppt")))
    if len(codes) < 3:
        return
    x, y = (np.array([d[c]["bbox"] for c in codes]).reshape(-1, 2, 2).mean(axis=1) for d in (first, second))
    for turn in range(4):
        rotation = np.linalg.matrix_power(np.array([[0, -1], [1, 0]]), turn)
        if fit := fit_uniform_scale(x @ rotation, y):
            scale, offset = fit
            matrix = rotation * scale
            errors = np.linalg.norm(x @ matrix + offset - y, axis=1)
            yield matrix, offset, dict(zip(codes, errors))


def _projected_match(path, matrix, offset, candidates, tree):
    projected = np.asarray(path["outlines"]).reshape(-1, 2, 2) @ matrix + offset
    boxes = np.sort(projected, axis=1).reshape(-1, 4)
    tolerance = _CELL_TOLERANCE * (boxes[:, 2:] - boxes[:, :2]).min()
    axis = LineString(np.asarray(path["axis"]) @ matrix + offset)
    for i in tree.query(axis, predicate="dwithin", distance=tolerance):
        cells = candidates[i]["outlines"]
        if len(cells) != len(boxes) or not any(
                np.max(np.abs(boxes[::step] - cells)) <= tolerance for step in (1, -1)):
            continue
        other = tree.geometries[i]
        if axis.buffer(tolerance).covers(other) and other.buffer(tolerance).covers(axis):
            yield int(i), tolerance


def repeated_wiring(ledger, observed, members, strings, matches):
    """Only remove the individual paths with a unique, two-dimensional registration."""
    primary, references = defaultdict(list), {}
    for unit in ledger["units"]:
        uid = unit["unit_id"]
        decision = ledger["decisions"].get(uid, {})
        if unit["kind"] != "page" or decision.get("duplicate_of") or len(observed[uid]["paths"]) < 3:
            continue
        source = unit["source_ref"].get("source_id", "main")
        if decision.get("decision") == "extract" and members.get(uid):
            primary[source].append(uid)
        elif (decision.get("decision") == "reference" and decision.get("origin") == "automatic"
              and not members.get(uid)):
            references[uid] = source

    owners = Counter(mid for s in strings for mid in s["member_ids"])
    names = {frozenset(s["member_ids"]): s.get("original_code", s["string_id"])
             for s in strings if all(owners[mid] == 1 for mid in s["member_ids"])}
    result: dict[Any, Any] = {}
    for uid, source in references.items():
        data = observed[uid]
        tree = STRtree([LineString(p["axis"]) for p in data["paths"]])
        registrations = []
        for key in primary[source]:
            detail = observed[key]
            for matrix, offset, errors in _transforms(detail, data):
                pairs, pending = [], []
                for j, (seq, _) in enumerate(matches(key)):
                    code = names.get(frozenset(seq))
                    if not code or len(set(seq)) != len(seq):
                        continue
                    hits = list(_projected_match(detail["paths"][j], matrix, offset, data["paths"], tree))
                    if len(hits) != 1:
                        continue
                    (i, tolerance), = hits
                    if errors is not None and (code not in errors or errors[code] > 4 * tolerance):
                        pending.append([i, j])
                        continue
                    pairs.append((i, j, tolerance))
                if len(pairs) < 3 or len({i for i, _, _ in pairs}) != len(pairs):
                    continue
                registrations.append((key, matrix, offset, pairs, pending))
        if not data["labels"] and len(registrations) != 1:
            continue
        votes = Counter(i for _, _, _, pairs, pending in registrations for i, *_ in [*pairs, *pending])
        for key, matrix, offset, pairs, pending in registrations:
            unique = [(i, j, tol) for i, j, tol in pairs if votes[i] == 1]
            if len(unique) < 3:
                continue
            # Aligned rows alone cannot identify a roof. Require spatial spread across both axes.
            centers = np.array([np.asarray(data["paths"][i]["outlines"]).reshape(-1, 2).mean(axis=0)
                                for i, _, _ in unique])
            spread = np.linalg.svd(centers - centers.mean(axis=0), compute_uv=False)
            if spread[1] < np.median([tol for _, _, tol in unique]) / _CELL_TOLERANCE:
                continue
            result.setdefault(uid, []).append(dict(primary=key, matrix=matrix.tolist(), offset_pt=offset.tolist(),
                                                   review_pairs=[[i, j] for i, j in pending if votes[i] == 1],
                                                   path_pairs=[[i, j] for i, j, _ in unique]))
    return result


def _caption_at_path(data, label, index, axes):
    route = data["paths"][index]
    if label.get("count") != len(route["outlines"]):
        return False
    x, y, u, v = route["outlines"][0]
    short = min(u - x, v - y)
    caption = box(*label["bbox"])
    if axes.geometries[index].distance(caption) > .15 * short:
        return False
    rivals = set(axes.query(caption, predicate="dwithin", distance=.4 * short)) - {index}
    if not rivals:
        return True
    # Long text can clip another cable. Compare the text centreline to both sets of original cells.
    a, b, c, d = caption.bounds
    cx, cy = caption.centroid.coords[0]
    center = LineString([(a, cy), (c, cy)] if c - a > d - b else [(cx, b), (cx, d)])

    def coverage(i):
        cells = union_all([box(*r) for r in data["paths"][i]["outlines"]])
        return center.intersection(cells).length / center.length

    return coverage(index) >= .6 and all(coverage(i) <= .15 for i in rivals)


def registered_captions(repeats, observed, matches, strings):
    """Check both views independently and keep the distinct local evidence for unmatched captions."""
    checked, disputed = set(), {}
    by_members = {frozenset(s["member_ids"]): s for s in strings}
    for uid, views in repeats.items():
        view = observed[uid]
        if not view["labels"]:
            continue
        labels = _unique_labels(view["labels"])
        axes = STRtree([LineString(r["axis"]) for r in view["paths"]])
        for pair in views:
            key = pair["primary"]
            detail = observed[key]
            originals = _unique_labels(detail["labels"])
            original_axes = STRtree([LineString(r["axis"]) for r in detail["paths"]])
            for i, j in pair["review_pairs"]:
                disputed[uid, i] = by_members[frozenset(matches(key)[j][0])]
            for i, j in pair["path_pairs"]:
                row = by_members[frozenset(matches(key)[j][0])]
                code = row.get("original_code", row["string_id"])
                if (_caption_at_path(view, labels[code], i, axes)
                        and _caption_at_path(detail, originals[code], j, original_axes)):
                    checked.add(row["string_uid"])
    return checked, disputed
