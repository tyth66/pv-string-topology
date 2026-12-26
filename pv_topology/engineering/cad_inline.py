"""Read framed CAD arrays labelled with inverter, MPPT, string and module count."""
from collections import defaultdict
from dataclasses import dataclass, field
from math import dist
import re
from unicodedata import normalize

from shapely import LineString, Polygon, STRtree, box

from .array_membership import forced_owners


LABEL = re.compile(
    r"(?P<code>(?P<inverter>[A-Z0-9]+)-(?P<mppt>MPPT0*[1-9]\d*)-0*[1-9]\d*)\s*\(\s*(?P<count>[1-9]\d*)\s*\)",
    re.I,
)
_TITLE = re.compile(r"(?:组件.*串线|组串(?:接线|平面布置))图$")
_REFERENCE = re.compile(r"(?:线缆|电缆|桥架).*平面图$")


@dataclass
class Sheet:
    bounds: list
    title: str
    handle: str
    labels: dict
    wires: dict
    modules: list
    copies: list = field(default_factory=list)
    legends: list = field(default_factory=list)


def _inside(bounds, other):
    return (bounds[0] <= other[0] and bounds[1] <= other[1]
            and bounds[2] >= other[2] and bounds[3] >= other[3])


def _read_sheet(border, title, labels, wires, rectangles):
    bounds = border["bbox"]
    local = {a["code"]: a for a in labels}
    if len(local) != len(labels) or len(labels) < 2:
        return
    paths = [p for p in wires if _inside(bounds, p["bbox"])]
    if len(paths) != len(labels):
        return
    cables = [LineString(p["points"]) for p in paths]
    tree = STRtree(cables)
    paired = {}
    for label in labels:
        center = box(*label["bbox"]).centroid
        height = label["height"]
        near = sorted((center.distance(cables[i]), i) for i in tree.query(
            center, predicate="dwithin", distance=3 * height))
        if (not near or near[0][0] > 2 * height
                or len(near) > 1 and near[1][0] <= near[0][0] + max(.2 * height, .2 * near[0][0])):
            return
        paired[label["code"]] = paths[near[0][1]]
    if len({p["occurrence_id"] for p in paired.values()}) != len(paths):
        return
    expected = sum(a["count"] for a in labels)
    templates = defaultdict(list)
    for p in rectangles:
        if _inside(bounds, p["bbox"]):
            x, y, u, v = p["bbox"]
            templates[p["layer"], round(u-x, 4), round(v-y, 4)].append(p)
    groups = [group for group in templates.values() if len(group) == expected
              and all(Polygon(p["points"]).equals(box(*p["bbox"])) for p in group)]
    if len(groups) == 1:
        return Sheet(bounds, title, border["occurrence_id"], local, paired, groups[0])


def _matches(sheet, other):
    if sheet.labels.keys() != other.labels.keys():
        return False
    first = next(iter(sheet.wires))
    x, y = sheet.wires[first]["points"][0]
    u, v = other.wires[first]["points"][0]
    dx, dy = u-x, v-y
    # Check a single translation for every vertex and every cell in the sheet.
    for code, wire in sheet.wires.items():
        a, b = wire["points"], other.wires[code]["points"]
        label, copy = sheet.labels[code], other.labels[code]
        x, y = label["points"][0]
        if (label["count"] != copy["count"] or len(a) != len(b)
                or dist((x+dx, y+dy), copy["points"][0]) > 2 * min(label["height"], copy["height"])
                or any(dist((x+dx, y+dy), q) > .001 for (x, y), q in zip(a, b))):
            return False
    cells = sorted(tuple(c+d for c, d in zip(m["bbox"], (dx, dy, dx, dy))) for m in sheet.modules)
    targets = sorted(m["bbox"] for m in other.modules)
    return all(dist(a, b) <= .001 for a, b in zip(cells, targets, strict=True))


