"""Independent accuracy evaluation for extracted PV string topology.

CLI:
    .venv/bin/python -m pv_topology.evaluation.topology_eval predicted.json truth.json \
        [--module-map map.json] [--tolerance 5]

Accepts a verified five-file 2.0 bundle, its UID topology, or compiler records.
For multiple coordinate frames provide coordinate_frame_uid on truth modules
or an explicit module map. Predictions require UID series and device relations.

Independent benchmark ("truth") input:
    {
      "modules": [
        {"id": "M1", "center": [x, y]},
        {"id": "M2", "bbox": [x0, y0, x1, y1]},
        {"id": "M3", "polygon": [[x, y], ...]}
      ],
      "strings": [
        {"id": "S1", "module_ids": ["M1", "M2", "M3"],
         "inverter_id": "INV-1", "mppt": "MPPT-1", "terminal": "PV-1",
         "edges": [["M1", "M2"], ["M2", "M3"]]}
      ]
    }

Center for a module comes from "center", else the bbox midpoint, else the
mean of its polygon vertices. Truth "module_ids" is required and defines the
series order; the optional "edges" overrides consecutive adjacency. Truth
electrical fields are optional. Truth ids missing from "modules" are ignored
and counted; duplicate truth module ids keep the first one.

Conventions:
- Module matching is one-to-one: an explicit module_map (predicted id ->
  truth id) replaces geometry, otherwise nearest centers within
  module_tolerance are matched greedily.
- complete_strings excludes incomplete truth paths and returns null for no
  eligible truth. Legacy ratios and F1 use 0.0 for an empty denominator.
- Strings are matched one-to-one greedily by mapped member overlap (largest
  overlap first, then smallest size difference); only overlapping pairs match.
- member_* scores compare the mapped predicted member set with the truth set;
  exact means the two sets are equal after missing, unknown or unmapped member
  refs are dropped. `full_truth.strings` keeps that overlap-matched count and
  recall, and adds strict_matched/precision/recall/f1 using all predicted and
  truth strings as denominators. A strict string match requires non-empty clean
  raw member lists on both sides (no unknown, unmapped, duplicate, missing or
  extra refs, and no duplicated truth module declarations) with identical
  mapped member sets.
- Edges are compared as undirected sets, so a reversed string is equivalent.
  Edge precision/recall/F1 are micro-averaged over matched string pairs;
  edges whose endpoints failed module matching are dropped.
- Field accuracy only counts matched string pairs and truth fields that are
  present: predicted None is missing, unequal is incorrect, equal is correct.
- A predicted string is unresolved when it has no connection row or its
  inverter_id, mppt and terminal are all None.
- `prediction_status` counts each predicted field's evidence state without
  truth input: inverter_id uses inverter_status, mppt uses mppt_status and
  terminal uses terminal_status; absent or unrecognized states count as
  unresolved. Its edge count includes each predicted string's valid undirected
  edges against its own module table, deduplicated per string.
- `full_truth` scores every annotated truth field and valid truth edge. Truth
  strings without a predicted pair stay in the denominator as missing. An
  absent truth field counts as truth_missing; an explicit null counts as
  truth_unresolved and stays outside the field denominator. A predicted field
  is correct only when its state is confirmed or inferred and the value
  matches; unresolved (even with a non-null value) and missing predictions are
  never correct. The full edge precision denominator includes every predicted
  string's valid local undirected edges (unmatched or extra strings included),
  while edge correctness still requires truth module mapping; legacy
  matched-pair edge metrics keep their original behavior.
"""

from typing import Any
import argparse
from collections import Counter
import json
import math
import sys
from pathlib import Path

from pv_topology.evaluation.relations import scoring_records

FIELDS = ("inverter_id", "mppt", "terminal")
STATUS_FIELDS = {
    "inverter_id": "inverter_status",
    "mppt": "mppt_status",
    "terminal": "terminal_status",
}
STATES = ("confirmed", "inferred", "unresolved")


def _ratio(numerator, denominator):
    return numerator / denominator if denominator else 0.0


def _f1(precision, recall):
    return 2 * precision * recall / (precision + recall) if precision + recall else 0.0


