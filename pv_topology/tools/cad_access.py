"""Audit the printed grid independently of layer selection and nearest-row assignments."""
from typing import Any

from collections import Counter, defaultdict
from itertools import pairwise
import re
from unicodedata import normalize

from ezdxf import bbox
from ezdxf.disassemble import recursive_decompose
from shapely import LineString, STRtree, box

from pv_topology.extract.semantics import cad_access_header, cad_count, cad_mppt
from pv_topology.extract.semantics import header_field, is_sequence_header, resolve_profile, string_id_for


def _ink(layout, *, nested=False):
    # A slash, an outlined digit or an INSERT in a cell prevents a blank finding.
    for e in layout:
        kind = e.dxftype()
        if kind == "LINE":
            yield LineString([e.dxf.start, e.dxf.end])
        elif kind == "LWPOLYLINE" and len(e) > 1 and not e.has_arc:
            points = list(e.vertices_in_wcs())
            yield LineString(points + points[:1] if e.closed else points)
        elif kind == "INSERT":
            yield from _ink(recursive_decompose([e]), nested=True)
        elif nested or kind not in {"TEXT", "MTEXT", "VIEWPORT", "POINT"}:
            extent = bbox.extents([e], fast=True)
            if extent.has_data:
                yield box(extent.extmin.x, extent.extmin.y, extent.extmax.x, extent.extmax.y)


def _read_grid(header, words, horizontal, vertical, ink, semantics=None):
    semantics = resolve_profile(semantics)
    group, x, y, handle = header
    above = [(h, left, right) for h, left, right in horizontal if left < x < right and h < y]
    if not above:
        return
    top, left, right = max(above)
    eps = (right - left) * 1e-6
    dividers = sorted((xx, low) for xx, low, high in vertical
                      if left + eps < xx < right - eps and abs(high - top) <= eps)
    if len(dividers) != 4:
        return
    # A divider may extend below the bottom rule, never stop short of it.
    bottom = max(low for _, low in dividers)
    if not any(abs(z - bottom) <= eps and a <= left + eps and b >= right - eps for z, a, b in horizontal):
        return
    cuts = [left, *(xx for xx, _ in dividers), right]
    local = [(t, u, v, h) for t, u, v, h in words if left < u < right and bottom < v < top]

    def bands(col):
        middle = (cuts[col] + cuts[col + 1]) / 2
        return sorted({z for z, a, b in horizontal if a < middle < b and bottom - eps <= z <= top + eps},
                      reverse=True)

    def cells(col, high, low):
        return [(t, h) for t, u, v, h in local if cuts[col] < u < cuts[col + 1] and low < v < high]

    levels = bands(1)
    tracks = bands(2)
    count_levels = bands(4)
    if (len(levels) < 3 or len(tracks) < 3 or abs(levels[-1] - bottom) > eps
            or abs(tracks[-1] - bottom) > eps or abs(tracks[1] - levels[1]) > eps):
        return
    columns = [cells(i, top, levels[1]) for i in range(5)]
    if any(len(c) != 1 for c in columns):
        return
    names = [c[0][0] for c in columns]
    fields = ["sequence" if is_sequence_header(name, semantics) else header_field(name, semantics)
              for name in names]
    if fields != ["sequence", "string", "mppt", None, "count"]:
        return
    if len(count_levels) != len(levels) or any(
            not high > (a + b) / 2 > low
            for (high, low), (a, b) in zip(pairwise(levels), pairwise(count_levels))):
        return
    numbered: list[tuple[Any, Any, Any, Any, Any]] = []
    for seq, (high, low) in enumerate(pairwise(levels[1:]), 1):
        serial = cells(0, high, low)
        codes = cells(1, high, low)
        count_high, count_low = count_levels[seq:seq + 2]
        counts = cells(4, count_high, count_low)
        if len(serial) != 1 or serial[0][0] != str(seq) or len(codes) != len(counts) or len(codes) > 1:
            return
        if codes:
            count = cad_count(counts[0][0], semantics)
            string_id = string_id_for(codes[0][0], group, semantics)
            if count is None or string_id is None:
                return
            code, mark = codes[0]
            numbered.append((high, low, code, count, mark))
        else:
            for col, lo, hi in ((1, low, high), (4, count_low, count_high)):
                rect = box(cuts[col] + eps, lo + eps, cuts[col + 1] - eps, hi - eps)
                if len(ink.query(rect, predicate="intersects")):
                    return
            numbered.append((high, low, None, None, serial[0][1]))
    rows: list[Any] = []
    blanks: list[Any] = []
    for high, low in pairwise(tracks[1:]):
        group_rows = [r for r in numbered if r[0] <= high + eps and r[1] >= low - eps]
        inputs = [(cad_mppt(t, semantics), h) for t, h in cells(2, high, low)]
        if not group_rows or not inputs or not all(t for t, _ in inputs):
            return
        if any(r[2] for r in group_rows):
            if len(inputs) != 1:
                return
            rows.extend([t, count, inputs[0][0], mark, inputs[0][1]]
                        for _, _, t, count, mark in group_rows if t)
        else:
            blanks.extend(dict(mppt=t, handle=h, bbox=[cuts[1], low, right, high],
                               handles=[handle, h, *(r[4] for r in group_rows)]) for t, h in inputs)
    if len(rows) != sum(bool(r[2]) for r in numbered) or not rows:
        return
    notes = cells(3, levels[1], bottom)
    totals = [[int(m[1]), h] for t, h in notes if (m := re.match(r"([0-9]+)块[0-9.]+[Ww][Pp]组件", t))]
    return dict(group=group, header=handle, columns=names, column_handles=[c[0][1] for c in columns],
                rows=rows, slots=len(numbered), blanks=blanks, totals=totals)


