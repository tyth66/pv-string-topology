"""Corroborate native CAD inverter tags, printed string configurations and single-line capacities."""

from typing import Any
from collections import Counter, defaultdict
from decimal import Decimal
import re
from unicodedata import normalize

from ezdxf import bbox
from shapely import LineString, Point, STRtree, box
from shapely.ops import polygonize


def _design(text):
    count = re.search(r"组件数量:(\d+)(?:组)?串:(\d+(?:×\d+)?(?:\+\d+(?:×\d+)?)*)[·•]", text)
    capacity = re.search(r"装机容量:(\d+)×(\d+)Wp=([\d.]+)kWp", text, re.I)
    numbers = re.findall(r"逆变器:[·•]?编号:(\d+)#", text)
    if not (count and capacity and len(numbers) == 1):
        return
    lengths: Any = Counter()
    for term in count[2].split("+"):
        length, _, times = term.partition("×")
        lengths[int(length)] += int(times or 1)
    total = int(count[1])
    watts = total * int(capacity[2])
    if (total == int(capacity[1]) == sum(n * k for n, k in lengths.items())
            and re.fullmatch(r"\d+(?:\.\d+)?", capacity[3]) and watts == Decimal(capacity[3]) * 1000):
        return dict(number=int(numbers[0]), module_count=total, configuration=sorted(lengths.items()), watts=watts)


def _frame(point, height, tree, handles):
    lines = tree.query(point.buffer(height * 4))
    # Require an actual four-edge tag, not a nearby room number.
    local = {tuple(sorted(tree.geometries[i].coords)): handles[i] for i in lines
             if height < tree.geometries[i].length < height * 4}
    cells = [face for face in polygonize(list(local)) if len(face.exterior.coords) == 5 and face.contains(point)]
    if len(cells) == 1:
        cell, = cells
        corners = list(cell.exterior.coords)
        return dict(polygon=corners[:-1], bbox=list(cell.bounds),
                    entity_handles=[local[tuple(sorted((a, b)))] for a, b in zip(corners, corners[1:])])


def observe_devices(layout):
    tags, rules, designs, rated, codes, totals = [], [], [], [], [], []
    for e in layout.query("TEXT MTEXT"):
        text = "".join(normalize("NFKC", e.plain_text()).split())
        rule = re.search(r"各逆变器接入组串数量及组串分布见图纸组串编号", text)
        design = _design(text) if "组件数量" in text else None
        tag = re.fullmatch(r"N\d+", text)
        code = re.fullmatch(r"\((N\d+)\)", text)
        rating = re.fullmatch(r"\d+(?:\.\d+)?kW逆变器", text, re.I)
        total = re.fullmatch(r"(\d+(?:\.\d+)?)kWp", text, re.I)
        if not (rule or design or tag or code or rating or total):
            continue
        extent = bbox.extents([e])
        if not extent.has_data:
            continue
        ref = dict(bbox=[extent.extmin.x, extent.extmin.y, extent.extmax.x, extent.extmax.y],
                   entity_handles=[e.dxf.handle])
        if rule:
            rules.append(ref)
        elif design:
            designs.append(dict(design, ref=ref))
        elif tag:
            p = e.ocs().to_wcs(e.get_placement()[1]) if e.dxftype() == "TEXT" else e.dxf.insert
            tags.append((text, Point(p.x, p.y), e.dxf.height if e.dxftype() == "TEXT" else e.dxf.char_height, ref))
        elif code:
            codes.append((code[1], extent.center, extent.size.y, ref))
        elif rating:
            rated.append((extent.center, ref))
        elif total:
            totals.append((Decimal(total[1]) * 1000, extent.center, ref))
    devices = []
    if tags and rules and designs:
        lines = list(layout.query("LINE"))
        tree = STRtree([LineString([tuple(e.dxf.start)[:2], tuple(e.dxf.end)[:2]]) for e in lines])
        handles = [e.dxf.handle for e in lines]
        for key, point, height, ref in tags:
            if frame := _frame(point, height, tree, handles):
                devices.append(dict(code=key, frame=frame, ref=ref))
    single_line = []
    for key, p, height, ref in codes:
        heads = [r for q, r in rated if abs(q.x - p.x) < 4 * height and 0 < q.y - p.y < 3 * height]
        below = [(w, r) for w, q, r in totals if abs(q.x - p.x) < 4 * height and 0 < p.y - q.y < 15 * height]
        if len(heads) == len(below) == 1:
            watts, cap = below[0]
            if watts == int(watts):
                single_line.append(dict(code=key, watts=int(watts), refs=[ref, heads[0], cap]))
    return dict(tags=devices, designs=designs, rules=rules, single_line=single_line)