def _centers(modules):
    centers = {}
    for module_id, module in modules.items():
        center = module.get("center")
        if center is None:
            bbox = module.get("bbox")
            if bbox is not None:
                center = [(bbox[0] + bbox[2]) / 2.0, (bbox[1] + bbox[3]) / 2.0]
            elif module.get("polygon"):
                xs, ys = zip(*module["polygon"])
                center = [sum(xs) / len(xs), sum(ys) / len(ys)]
            else:
                raise ValueError(f"module {module_id!r} has no center, bbox or polygon")
        centers[module_id] = (float(center[0]), float(center[1]))
    return centers


def _truth_modules(truth):
    modules, duplicates = {}, []
    for module in truth.get("modules") or []:
        module_id = module["id"]
        if module_id in modules:
            duplicates.append(module_id)
            continue
        modules[module_id] = module
    return modules, sorted(duplicates)


def _match_modules(predicted_centers, truth_centers, module_map, module_tolerance, predicted_frames, truth_frames):
    mapping, used_truth = {}, set()
    if module_map is not None:
        for predicted_id, truth_id in sorted(module_map.items()):
            if predicted_id in predicted_centers and truth_id in truth_centers and truth_id not in used_truth:
                mapping[predicted_id] = truth_id
                used_truth.add(truth_id)
        return mapping
    candidates = []
    for predicted_id, (px, py) in predicted_centers.items():
        for truth_id, (tx, ty) in truth_centers.items():
            if truth_frames.get(truth_id) and predicted_frames.get(predicted_id) != truth_frames[truth_id]:
                continue
            distance = math.hypot(px - tx, py - ty)
            if distance <= module_tolerance:
                candidates.append((distance, predicted_id, truth_id))
    candidates.sort()
    for _, predicted_id, truth_id in candidates:
        if predicted_id in mapping or truth_id in used_truth:
            continue
        mapping[predicted_id] = truth_id
        used_truth.add(truth_id)
    return mapping


def _mapped_members(members, modules, mapping):
    mapped, unknown, unmapped = set(), 0, 0
    for module_id in members:
        if module_id not in modules:
            unknown += 1
        elif module_id in mapping:
            mapped.add(mapping[module_id])
        else:
            unmapped += 1
    return mapped, unknown, unmapped


def _truth_members(string, modules):
    members, unknown = set(), 0
    for module_id in string["module_ids"]:
        if module_id in modules:
            members.add(module_id)
        else:
            unknown += 1
    return members, unknown


def _raw_edges(string):
    edges = string.get("edges")
    if edges is not None:
        return [tuple(edge) for edge in edges]
    order = string.get("ordered_module_ids") or string.get("module_ids") or []
    return list(zip(order, order[1:]))


def _edge_set(string, valid_ids, mapping=None):
    edges = set()
    for first, second in _raw_edges(string):
        if mapping is not None:
            first, second = mapping.get(first), mapping.get(second)
        if first is None or second is None or first == second:
            continue
        if first in valid_ids and second in valid_ids:
            edges.add(frozenset((first, second)))
    return edges


def _pair_strings(predicted_members, truth_members):
    candidates = []
    for predicted_index, predicted_set in enumerate(predicted_members):
        for truth_index, truth_set in enumerate(truth_members):
            overlap = len(predicted_set & truth_set)
            if overlap:
                candidates.append((-overlap, abs(len(predicted_set) - len(truth_set)),
                                   predicted_index, truth_index))
    candidates.sort()
    pairs, used_predicted, used_truth = [], set(), set()
    for _, _, predicted_index, truth_index in candidates:
        if predicted_index in used_predicted or truth_index in used_truth:
            continue
        used_predicted.add(predicted_index)
        used_truth.add(truth_index)
        pairs.append((predicted_index, truth_index))
    pairs.sort()
    return pairs


def prediction_status(topology):
    """Count predicted field states without consulting any truth input."""
    return _prediction_status(scoring_records(topology))