def read_sheets(primitives):
    """Select the wiring title only after every redundant view is accounted for."""
    labels = []
    titles = []
    for p in primitives:
        if "text" not in p:
            continue
        text = normalize("NFKC", p["text"]).strip()
        if match := LABEL.fullmatch(text):
            labels.append(dict(p, code=match["code"], inverter=match["inverter"],
                               mppt=match["mppt"], count=int(match["count"])))
        elif len(text) <= 50 and (_TITLE.search(text) or _REFERENCE.search(text)):
            titles.append((p["bbox"], text))
    layers = {a["layer"] for a in labels}
    if not titles or len(layers) != 1:
        return []
    wires = [p for p in primitives if p["layer"] in layers and p["entity_type"] == "LWPOLYLINE"
             and not p["closed"] and len(p["points"]) >= 2]
    if len(wires) != len(labels):
        return []
    rectangles = [p for p in primitives if p["closed"] and len(p["points"]) in (4, 5)
                  and p["entity_type"] in {"LWPOLYLINE", "POLYLINE"}]
    frames = {}
    for location, title in titles:
        borders = [p for p in rectangles if _inside(p["bbox"], location)]
        for border in sorted(borders, key=lambda p: box(*p["bbox"]).area):
            inside = [a for a in labels if _inside(border["bbox"], a["bbox"])]
            if not inside:
                continue
            sheet = _read_sheet(border, title, inside, wires, rectangles)
            if not sheet or sheet.handle in frames:
                return []
            frames[sheet.handle] = sheet
            break
    selected = [s for s in frames.values() if _TITLE.search(s.title)]
    codes = [code for s in selected for code in s.labels]
    accounted = [a["occurrence_id"] for s in frames.values() for a in s.labels.values()]
    if (len(set(codes)) != len(codes) or len(accounted) != len(labels)
            or len(set(accounted)) != len(labels)):
        return []
    for sheet in frames.values():
        if _REFERENCE.search(sheet.title):
            originals = [s for s in selected if _matches(s, sheet)]
            if len(originals) != 1:
                return []
            originals[0].copies.append(sheet)
    notes = [p for p in primitives if re.search(r"表示[^。\n]*光伏组件", p.get("text", ""))]
    for sheet in selected:
        for note in notes:
            totals = re.findall(r"光伏组件\s*([1-9]\d*)\s*块", note["text"])
            if not _inside(sheet.bounds, note["bbox"]) or totals != [str(len(sheet.modules))]:
                continue
            symbols = [p for p in rectangles if p["layer"] == sheet.modules[0]["layer"]
                       and not p["block_path"] and _inside(note["bbox"], p["bbox"])]
            if len(symbols) == 1 and symbols[0] not in sheet.modules:
                sheet.legends.append(dict(handle=symbols[0]["handle"], note=note["handle"]))
    return selected


def schematic_frames(primitives, sheets):
    """Locate separately framed electrical schematics through the native title block."""
    texts = [p for p in primitives if "text" in p]
    drawings = [box(*frame.bounds) for s in sheets for frame in [s, *s.copies]]
    titles = [p for p in texts if re.search(r"(?:示意图|原理图|大样图)$|电气一次主接线图", p["text"].strip())]
    borders = [p for p in primitives if p["entity_type"] == "LWPOLYLINE" and p["closed"]
               and len(p["points"]) in (4, 5)]
    for header in texts:
        if "".join(header["text"].split()) != "图纸名称":
            continue
        x, y = header["points"][0]
        h = header["height"]
        nearby = [p for p in titles if abs(p["points"][0][0] - x) < h and 0 < y - p["points"][0][1] < 6*h]
        if len(nearby) != 1:
            continue
        title = nearby[0]
        frames = [p for p in borders if _inside(p["bbox"], title["bbox"]) and _inside(p["bbox"], header["bbox"])
                  and Polygon(p["points"]).hausdorff_distance(box(*p["bbox"])) <= 1e-6]
        if not frames:
            continue
        border = min(frames, key=lambda p: box(*p["bbox"]).area)
        if any(b.intersects(box(*border["bbox"])) for b in drawings):
            continue
        yield dict(bbox=border["bbox"], title=title["text"],
                   handles=[p["occurrence_id"] for p in (border, header, title)])


def membership(sheet):
    """Only drawn interior crossings are eligible. Resolve shared leads by forced counts."""
    polygons = [Polygon(p["points"]) for p in sheet.modules]
    tree = STRtree(polygons)
    cells = defaultdict(set)
    for code, wire in sheet.wires.items():
        line = LineString(wire["points"])
        for i in tree.query(line, predicate="intersects"):
            if line.relate_pattern(polygons[i], "1********"):
                cells[i].add(code)
    if len(cells) != len(polygons):
        return
    quotas = {code: label["count"] for code, label in sheet.labels.items()}
    owners = forced_owners(cells, quotas)
    if owners:
        members = defaultdict(list)
        for i, code in owners.items():
            members[code].append(sheet.modules[i])
        return members


def only_sheet_numbers(primitives, labels):
    """A sheet index, title block or parts schedule can also contain dash-separated codes."""
    headers = defaultdict(list)
    for p in primitives:
        if "text" in p:
            headers["".join(p["text"].split())].append(p["points"][0])
    directory = []
    for x, y in headers["图号"]:
        column = sorted((a for a in labels if a.anchor[1] < y and abs(a.anchor[0]-x) <= 3*a.height),
                        key=lambda a: -a.anchor[1])
        if not column:
            continue
        h = column[0].height
        if not any(0 < u-x < 30*h and abs(v-y) < .6*h for u, v in headers["图名"]):
            continue
        previous = y
        for row in column:
            if previous - row.anchor[1] > 5*h:
                break
            directory.append(row)
            previous = row.anchor[1]

    for label in labels:
        if label.count or not label.height:
            return False
        x, y = label.anchor
        h = label.height
        if label in directory or any(0 < x-u <= 6*h and abs(v-y) < .6*h for u, v in headers["图号"]):
            continue
        if any(abs(u-x) <= 3*h and 0 < v-y < 12*h
               and any(0 < u-i < 20*h and abs(j-v) < .6*h for i, j in headers["名称"])
               and any(0 < i-u < 20*h and abs(j-v) < .6*h for i, j in headers["数量"])
               for u, v in headers["型号规格"]):
            continue
        return False
    return True