def cad_inverters(plan, observed, topology, verified, issues):
    """Only the wiring region owns its tags. Copies of a note must agree exactly."""
    units = {u["unit_id"]: u["source_ref"] for u in plan.ledger["units"]}

    def locate(uid, ref):
        return dict(units[uid], unit_id=uid, coordinate_frame="drawing_xy",
                    entity_handles=ref["entity_handles"], bbox=ref["bbox"])

    for region in plan.regions:
        uid = region["unit_id"]
        data = observed[uid].get("cad_devices")
        if not data or not data["tags"] or region["role"] != "wiring" or not region.get("bounds"):
            continue
        tags, notes, diagrams = defaultdict(list), defaultdict(list), defaultdict(list)
        for d in data["tags"]:
            if box(*region["bounds"]).covers(box(*d["frame"]["bbox"])):
                tags[d["code"]].append(d)
        for row in data["designs"]:
            notes[row["number"]].append(row)
        for other, obs in observed.items():
            if units[other]["source_id"] == units[uid]["source_id"]:
                for cell in obs.get("cad_devices", {}).get("single_line", []):
                    diagrams[cell["code"]].append((other, cell))
        groups = defaultdict(list)
        for s in topology["strings"]:
            if s.get("region_id") == region["region_id"] and (match := re.fullmatch(r"(\d+)PV(\d+)", s["string_id"])):
                groups["N" + match[1]].append((int(match[2]), s))
        if len(groups) < 2 or groups.keys() != tags.keys():
            continue
        conflicts = []
        for code, group in sorted(groups.items()):
            claims = notes[int(code[1:])]
            if (len(tags[code]) != 1 or not claims or any(
                    any(row[k] != claims[0][k] for k in ("configuration", "module_count", "watts")) for row in claims)):
                continue
            note = claims[0]
            if (sorted(n for n, _ in group) != list(range(1, len(group) + 1))
                    or any(s["string_uid"] not in verified for _, s in group)
                    or sorted(Counter(s["module_count"] for _, s in group).items()) !=
                    [tuple(pair) for pair in note["configuration"]]):
                continue
            tag, = tags[code]
            frame = dict(locate(uid, tag["frame"]), region_id=region["region_id"])
            design = locate(uid, note["ref"])
            refs = [frame, locate(uid, tag["ref"]), design, locate(uid, data["rules"][0])]
            for other, system in diagrams[code]:
                if system["watts"] != note["watts"]:
                    conflicts.append(dict(inverter_id=code, design_kwp=note["watts"] / 1000,
                                          system_kwp=system["watts"] / 1000, design_ref=design,
                                          system_refs=[locate(other, r) for r in system["refs"]]))
            yield dict(inverter_id=code, source_refs=refs, cad_polygon=tag["frame"]["polygon"],
                       name=f"{note['number']}#逆变器",
                       capacity=dict(module_count=note["module_count"], source_ref=design),
                       cad_strings=[s["string_uid"] for _, s in group])
        if conflicts:
            issues.append(dict(type="original_access_conflict", reason="inverter_capacity_disagreement",
                               field="capacity_kwp", source_ref=conflicts[0]["system_refs"][-1],
                               source_refs=[r for c in conflicts for r in [c["design_ref"], *c["system_refs"]]],
                               capacities=conflicts, description=f'{len(conflicts)} 台逆变器的接线配置与系统图直流容量不符，核对设计版本。'))
