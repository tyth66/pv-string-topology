"""Score a frozen, labelled, single-frame holdout without reassigning swapped strings."""
from collections import Counter, defaultdict
import re

from pv_topology.contracts.snapshot import series_edges


def _number(value):
    token = re.fullmatch(r"(?:MPPT|DC|PV)?[-_ ]*0*(\d+)", value or "", re.I)
    return int(token[1]) if token else value


def score_engineering(topology, truth):
    labels = {s["uid"]: s["code"] for s in topology["strings"]}
    by_label = defaultdict(list)
    for series in topology["relations"]["series"]:
        by_label[labels[series["string_uid"]]].append(series)
    if len({m["geometry"]["coordinate_frame_uid"] for m in topology["modules"]}) > 1:
        raise ValueError("A multi-frame holdout needs explicit frame alignment")
    centers = {m["uid"]: tuple(sum(axis)/len(axis) for axis in zip(*m["geometry"]["polygon"]))
               for m in topology["modules"]}
    devices = {d["uid"]: d["original_code"] for level in ("inverters", "mppts", "terminals")
               for d in topology[level]}
    links = {c["string_uid"]: c for c in topology["relations"]["string_connections"]}
    counts: Counter = Counter()
    source_status: Counter = Counter()
    by_string: dict[str, dict] = {}

    def score(name, status):
        counts[status] += 1
        by_string[code][name] = status

    for code, expected in truth["strings"].items():
        by_string[code] = {}
        series = by_label[code][0] if len(by_label[code]) == 1 else {}
        points = list(map(tuple, expected["ordered_centers"]))
        if len(set(points)) != len(points):
            raise ValueError("Duplicate holdout module centre")
        link = links.get(series["string_uid"], {}) if series else {}
        fields = ("membership", "order", "mppt", "terminal", "connection_order", "inverter")
        for field in fields:
            if field not in ("membership", "order") and field not in expected:
                continue
            source = series if field in ("membership", "order") else link
            item = (source or {}).get(field)
            source_status[source.get("source_checks", {}).get(field, "not_checked" if item else "missing")] += 1
            ambiguous = field in expected.get("ambiguous", [])
            if not item:
                score(field, "missing")
            elif item["status"] != "confirmed":
                score(field, "reasonable_gap" if ambiguous else "solvable_gap")
            elif ambiguous:
                score(field, "false_confirmation")
            else:
                if field == "membership":
                    members = Counter(centers[m] for m in series["module_uids"])
                    counts["correct_members"] += sum((members & Counter(points)).values())
                    correct = members == Counter(points)
                elif field == "order":
                    edges = [(centers[a], centers[b]) for a, b in series_edges(series)]
                    counts["correct_directed_edges"] += len(set(edges) & set(zip(points, points[1:])))
                    correct = [centers[m] for m in series["ordered_module_uids"]] == points
                elif field == "connection_order":
                    correct = item["value"] == expected[field]
                else:
                    actual = devices[item["target_uid"]]
                    correct = (actual if field == "inverter" else _number(actual)) == expected[field]
                score(field, "correct" if correct else "false_confirmation")
    counts["unmatched_strings"] = sum(len(rows) for label, rows in by_label.items()
                                       if len(rows) > 1 or label not in truth["strings"])
    total = sum(map(len, by_string.values()))
    decisions = counts["correct"] + counts["false_confirmation"]
    return dict(category=truth.get("category", "answerable"), counts=dict(counts), by_string=by_string,
                required=total, confirmed=decisions, source_status=dict(source_status),
                false_confirmation_rate=counts["false_confirmation"]/decisions if decisions else None)
