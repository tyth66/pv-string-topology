"""Source evidence for non-string passages found in CAD drawings."""

from typing import Any
from collections import defaultdict
from unicodedata import normalize

from shapely import Point, STRtree, box


def mark_cad_paths(layout, rectangles, polylines, routes):
    """Retain original entity handles. The station check decides whether a passage can be excluded."""
    captions = []
    for entity in layout.query("TEXT MTEXT"):
        text = "".join(normalize("NFKC", entity.plain_text()).split())
        if text in {"A", "V", "控制器", "米"} or any(t in text for t in ("炮楼", "楼梯间", "接入点示意图")):
            captions.append((text, entity.dxf.handle, Point(entity.dxf.insert.x, entity.dxf.insert.y)))
    tree = STRtree([point for _, _, point in captions])
    frames = [(box(*r["bbox"]), r["handle"]) for r in rectangles
              if any("接入点示意图" in text and box(*r["bbox"]).covers(p) for text, _, p in captions)]
    by_bounds = defaultdict(list)
    for r in rectangles:
        by_bounds[r["bbox"]].append(r)
    for route in routes:
        outlines = [by_bounds[tuple(b)] for b in route["outlines"]]
        if any(len(group) != 1 for group in outlines):
            continue
        cells = [group[0] for group in outlines]
        paths = polylines.get(tuple(route["axis"]), [])
        if len(paths) == 1:
            layer, handle, color = paths[0]
            route["cad_cable"] = dict(layer=layer, handle=handle, color=color,
                                      outlines=[c["handle"] for c in cells])
            for token in ("桥架", "接地", "清洗", "给水", "自来水"):
                if token in layer and not any(t in layer for t in ("组串", "串接", "电缆")):
                    route["cad_reference"] = dict(layer=layer, handle=handle, token=token)
                    break
        evidence = []
        for cell in cells:
            words = {captions[i][0]: captions[i][1] for i in tree.query(box(*cell["bbox"]), predicate="covers")}
            building = next((t for t in words if "炮楼" in t or "楼梯间" in t), None)
            if not building or "高" not in building or "米" not in words:
                break
            evidence.extend([cell["handle"], words[building], words["米"]])
        else:
            route["cad_auxiliary"] = dict(kind="roof_structure", handles=evidence)
            continue
        if len(cells) != 2 or len(paths) != 1 or not all(c["layer"] == paths[0][0] for c in cells):
            continue
        rect = box(*route["bbox"])
        for frame, frame_handle in frames:
            if not frame.covers(rect):
                continue
            nearby = rect.buffer(max(c["long"] for c in cells) * 6)
            marks = {captions[i][0]: captions[i][1] for i in tree.query(nearby, predicate="covers")}
            if {"A", "V", "控制器"} <= marks.keys():
                route["cad_auxiliary"] = dict(kind="metering_circuit",
                                              handles=[frame_handle, paths[0][1], *(c["handle"] for c in cells),
                                                       *(marks[t] for t in ("A", "V", "控制器"))])
                break


def cad_auxiliary_locations(routes, matched, labels, unit, modules):
    """Do not retire any location intersecting a measured module, a label or a competing passage."""
    signals = unit["signals"]
    frames = {f["handle"]: f for f in signals.get("wiring_frames", []) if "handle" in f}
    views = []
    for reference in signals.get("repeated_arrays", []):
        original = box(*frames[reference["wiring_handle"]]["bbox"])
        if sum(original.covers(box(*r)) for _, r in modules) == reference["matched_modules"]:
            views.append((box(*reference["bbox"]), reference["title"]))
    schematics = {}
    locations: dict[Any, Any] = {}
    for route, (sequence, bounds) in zip(routes, matched, strict=True):
        key = tuple(bounds)
        kind = route.get("cad_auxiliary", {}).get("kind")
        if detail := route.get("schematic_frame"):
            frame_key = tuple(detail["bbox"])
            if frame_key not in schematics:
                area = box(*frame_key)
                schematics[frame_key] = bool(frames) and not len(labels.query(area)) and not any(
                    area.intersects(box(*r)) for _, r in modules)
            if schematics[frame_key]:
                kind = "labelled_schematic"
        if mark := route.get("cad_reference"):
            for frame, title in views:
                if (mark["token"] in title or mark["token"] in ("给水", "自来水") and "清洗" in title
                    ) and frame.covers(box(*bounds)) and frame.covers(box(*route["bbox"])):
                    kind = "repeated_array_utility"
        if not kind or any(sequence) or locations.get(key, kind) != kind or len(labels.query(box(*bounds))):
            locations[key] = None
        else:
            locations[key] = kind
    return {key: kind for key, kind in locations.items() if kind}