def observe_grids(layout, semantics=None):
    semantics = resolve_profile(semantics)
    words, headers = [], []
    for e in layout.query("TEXT MTEXT"):
        raw = normalize("NFKC", e.plain_text()).strip()
        t = "".join(raw.split())
        p = e.ocs().to_wcs(e.get_placement()[1]) if e.dxftype() == "TEXT" else e.dxf.insert
        words.append((raw, p.x, p.y, e.dxf.handle))
        if m := (cad_access_header(raw, semantics) or cad_access_header(t, semantics)):
            headers.append((m[1], p.x, p.y, e.dxf.handle))
    if not headers:
        return {}
    horizontal, vertical = [], []
    for e in layout.query("LINE"):
        a, b = e.dxf.start, e.dxf.end
        if abs(a.y - b.y) < 1e-6 and a.x != b.x:
            horizontal.append((a.y, min(a.x, b.x), max(a.x, b.x)))
        if abs(a.x - b.x) < 1e-6 and a.y != b.y:
            vertical.append((a.x, min(a.y, b.y), max(a.y, b.y)))
    ink = STRtree(list(_ink(layout)))
    return {h[-1]: grid for h in headers
            if (grid := _read_grid(h, words, horizontal, vertical, ink, semantics))}


def verified_grids(observed, access_rows, issues):
    """Compare row handles and MPPT cell boundaries before accepting a blank-cell observation."""
    groups = defaultdict(list)
    for row in access_rows:
        ref = row.get("block_source_ref") or {}
        if "layout" in ref and len(ref.get("entity_handles", [])) == 1:
            groups[ref["unit_id"], ref["entity_handles"][0]].append(row)
    proofs = []
    for (unit, handle), rows in groups.items():
        table = observed[unit].get("cad_grids", {}).get(handle)
        if not table or any(r.get("corrected") for r in rows):
            continue
        if not all(r["inverter_id"] == table["group"] for r in rows):
            continue
        ref = rows[0]["block_source_ref"]
        selected = Counter((r["string_id"], r["count"], r["mppt"],
                            *(r.get("label_source_ref") or {}).get("entity_handles", []),
                            *(r.get("mppt_source_ref") or {}).get("entity_handles", []))
                           for r in rows if r.get("string_id"))
        printed = Counter(map(tuple, table["rows"]))
        if selected != printed or table["slots"] != len(rows):
            issues.append(dict(type="original_access_conflict", field="mppt", source_ref=ref,
                               description="原表的串号、块数或 MPPT 合并单元格与提取行不一致。"))
            continue
        total = sum(row[1] for row in table["rows"])
        if any(n != total for n, _ in table["totals"]):
            issues.append(dict(type="original_access_conflict", field="count", source_ref=ref,
                               description="逆变器汇总块数与原表逐串块数之和不一致。"))
            continue
        proofs.append(dict(unit_id=unit, header=handle, group=table["group"], rows=len(table["rows"]),
                           modules=total, slots=table["slots"], blanks=table["blanks"],
                           column_handles=table["column_handles"], totals=table["totals"]))
    return proofs


def assigned_grids(grids, topology, access_rows):
    """A missing string in one table cannot create terminal columns in other tables."""
    rows = defaultdict(list)
    for r in access_rows:
        ref = r.get("block_source_ref") or {}
        if r.get("string_id") and "layout" in ref and len(ref.get("entity_handles", [])) == 1:
            rows[ref["unit_id"], ref["entity_handles"][0]].append(r)
    strings = {s["string_uid"]: s for s in topology["strings"] if s["label_binding_status"] == "supported"
               and s["membership_reverse_status"] == "supported"}
    confirmed = defaultdict(list)
    for r in topology["connection_observations"]:
        ref = r.get("inverter_source_ref") or {}
        s = strings.get(r["string_uid"])
        if (not s or r["inverter_basis"] != "access_table" or r["mppt_basis"] != "access_table"
                or r["inverter_status"] != "confirmed" or r["mppt_status"] != "confirmed"
                or len(ref.get("entity_handles", [])) != 1):
            continue
        key = ref["unit_id"], ref["entity_handles"][0]
        code = s.get("original_code", s["string_id"])
        confirmed[key, code, s["module_count"], r["inverter_id"], r["mppt"]].append(s["string_uid"])
    frequency = Counter(g["group"] for g in grids)
    result = []
    for grid in grids:
        key = grid["unit_id"], grid["header"]
        matches = [confirmed[key, r["string_id"], r["count"], r["inverter_id"], r["mppt"]] for r in rows[key]]
        bound = {items[0] for items in matches if len(items) == 1}
        complete = len(bound) == len(matches) == grid["rows"] and frequency[grid["group"]] == 1
        result.append(dict(grid, bound_strings=sorted(bound), blanks=grid["blanks"] if complete else []))
    return result
