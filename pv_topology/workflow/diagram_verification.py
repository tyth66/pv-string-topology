"""Reconstruct local string identities from original plan zones, notes and DC diagrams."""

from collections import Counter, defaultdict
from dataclasses import dataclass, replace

from pv_topology.engineering.access import Row
from pv_topology.tools.string_partition import string_partitions


@dataclass(frozen=True, kw_only=True)
class DiagramRow(Row):
    wiring_unit: str
    heading: tuple
    note: tuple


def _zones(unit, routes, notes, totals, anchors):
    """Use only the independently traced module footprints, never a submitted owner."""
    expected = Counter(s for tracks in notes.values() for t in tracks for s in t["strings"])
    actual = Counter(route.code for route in routes)
    if not actual or expected.total() != actual.total():
        return {}
    if len(notes) == 1 and expected == actual:
        inv, = notes
        if totals[inv] and (len(totals[inv]) != 1 or
                            totals[inv][0]["module_count"] != sum(len(r.panels) for r in routes)):
            return {}
        return {i: (inv, False) for i in range(len(routes))}
    if any(len(totals[inv]) != 1 for inv in notes):
        return {}
    devices = []
    for inv, tracks in notes.items():
        heading = dict(unit_id=unit, bbox=tracks[0]["heading"])
        device = dict(inverter_id=inv, source_refs=[heading, heading], capacity=totals[inv][0],
                      tracks=[dict(t, source_ref=dict(unit_id=unit, bbox=t["bbox"])) for t in tracks])
        if len(anchors[inv]) == 1:
            device["string_anchor"] = anchors[inv][0]
        devices.append(device)
    strings = []
    modules: dict = {}
    for i, route in enumerate(routes):
        ids = []
        for panel in route.panels:
            mid = len(modules)
            modules[mid] = dict(source_ref=dict(unit_id=unit, bbox=panel))
            ids.append(mid)
        strings.append(dict(string_uid=i, string_id=i, original_code=route.code,
                            source_ref=dict(unit_id=unit, bbox=route.bbox), member_ids=ids,
                            module_count=len(ids), membership_reverse_status="supported"))
    conflict = None if expected == actual else dict(extra_on_plan=actual-expected, extra_in_notes=expected-actual)
    zones = string_partitions(devices, strings, modules, conflict, {}, [])
    return {i: (zone["inverters"][0], routes[i].code in zone.get("conflicting_codes", ()))
            for i, zone in zones.items() if len(zone["inverters"]) == 1}


def diagram_rows(units, observations, routes_by_unit):
    """Pair each local wiring label with a complete, uniquely ordered diagram in the same source."""
    totals = defaultdict(list)
    blocks = defaultdict(list)
    anchors = defaultdict(list)
    headings: Counter = Counter()
    for unit, obs in observations.items():
        for total in obs["inverter_totals"]:
            totals[total["code"]].append(total)
        for block in obs["diagram_blocks"]:
            blocks[block["code"]].append((unit, block))
        for device in obs["native_devices"]:
            if "string_anchor" in device:
                anchor = device["string_anchor"]
                anchors[device["code"]].append(dict(anchor, inverter_id=device["code"],
                                                     source_ref=dict(unit_id=unit, bbox=anchor["bbox"])))
        headings.update(obs["connection_notes"].keys())
    for unit, obs in observations.items():
        notes = obs["connection_notes"]
        if not notes or any(headings[inv] != 1 for inv in notes):
            continue
        rows = {}
        for inv, tracks in notes.items():
            if len(blocks[inv]) != 1:
                continue
            diagram, block = blocks[inv][0]
            if diagram == unit or len({t["code"] for t in tracks}) != len(tracks):
                continue
            series = [(label, track) for track in tracks for label in track["strings"]]
            labels = [label for label, _ in series]
            if len(set(labels)) != len(labels) or labels != [r["code"] for r in block["rows"]]:
                continue
            for rank, ((label, track), row) in enumerate(zip(series, block["rows"]), 1):
                rows[inv, label] = DiagramRow(
                    inverter=inv, code=label, mppt=track["code"], terminal="", count=None, order=rank,
                    bbox=tuple(row["bbox"]), unit_id=diagram, page=units[diagram]["page"],
                    wiring_unit=unit, heading=tuple(track["heading"]), note=tuple(track["bbox"]),
                    order_status="supported", order_scope=((unit, units[unit]["page"], tuple(track["bbox"])),),
                )
        if not rows:
            continue
        routes = routes_by_unit[unit]
        for i, (inv, disputed) in _zones(unit, routes, notes, totals, anchors).items():
            route = routes[i]
            if (inv, route.code) in rows:
                cell = rows[inv, route.code]
                if disputed:
                    cell = replace(cell, mppt="", order=None, order_status="not_checked", order_scope=())
                yield (unit, tuple(route.seqnos)), cell


def note_parents(notes, doc, objects, evidence):
    """A repeated string number leaves the printed inverter and MPPT headings intact."""
    for link in doc["relations"]:
        if link["kind"] != "mppt_inverters" or not (parent := link["target"]["value"]):
            continue
        child = link["subject"]
        tracks = notes.get((objects[parent].get("original_code"), objects[child].get("original_code")), [])
        if len(tracks) != 1:
            continue
        unit, heading, bounds = tracks[0]
        def cited(key, target):
            for ref in set(objects[key]["refs"]).intersection(link["target"]["refs"]):
                source = evidence[ref]
                if source["unit_id"] == unit and all(abs(a-b) < .5 for a, b in zip(source["bbox"], target, strict=True)):
                    return True
            return False
        if cited(parent, heading) and cited(child, bounds):
            yield child, parent
