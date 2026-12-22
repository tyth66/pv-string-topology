"""Distinguish CAD drawing views from additional strings in the same layout."""

from typing import Any
from collections import Counter, defaultdict
import re
from unicodedata import normalize

from pv_topology.contracts.geometry import bbox_iou


REFERENCE_TITLES = ("组件平面布置图", "清洗管道平面布置", "清洗系统布置图", "电缆路径图")


def paper_view(layout):
    """A viewport references model entities. Any independent detail needs its own classification."""
    ports = [e for e in layout if e.dxftype() == "VIEWPORT"]
    if not ports:
        return
    clips = {e.dxf.get("clipping_boundary_handle") for e in ports}
    content = [e for e in layout if e.dxftype() != "VIEWPORT" and e.dxf.handle not in clips]
    ref = dict(viewports=[e.dxf.handle for e in ports])
    if not content:
        return ref
    blocks = [e for e in content if e.dxftype() == "INSERT"]
    if len(blocks) != 1 or any(e.dxftype() not in {"TEXT", "MTEXT", "INSERT"} for e in content):
        return
    from ezdxf.disassemble import recursive_decompose

    words = []
    borders = 0
    for e in recursive_decompose(content):
        if e.dxftype() in {"TEXT", "MTEXT", "ATTRIB"}:
            text = "".join(normalize("NFKC", e.plain_text()).split())
            if re.search(r"组串|串接|接线|逆变器|MPPT|\d+-\d+\(\d+\)|\d+PV\d+", text, re.I):
                return
            words.append(text)
        elif e.dxftype() == "LWPOLYLINE":
            if e.closed and len(e) in (4, 5):
                if "图框" not in e.dxf.layer:
                    return
                borders += 1
        elif e.dxftype() not in {"LINE", "HATCH"}:
            return
    names = [text for text in words if text.endswith(REFERENCE_TITLES)]
    if borders and len(names) == 1 and {"设计", "阶段", "工程"} <= set(words):
        return dict(ref, title=names[0], title_block=blocks[0].dxf.handle)


def repeated_arrays(frames, wiring, rectangles, template, titles, occurrences, auxiliary_titles):
    """Require the entire module grid to agree after translation, including individual orientations."""
    def inside(p, bounds):
        return bounds[0] <= p[0] <= bounds[2] and bounds[1] <= p[1] <= bounds[3]

    def grid(frame):
        bounds = frame["bbox"]
        boxes = [b for b in modules if inside((b[0], b[1]), bounds) and inside((b[2], b[3]), bounds)]
        if not boxes or len(boxes) != frame["component_like"]:
            return
        left, bottom = min(b[0] for b in boxes), min(b[1] for b in boxes)
        step = template[1] * 1e-4
        return Counter(tuple(round((v - offset) / step) for v, offset in zip(b, (left, bottom, left, bottom)))
                       for b in boxes)

    modules = [r["bbox"] for r in rectangles if (r["layer"], r["short"], r["long"]) == template]
    targets = [(f, grid(f)) for f in wiring if f.get("title_hints") and f["label_count"]]
    found: list[Any] = []
    for frame in frames:
        bounds = frame["bbox"]
        if any(bbox_iou(bounds, r["bbox"]) for r in [*wiring, *found]):
            continue
        hints = [t for p, t in titles if inside(p, bounds)]
        if not hints or not all(any(token in t for token in auxiliary_titles) for t in hints):
            continue
        if any(inside(hit["anchor_xy"], bounds) for hits in occurrences.values() for hit in hits):
            continue
        cells = grid(frame)
        matches = [f for f, pattern in targets if cells and pattern == cells]
        if len(matches) == 1:
            found.append(dict(bbox=bounds, handle=frame["handle"], title=hints[0],
                              wiring_handle=matches[0]["handle"], matched_modules=frame["component_like"]))
    return found


def _register(source, view, tolerance, *, shift=None):
    """Find a unique rigid correspondence. Every observed corner must coincide."""
    from shapely import Point, STRtree

    def centers(cells):
        return [sum(p) / 4 for p in cells.values()]

    a, b = centers(source), centers(view)
    if not a or not b or len(b) > len(a):
        return
    if shift is not None:
        transforms = [(1 + 0j, shift)]
    elif len(a) == len(b) and len(a) > 1:
        ca, cb = sum(a) / len(a), sum(b) / len(b)
        far = max(a, key=lambda p: abs(p - ca)) - ca
        if abs(far) <= tolerance:
            return
        transforms = []
        for p in b:
            if abs(abs(p - cb) - abs(far)) <= tolerance:
                rot = (p - cb) / far
                rot /= abs(rot)
                transforms.append((rot, cb - ca * rot))
    else:
        return
    tree = STRtree([Point(p.real, p.imag) for p in a])
    keys = list(source)
    matches = []
    for rot, delta in transforms:
        target = [(p - delta) / rot for p in b]
        nearest = tree.nearest([Point(p.real, p.imag) for p in target])
        if len(set(nearest)) != len(view) or any(abs(a[i] - p) > tolerance for i, p in zip(nearest, target)):
            continue
        pairs = {key: keys[i] for key, i in zip(view, nearest)}
        if all(all(sum(abs(x * rot + delta - y) <= tolerance for x in source[ref]) == 1 for y in view[key])
               for key, ref in pairs.items()):
            matches.append((pairs, rot, delta))
    if len(matches) == 1:
        return matches[0]


