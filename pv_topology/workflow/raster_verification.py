"""Cross-check physical input slots and wiring labels across the original PDF pages."""
from collections import defaultdict
from dataclasses import replace
import re

from pv_topology.engineering.access_prefix import copied_prefixes


def resolve_tables(rasters, labels):
    groups = defaultdict(list)
    units = defaultdict(set)
    for unit, table in rasters.items():
        for slot in table.slots:
            units[slot.inverter].add(unit)
        for row in table.rows:
            groups[row.inverter].append(row)
    printed = {key: [(row.mppt, row.terminal, row.code) for row in cells] for key, cells in groups.items()
               if len(units[key]) == 1 and all(row.order_status == "supported"
                                               or row.order_issues == ("string_group_conflict",) for row in cells)}
    replacements = copied_prefixes(printed, labels)
    for owner, rows in groups.items():
        multiple = len(units[owner]) != 1
        corrected = replacements.get(owner)
        if corrected and all(row.order_issues == ("string_group_conflict",) for row in rows):
            ordered = sorted(rows, key=lambda row: int(row.terminal.removeprefix("PV")))
            for rank, row in enumerate(ordered, 1):
                yield replace(row, code=corrected[row.code], order=rank, order_status="supported",
                              order_issues=("copied_prefix",))
        else:
            for row in rows:
                if multiple:
                    row = replace(row, order=None, order_status="conflict", order_issues=("multiple_blocks",))
                code = "".join(row.code.split())
                # A numeric OCR variant may add a leading zero. Preserve the actual
                # spelling of the merged header, only for equivalent identifiers.
                text = re.fullmatch(r"([A-Z]+)0*(\d+)\s+(ZC\d+)", row.code)
                header = re.fullmatch(r"([A-Z]+)0*(\d+)", owner)
                if text and header and text.groups()[:2] == header.groups():
                    code = owner + text[3]
                yield replace(row, code=code)


def unused_port_parents(sources, doc, objects, evidence):
    """Require a unique source location and the actual merged MPPT parent even for spare inputs."""
    parents = {row["subject"]: row["target"]["value"] for row in doc["relations"]
               if row["kind"] == "mppt_inverters"}
    slots = defaultdict(list)
    tracks = defaultdict(set)
    occupied = set()
    for unit, blocks in sources.native_blocks.items():
        for block in blocks:
            owner = block["inverter"]
            for terminal in block["terminals"]:
                mppt = terminal["mppt"]
                if terminal["usage_status"] != "unused" or terminal.get("usage_marker") != "/":
                    occupied.add((owner, mppt))
                    continue
                slots[owner, mppt, terminal["terminal"]].append((unit, terminal["source_ref"]["bbox"]))
            for track in block["mppts"]:
                if ref := track.get("source_ref"):
                    tracks[owner, track["mppt"]].add((unit, tuple(ref["bbox"])))
    for unit, raster in sources.raster.items():
        for slot in raster.slots:
            key = slot.inverter, slot.mppt
            if slot.usage_status != "unused" or slot.issues not in ((), ("string_group_conflict",)):
                occupied.add(key)
                continue
            for reading in slot.readings:
                if reading.field == "terminal":
                    slots[slot.inverter, slot.mppt, slot.terminal].append((unit, reading.bbox))
                elif reading.field == "mppt":
                    tracks[key].add((unit, tuple(reading.bbox)))
    for row in doc["relations"]:
        if row["kind"] not in ("terminal_mppts", "mppt_inverters") or not row["target"]["value"]:
            continue
        child = objects[row["subject"]]
        parent = row["target"]["value"]
        if row["kind"] == "mppt_inverters":
            key = objects[parent].get("original_code"), child.get("original_code")
            if key in occupied:
                continue
            locations = list(tracks[key])
        else:
            if child.get("usage_status") != "unused" or not parents.get(parent):
                continue
            locations = slots[objects[parents[parent]].get("original_code"), objects[parent].get("original_code"),
                              child.get("original_code")]
        if len(locations) != 1:
            continue
        (unit, bounds), = locations
        for ref in set(child["refs"]).intersection(row["target"]["refs"]):
            source = evidence[ref]
            if source["unit_id"] == unit and all(abs(a - b) < .5 for a, b in zip(source["bbox"], bounds, strict=True)):
                yield row["subject"], parent
                break