def _prediction_status(topology):
    strings = topology.get("strings") or []
    module_ids = set(topology.get("modules") or {})
    connections = {row["string_id"]: row for row in topology["connection_observations"]}
    fields = {name: {state: 0 for state in STATES} for name in FIELDS}
    for string in strings:
        connection = connections.get(string["string_id"], {})
        for name in FIELDS:
            state = connection.get(STATUS_FIELDS[name])
            fields[name][state if state in STATES else "unresolved"] += 1
    return {
        "strings": len(strings),
        "edges": sum(len(_edge_set(string, module_ids)) for string in strings),
        "fields": fields,
    }


def evaluate_topology(predicted, truth, *, module_map=None, module_tolerance=5.0):
    """Score predicted topology against the independent benchmark; see the module docstring."""
    return score_records(scoring_records(predicted), truth, module_map=module_map, module_tolerance=module_tolerance)


def score_records(predicted, truth, *, module_map=None, module_tolerance=5.0):
    predicted_modules = predicted.get("modules") or {}
    truth_modules, duplicate_ids = _truth_modules(truth)
    predicted_centers = _centers(predicted_modules)
    truth_centers = _centers(truth_modules)
    predicted_frames = {key: row.get("coordinate_frame_uid") for key, row in predicted_modules.items()}
    truth_frames = {key: row.get("coordinate_frame_uid") for key, row in truth_modules.items()}
    if module_map is None and len(set(predicted_frames.values())) > 1 and not all(truth_frames.values()):
        raise ValueError("Multi-frame scoring needs truth coordinate_frame_uid or an explicit module map")
    mapping = _match_modules(predicted_centers, truth_centers, module_map, module_tolerance,
                             predicted_frames, truth_frames)
    truth_ids = set(truth_modules)
    duplicate_id_set = set(duplicate_ids)

    predicted_strings = predicted.get("strings") or []
    predicted_members, predicted_edges, predicted_local_edges, predicted_clean = [], [], [], []
    predicted_module_ids = set(predicted_modules)
    unknown_predicted = unmapped_predicted = 0
    for string in predicted_strings:
        members, unknown, unmapped = _mapped_members(string["member_ids"], predicted_modules, mapping)
        predicted_members.append(members)
        predicted_edges.append(_edge_set(string, truth_ids, mapping))
        predicted_local_edges.append(_edge_set(string, predicted_module_ids))
        predicted_clean.append(
            bool(string["member_ids"])
            and unknown == 0
            and unmapped == 0
            and len(members) == len(string["member_ids"])
            and not (members & duplicate_id_set)
        )
        unknown_predicted += unknown
        unmapped_predicted += unmapped

    truth_strings = truth.get("strings") or []
    truth_members, truth_edges, truth_clean = [], [], []
    unknown_truth = 0
    for string in truth_strings:
        members, unknown = _truth_members(string, truth_modules)
        truth_members.append(members)
        truth_edges.append(_edge_set(string, truth_ids))
        truth_clean.append(
            bool(string["module_ids"])
            and unknown == 0
            and len(members) == len(string["module_ids"])
            and not (members & duplicate_id_set)
        )
        unknown_truth += unknown

    pairs = _pair_strings(predicted_members, truth_members)
    matched_predicted = {predicted_index for predicted_index, _ in pairs}
    matched_truth = {truth_index for _, truth_index in pairs}
    exact = sum(1 for predicted_index, truth_index in pairs
                if predicted_members[predicted_index] == truth_members[truth_index])
    clean_predicted_sets = Counter(
        frozenset(members) for members, clean in zip(predicted_members, predicted_clean) if clean
    )
    clean_truth_sets = Counter(
        frozenset(members) for members, clean in zip(truth_members, truth_clean) if clean
    )
    strict_matched = sum((clean_predicted_sets & clean_truth_sets).values())
    strict_precision = _ratio(strict_matched, len(predicted_strings))
    strict_recall = _ratio(strict_matched, len(truth_strings))
    edge_correct = sum(len(predicted_edges[predicted_index] & truth_edges[truth_index])
                       for predicted_index, truth_index in pairs)
    edge_predicted = sum(len(predicted_edges[predicted_index]) for predicted_index, _ in pairs)
    edge_truth = sum(len(truth_edges[truth_index]) for _, truth_index in pairs)

    connections = {row["string_id"]: row for row in predicted["connection_observations"]}
    field_counts = {name: {"correct": 0, "incorrect": 0, "missing": 0} for name in FIELDS}
    for predicted_index, truth_index in pairs:
        connection = connections.get(predicted_strings[predicted_index]["string_id"], {})
        truth_string = truth_strings[truth_index]
        for name in FIELDS:
            expected = truth_string.get(name)
            if expected is None:
                continue
            found = connection.get(name)
            if found is None:
                field_counts[name]["missing"] += 1
            elif found == expected:
                field_counts[name]["correct"] += 1
            else:
                field_counts[name]["incorrect"] += 1
    for counts in field_counts.values():
        counts["evaluated"] = counts["correct"] + counts["incorrect"] + counts["missing"]
        counts["accuracy"] = _ratio(counts["correct"], counts["evaluated"])

    predicted_by_truth = {truth_index: predicted_index for predicted_index, truth_index in pairs}
    full_fields = {
        name: {
            "annotated": 0,
            "truth_missing": 0,
            "truth_unresolved": 0,
            "confirmed": 0,
            "inferred": 0,
            "unresolved": 0,
            "missing": 0,
            "correct": 0,
            "incorrect": 0,
        }
        for name in FIELDS
    }
    for truth_index, truth_string in enumerate(truth_strings):
        predicted_index = predicted_by_truth.get(truth_index)
        connection = None
        if predicted_index is not None:
            connection = connections.get(predicted_strings[predicted_index]["string_id"])
        for name in FIELDS:
            counts = full_fields[name]
            if name not in truth_string:
                counts["truth_missing"] += 1
                continue
            expected = truth_string[name]
            if expected is None:
                counts["truth_unresolved"] += 1
                continue
            counts["annotated"] += 1
            if connection is None:
                counts["missing"] += 1
                continue
            status = connection.get(STATUS_FIELDS[name])
            value = connection.get(name)
            if status in ("confirmed", "inferred") and value is not None:
                counts[status] += 1
                if value == expected:
                    counts["correct"] += 1
                else:
                    counts["incorrect"] += 1
            elif status in ("confirmed", "inferred"):
                counts["missing"] += 1
            else:
                counts["unresolved"] += 1
    for counts in full_fields.values():
        counts["accuracy"] = _ratio(counts["correct"], counts["annotated"])

    unresolved = sum(1 for string in predicted_strings
                     if all(connections.get(string["string_id"], {}).get(name) is None for name in FIELDS))

    module_precision = _ratio(len(mapping), len(predicted_modules))
    module_recall = _ratio(len(mapping), len(truth_modules))
    string_precision = _ratio(exact, len(predicted_strings))
    string_recall = _ratio(exact, len(truth_strings))
    edge_precision = _ratio(edge_correct, edge_predicted)
    edge_recall = _ratio(edge_correct, edge_truth)
    full_edge_truth = sum(len(edges) for edges in truth_edges)
    full_edge_predicted = sum(len(edges) for edges in predicted_local_edges)
    full_edge_precision = _ratio(edge_correct, full_edge_predicted)
    full_edge_recall = _ratio(edge_correct, full_edge_truth)
    eligible = set()
    for i, clean in enumerate(truth_clean):
        if not clean or len(truth_edges[i]) != len(truth_members[i]) - 1:
            continue
        adjacency: dict[Any, set[Any]] = {m: set() for m in truth_members[i]}
        for first, second in truth_edges[i]:
            if first not in adjacency or second not in adjacency:
                break
            adjacency[first].add(second)
            adjacency[second].add(first)
        else:
            if any(len(neighbors) > 2 for neighbors in adjacency.values()):
                continue
            pending, visited = [next(iter(adjacency))], set()
            while pending:
                current = pending.pop()
                visited.add(current)
                pending.extend(adjacency[current] - visited)
            if len(visited) == len(adjacency):
                eligible.add(i)
    complete = 0
    for p, t in pairs:
        if (t not in eligible or not predicted_clean[p] or predicted_members[p] != truth_members[t]
                or predicted_edges[p] != truth_edges[t] or len(predicted_local_edges[p]) != len(truth_edges[t])):
            continue
        candidate = predicted_strings[p]
        if candidate.get("order_confirmed") is False:
            continue
        link = connections.get(candidate["string_id"], {})
        if all(link.get(STATUS_FIELDS[k]) in ("confirmed", "inferred")
               and link.get(k) == truth_strings[t][k] for k in FIELDS if truth_strings[t].get(k) is not None):
            complete += 1
    return {
        "modules": {
            "predicted": len(predicted_modules),
            "truth": len(truth_modules),
            "matched": len(mapping),
            "precision": module_precision,
            "recall": module_recall,
            "f1": _f1(module_precision, module_recall),
            "unmatched_predicted": sorted(set(predicted_centers) - set(mapping)),
            "unmatched_truth": sorted(truth_ids - set(mapping.values())),
            "duplicate_truth_ids": duplicate_ids,
            "unknown_predicted_member_refs": unknown_predicted,
            "unmapped_predicted_member_refs": unmapped_predicted,
            "unknown_truth_member_refs": unknown_truth,
        },
        "strings": {
            "predicted": len(predicted_strings),
            "truth": len(truth_strings),
            "matched": len(pairs),
            "member_exact": exact,
            "member_precision": string_precision,
            "member_recall": string_recall,
            "member_f1": _f1(string_precision, string_recall),
            "edge_correct": edge_correct,
            "edge_predicted": edge_predicted,
            "edge_truth": edge_truth,
            "edge_precision": edge_precision,
            "edge_recall": edge_recall,
            "edge_f1": _f1(edge_precision, edge_recall),
            "unmatched_predicted_ids": sorted(predicted_strings[index]["string_id"]
                                              for index in range(len(predicted_strings))
                                              if index not in matched_predicted),
            "unmatched_truth_ids": sorted(truth_strings[index]["id"]
                                          for index in range(len(truth_strings))
                                          if index not in matched_truth),
        },
        "fields": field_counts,
        "electrical": {
            "predicted_strings": len(predicted_strings),
            "unresolved_strings": unresolved,
            "unresolved_ratio": _ratio(unresolved, len(predicted_strings)),
        },
        "prediction_status": _prediction_status(predicted),
        "full_truth": {
            "strings": {
                "truth": len(truth_strings),
                "matched": len(pairs),
                "missing": len(truth_strings) - len(pairs),
                "recall": _ratio(len(pairs), len(truth_strings)),
                "strict_matched": strict_matched,
                "strict_precision": strict_precision,
                "strict_recall": strict_recall,
                "strict_f1": _f1(strict_precision, strict_recall),
            },
            "edges": {
                "truth": full_edge_truth,
                "predicted": full_edge_predicted,
                "correct": edge_correct,
                "precision": full_edge_precision,
                "recall": full_edge_recall,
                "f1": _f1(full_edge_precision, full_edge_recall),
            },
            "fields": full_fields,
        },
        "complete_strings": {"correct": complete, "eligible": len(eligible),
                             "ratio": complete / len(eligible) if eligible else None},
        "parameters": {
            "module_tolerance": module_tolerance,
            "module_mapping": "explicit" if module_map is not None else "geometry",
        },
    }


def _read_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def main(argv=None):
    parser = argparse.ArgumentParser(description="Score predicted topology against an independent benchmark.")
    parser.add_argument("predicted", help="published 2.0 directory or predicted topology.json")
    parser.add_argument("truth", help="independent benchmark JSON")
    parser.add_argument("--module-map", help="JSON object mapping predicted module ids to truth module ids")
    parser.add_argument("--tolerance", type=float, default=5.0,
                        help="maximum center distance for geometry matching (default: 5.0)")
    args = parser.parse_args(argv)
    path = Path(args.predicted)
    if path.is_dir():
        from pv_topology.contracts.bundle import read_delivery_directory
        predicted = read_delivery_directory(path).topology
    else:
        predicted = _read_json(path)
    truth = _read_json(args.truth)
    module_map = _read_json(args.module_map) if args.module_map else None
    report = evaluate_topology(predicted, truth, module_map=module_map, module_tolerance=args.tolerance)
    json.dump(report, sys.stdout, ensure_ascii=False, indent=2)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