def viewport_arrays(doc, rectangles, template, wiring, previous, titles, occurrences):
    """Trace titled paper views back to the model and check their equipment-anchored copies."""
    targets = [r for r in wiring if r.get("title_hints") and r["label_count"]]
    if not targets:
        return []
    ports = []
    for sheet in doc.layouts:
        if sheet.is_modelspace:
            continue
        ref = paper_view(sheet)
        if not ref or "title" not in ref:
            continue
        for port in sheet.query("VIEWPORT"):
            if (port.dxf.id > 1 and port.dxf.status > 0 and port.dxf.height > 0
                    and port.dxf.view_direction_vector.isclose((0, 0, 1))):
                ports.append((port.dxf.handle, ref["title"], list(port.get_modelspace_limits())))
    if not ports:
        return []
    modules = [r for r in rectangles if (r["layer"], r["short"], r["long"]) == template]
    tol = template[1] * 1e-5
    anchors = defaultdict(list)
    for e in doc.modelspace().query("TEXT MTEXT"):
        text = "".join(normalize("NFKC", e.plain_text()).split())
        if re.fullmatch(r"\d*(?:NB|INV)\d+:\d+(?:\.\d+)?kW", text, re.I):
            anchors[text].append((e.dxf.handle, complex(e.dxf.insert.x, e.dxf.insert.y)))

    def inside(p, b):
        return b[0] <= p.real <= b[2] and b[1] <= p.imag <= b[3]

    def cells(bounds):
        return {r["handle"]: tuple(complex(p.x, p.y) for p in
                                  list(doc.entitydb[r["handle"]].vertices_in_wcs())[:4]) for r in modules
                if inside(complex(*r["bbox"][:2]), bounds) and inside(complex(*r["bbox"][2:]), bounds)}

    def separate(bounds, title):
        return (not any(bbox_iou(bounds, r["bbox"]) for r in [*wiring, *previous, *result])
                and not any(inside(complex(*h["anchor_xy"]), bounds) for hits in occurrences.values() for h in hits)
                and not any(t != title and inside(complex(*p), bounds) for p, t in titles))

    result = []
    for handle, title, bounds in ports:
        if not separate(bounds, title):
            continue
        view = cells(bounds)
        matches = [(f, reg) for f in targets if len(view) == f["component_like"]
                   and (reg := _register(cells(f["bbox"]), view, tol))]
        if len(matches) != 1:
            continue
        frame, (pairs, rot, delta) = matches[0]
        proof = dict(title=title, wiring_handle=frame["handle"], viewport=handle,
                     rotation=[rot.real, rot.imag], translation=[delta.real, delta.imag])
        result.append(dict(proof, bbox=bounds, matched_modules=len(view)))
        local = [(text, h, p) for text, hits in anchors.items() for h, p in hits if inside(p, bounds)]
        if len({t for t, _, _ in local}) < 2 or len({t for t, _, _ in local}) != len(local):
            continue
        first, _, base = local[0]
        for _, q in anchors[first]:
            shift = q - base
            moved = [v + d for v, d in zip(bounds, [shift.real, shift.imag] * 2)]
            if not separate(moved, title) or not any(t == title and inside(complex(*p), moved) for p, t in titles):
                continue
            marks = [(t, h, p) for t, hits in anchors.items() for h, p in hits if inside(p, moved)]
            if len(marks) != len(local) or not all(
                    t == u and abs(p + shift - q) <= tol for (t, _, p), (u, _, q) in zip(local, marks)):
                continue
            subset = cells(moved)
            registered = _register(view, subset, tol, shift=shift)
            if registered:
                missing = view.keys() - set(registered[0].values())
                result.append(dict(proof, bbox=moved, matched_modules=len(subset),
                                   translation=[delta.real + shift.real, delta.imag + shift.imag],
                                   anchor_handles=[[h, k] for (_, h, _), (_, k, _) in zip(local, marks)],
                                   absent_wiring_handles=sorted(pairs[h] for h in missing)))
    return result
