"""Locate a printed inverter / string key without excluding a real copy of its example."""

from collections import defaultdict
import re

from shapely import box


COMPOUND_CODE = re.compile(r"((?P<group>N[0-9]+)ZC[0-9]+)(?:\((?P<count>[0-9]+)\))?")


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
        if not COMPOUND_CODE.fullmatch("".join(w["text"] for w in row)):
            continue
        bounds = [op(w["bbox_pt"][j] for w in row) for j, op in enumerate((min, min, max, max))]
        x, y = box(*bounds).centroid.coords[0]
        if (title.centroid.y < y < first.bounds[1] and first.centroid.x < x < first.bounds[2] + 6 * h
                and .7 * h < bounds[3] - bounds[1] < 1.3 * h):
            examples.append(bounds)
    if len(examples) == 1:
        example, = examples
        return dict(example=example, inverter=list(first.bounds), string=list(second.bounds),
                    bbox=list(title.union(first).union(second).union(box(*example)).bounds))
