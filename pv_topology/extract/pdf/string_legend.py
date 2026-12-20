"""Locate a printed inverter / string key without excluding a real copy of its example."""

from collections import defaultdict
import re

from shapely import box


COMPOUND_CODE = re.compile(r"((?P<group>N[0-9]+)ZC[0-9]+)(?:\((?P<count>[0-9]+)\))?")
_EXAMPLE = re.compile(r"([A-Z]+)[0-9]+([A-Z]+)[0-9]+(?:\([0-9]+\))?")


def string_legend(words):
    headings = [w for w in words if w["text"].rstrip(":：") == "图例"]
    inv = [w for w in words if w["text"].endswith("逆变器编号")]
    string = [w for w in words if w["text"] == "组串编号"]
    if len(headings) != 1 or len(inv) != 1 or len(string) != 1:
        return
    title, first, second = (box(*w[0]["bbox_pt"]) for w in (headings, inv, string))
    h = first.bounds[3] - first.bounds[1]
    if (not title.centroid.y < first.centroid.y < second.centroid.y < title.centroid.y + 9 * h
            or any(abs(t.bounds[0] - title.bounds[0]) > h for t in (first, second))):
        return
    lines = defaultdict(list)
    for word in words:
        lines[tuple(word["line"])].append(word)
    examples = []
    for row in lines.values():
        if not (match := _EXAMPLE.fullmatch("".join(w["text"] for w in row))):
            continue
        bounds = [op(w["bbox_pt"][j] for w in row) for j, op in enumerate((min, min, max, max))]
        x, y = box(*bounds).centroid.coords[0]
        if (title.centroid.y < y < first.bounds[1] and first.centroid.x < x < first.bounds[2] + 6 * h
                and .7 * h < bounds[3] - bounds[1] < 1.3 * h):
            pattern = rf"((?P<group>{match[1]}[0-9]+){match[2]}[0-9]+)(?:\((?P<count>[0-9]+)\))?"
            examples.append((bounds, pattern))
    if len(examples) == 1:
        (example, pattern), = examples
        return dict(example=example, id_pattern=pattern, inverter=list(first.bounds), string=list(second.bounds),
                    bbox=list(title.union(first).union(second).union(box(*example)).bounds))


def legend_leaders(legend, words, paths):
    """Follow both underlines back to their respective numbered fields in the printed example."""
    sample = box(*legend["example"])
    parts = [w for w in words if sample.covers(box(*w["bbox_pt"]).centroid)]
    match = re.fullmatch(legend["id_pattern"], "".join(w["text"] for w in parts))
    if not match or len(parts) < 2 or parts[0]["text"] != match["group"] or (
            parts[0]["text"] + parts[1]["text"] != match[1]):
        return
    strokes = [p for p in paths if p["type"] == "s" and len(p["items"]) == 2
               and all(i[0] == "l" for i in p["items"])]
    leaders = []
    for role, word in zip(("inverter", "string"), parts):
        left, top, right, base = word["bbox_pt"]
        x, y, u, v = legend[role]
        h = v - y
        candidates = []
        for stroke in strokes:
            (_, a, b), (_, c, d) = stroke["items"]
            if b != c:
                continue
            if a[1] > d[1]:
                a, d = d, a
            if (left < a[0] < right and base - .25 * h <= a[1] <= base + .5 * h
                    and abs(a[0] - b[0]) < .1 * h and abs(b[1] - d[1]) < .1 * h
                    and d[0] <= x + h / 2 and b[0] >= u - h / 2 and v - .1 * h <= d[1] <= v + .5 * h):
                candidates.append(stroke)
        if len(candidates) != 1:
            return
        leaders.append(candidates[0])
    bounds = [legend["bbox"], *(s["bbox_pt"] for s in leaders)]
    return dict(seqnos=[s["seqno"] for s in leaders],
                bbox=[op(b[i] for b in bounds) for i, op in enumerate((min, min, max, max))])
